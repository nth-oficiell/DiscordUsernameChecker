#!/usr/bin/env python3
"""CloudChecker v3.3 – Discord username availability checker.

Async engine, circuit-breaker for rotating proxies.
"""

from __future__ import annotations

# ── Python 3.13 SSL bug fix ───────────────────────────────────────────────
import asyncio.sslproto as _sslproto

_orig_eof = _sslproto.SSLProtocol.eof_received


def _safe_eof(self):
    try:
        return _orig_eof(self)
    except RuntimeError:
        return False


_sslproto.SSLProtocol.eof_received = _safe_eof
# ──────────────────────────────────────────────────────────────────────────

import argparse
import asyncio
import itertools
import sys
import time
from collections import deque

import aiohttp
from rich.live import Live

from config import (
    DATA_DIR,
    DEFAULT_WEBHOOK_MESSAGE,
    LOGS_DIR,
    MAX_CONCURRENCY,
    RESULTS_DIR,
    VERSION,
    AppSettings,
    Config,
    RunConfig,
    Stats,
    clamp_int,
    clean_usernames,
    ensure_dir,
    ensure_file,
    load_lines,
)
from engine import (
    Checker,
    CircuitBreaker,
    WebhookSender,
    set_debug,
)
from proxy import ProxyManager, clean_proxies
from ui import (
    C,
    banner,
    console,
    final_summary,
    live_card,
)
from wizard import setup_wizard


# ---------------------------------------------------------------------------
# Event loop helpers
# ---------------------------------------------------------------------------

async def _run_with_error_filter(coro):
    """Run *coro* and hide noisy Windows socket-reset callback errors.

    On Windows, asyncio's proactor loop prints a traceback from
    ``_call_connection_lost`` when a proxy resets a closed socket
    (WinError 10054). The request already failed and is retried, so the
    traceback is only noise. Other callback errors still print normally.
    """
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def _handler(loop, context):
        exc = context.get("exception")
        message = str(context.get("message", ""))
        if (
            isinstance(exc, (ConnectionResetError, ConnectionAbortedError))
            and "_call_connection_lost" in message
        ):
            return
        if previous is not None:
            previous(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)
    return await coro


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> AppSettings:
    parser = argparse.ArgumentParser(
        description="CloudChecker – Discord username availability checker",
    )
    parser.add_argument(
        "-d", "--debug",
        action="store_true",
        help="Enable debug output (request/response logs)",
    )
    parser.add_argument(
        "-n", "--no-wizard",
        action="store_true",
        help="Skip setup wizard – use saved config and last proxies/usernames",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"CloudChecker v{VERSION}",
    )
    args = parser.parse_args()
    return AppSettings(debug=args.debug, no_wizard=args.no_wizard)


# ---------------------------------------------------------------------------
# RPS calculator
# ---------------------------------------------------------------------------

async def _rps_calculator(stats: Stats, stop_event: asyncio.Event) -> None:
    """Update stats.rps and stats.checks_rps every second."""
    prev = stats.snapshot()
    while not stop_event.is_set():
        await asyncio.sleep(1.0)
        cur = stats.snapshot()
        stats.set_rps(float(cur["requests"] - prev["requests"]))
        stats.set_checks_rps(
            float((cur["works"] + cur["taken"]) - (prev["works"] + prev["taken"]))
        )
        prev = cur


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

async def _run_checker(cfg: RunConfig, settings: AppSettings) -> None:
    """Core async checker with live display."""

    # ── Clean inputs & clamp settings ──
    proxies = clean_proxies(cfg.proxies)
    proxyless = not proxies
    concurrency = clamp_int(cfg.concurrency, 50, 1, MAX_CONCURRENCY)
    timeout = clamp_int(cfg.timeout, 10, 1, 3600)
    if proxyless:
        concurrency = 1  # proxyless mode is intentionally slow

    names, skipped = clean_usernames(cfg.usernames)
    if skipped:
        console.print(f"[{C.MUTED}]{skipped} invalid or duplicate usernames skipped.[/]")
    if not names:
        console.print(f"[{C.DANGER}]No valid usernames to check.[/]")
        return

    ensure_dir(RESULTS_DIR)
    hits_path = RESULTS_DIR / "hits.txt"
    unchecked_path = RESULTS_DIR / "unchecked.txt"
    hits_file = hits_path.open("a", encoding="utf-8")
    io_lock = asyncio.Lock()

    pm = ProxyManager(proxies, remove_on_fail=cfg.remove_bad_proxies, scored=cfg.scraped)
    stats = Stats()
    start_time = time.time()

    # Bump file-descriptor limit (macOS defaults to 256)
    try:
        import resource as _resource
        soft, hard = _resource.getrlimit(_resource.RLIMIT_NOFILE)
        target = 4096
        if hard != _resource.RLIM_INFINITY:
            target = min(target, hard)
        if soft < target:
            _resource.setrlimit(_resource.RLIMIT_NOFILE, (target, hard))
    except Exception:
        pass

    # One shared session. Each worker has at most one request in flight, so
    # `concurrency + headroom` connections are enough. Keep-alive is kept for
    # 60 s so proxies with reusable tunnels stay warm.
    connector = aiohttp.TCPConnector(
        limit=max(16, concurrency + 10),
        limit_per_host=0,
        force_close=False,
        enable_cleanup_closed=True,
        ttl_dns_cache=300,
        keepalive_timeout=60,
    )
    session_timeout = aiohttp.ClientTimeout(
        total=None,
        sock_connect=5,
        sock_read=30,
    )
    session = aiohttp.ClientSession(
        connector=connector,
        trust_env=False,
        timeout=session_timeout,
    )

    # Circuit breaker for rotating proxies
    cb: CircuitBreaker | None = None
    paused = False
    if pm.is_single:
        async def _on_circuit_open() -> None:
            nonlocal paused
            paused = True
            stats.inc_circuit_open()
            await asyncio.sleep(2.0)
            paused = False
        cb = CircuitBreaker(threshold=10, window=2.0, cooldown=2.0, on_open=_on_circuit_open)

    http_timeout = 5 if proxyless else timeout
    checker = Checker(pm, timeout=http_timeout, scraped=cfg.scraped, circuit_breaker=cb, stats=stats)

    # Webhook sender
    webhook: WebhookSender | None = None
    if cfg.webhook_url:
        webhook = WebhookSender(
            cfg.webhook_url,
            cfg.webhook_message or DEFAULT_WEBHOOK_MESSAGE,
            session,
            start_time,
        )

    total = len(names)
    # Single event loop: handing out names needs no lock.
    names_iter = iter(names)
    dispatched = 0

    def _next_name() -> str | None:
        nonlocal dispatched
        name = next(names_iter, None)
        if name is not None:
            dispatched += 1
        return name

    stop_workers = asyncio.Event()
    recent_hits: deque[str] = deque(maxlen=12)
    request_log: deque[str] = deque(maxlen=24)
    unchecked_count = 0

    async def _mark_unchecked(name: str) -> None:
        nonlocal unchecked_count
        unchecked_count += 1
        async with io_lock:
            with unchecked_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{name}\n")

    # Worker
    async def _worker(worker_id: int) -> None:
        while not stop_workers.is_set():
            name = _next_name()
            if name is None:
                return

            try:
                result, data, code = await checker.check(session, name)
            except asyncio.CancelledError:
                raise
            except Exception:
                request_log.append(f"[{C.DANGER}]!![/] {name}")
                await _mark_unchecked(name)
                continue

            if result is True:
                stats.inc_works()
                async with io_lock:
                    hits_file.write(f"{name}\n")
                    hits_file.flush()
                recent_hits.append(name)
                request_log.append(f"[{C.SUCCESS}]✓[/] {name}")
                if webhook:
                    webhook.enqueue(name)

            elif result is False:
                stats.inc_taken()
                request_log.append(f"[{C.DANGER}]✗[/] {name}")

            elif result == "EXHAUSTED":
                stop_workers.set()
                await _mark_unchecked(name)
                request_log.append(f"[{C.WARNING}]![/] proxies exhausted")

            else:
                await _mark_unchecked(name)
                request_log.append(f"[{C.WARNING}]?[/] {name}")

            if proxyless and not stop_workers.is_set():
                await asyncio.sleep(timeout)

    # Build live display function
    def _live_render():
        return live_card(
            done=stats.works + stats.taken,
            total=total,
            works=stats.works,
            taken=stats.taken,
            requests=stats.requests,
            ratelimited=stats.ratelimited,
            circuit_opens=stats.circuit_opens,
            rps=stats.rps,
            checks_rps=stats.checks_rps,
            elapsed=time.time() - start_time,
            proxy_alive=pm.alive_count,
            proxyless=proxyless,
            paused=paused,
            recent=list(recent_hits),
            feed=list(request_log),
        )

    # Start background tasks
    stop_rps = asyncio.Event()
    rps_task = asyncio.create_task(_rps_calculator(stats, stop_rps))
    webhook_task = asyncio.create_task(webhook.run()) if webhook else None
    worker_ids = itertools.count()
    pending: set[asyncio.Task] = {
        asyncio.create_task(_worker(next(worker_ids))) for _ in range(concurrency)
    }

    console.print()
    try:
        with Live(_live_render(), refresh_per_second=4, console=console) as live:
            while pending:
                await asyncio.sleep(0.3)

                # Remove completed tasks
                pending = {w for w in pending if not w.done()}

                # Refill workers if any crashed (unless proxies are exhausted)
                if not stop_workers.is_set():
                    while dispatched < total and len(pending) < concurrency:
                        pending.add(asyncio.create_task(_worker(next(worker_ids))))

                live.update(_live_render())
    except asyncio.CancelledError:
        pass
    finally:
        stop_rps.set()
        rps_task.cancel()
        await asyncio.gather(rps_task, return_exceptions=True)

        for w in pending:
            w.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        # Flush remaining webhook hits before closing the session.
        if webhook_task is not None:
            if not webhook_task.done():
                webhook.close()
                try:
                    await asyncio.wait_for(asyncio.shield(webhook_task), timeout=30)
                except Exception:
                    webhook_task.cancel()
            await asyncio.gather(webhook_task, return_exceptions=True)

        hits_file.close()
        await session.close()

    # Final summary
    elapsed = time.time() - start_time
    snap = stats.snapshot()
    await checker.flush_errors()

    final_summary(
        requests=snap["requests"],
        works=snap["works"],
        taken=snap["taken"],
        ratelimited=snap["ratelimited"],
        circuit_opens=snap["circuit_opens"],
        elapsed=elapsed,
        peak_rps=snap["peak_rps"],
        best_streak=snap["best_streak"],
        unchecked=unchecked_count,
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Application entry point."""
    settings = parse_args()

    set_debug(settings.debug)

    ensure_dir(DATA_DIR, LOGS_DIR, RESULTS_DIR)
    ensure_file(DATA_DIR / "config.json")
    ensure_file(DATA_DIR / "proxies.txt")
    ensure_file(DATA_DIR / "names_to_check.txt")
    ensure_file(LOGS_DIR / "error.txt", clean=True)

    config = Config()

    try:
        if settings.no_wizard:
            # Quick start: load from config + saved files
            console.print(banner())
            proxy_file = config.get("last_proxy_file")
            names_file = config.get("last_names_file")
            if proxy_file is None:
                proxy_file = str(DATA_DIR / "proxies.txt")
            if names_file is None:
                names_file = str(DATA_DIR / "names_to_check.txt")
            proxies = load_lines(proxy_file) if proxy_file else []
            usernames = load_lines(names_file) if names_file else []
            if not proxies:
                console.print(f"[{C.WARNING}]No proxies found – running proxyless.[/]")
            if not usernames:
                console.print(f"[{C.DANGER}]No usernames found. Run without --no-wizard first.[/]")
                sys.exit(1)
            run_config = RunConfig(
                proxies=proxies,
                remove_bad_proxies=config.get("remove_proxies", False),
                usernames=usernames,
                concurrency=config.get("concurrency", 50),
                timeout=config.get("timeout", 10),
                scraped=False,
                webhook_url=config.get("webhook") or None,
                webhook_message=config.get("webhook_message") or DEFAULT_WEBHOOK_MESSAGE,
            )
            console.print(f"[{C.MUTED}]Skipping wizard – {len(proxies)} proxies, {len(usernames)} usernames[/]")
        else:
            run_config = asyncio.run(_run_with_error_filter(setup_wizard(config, settings)))

        asyncio.run(_run_with_error_filter(_run_checker(run_config, settings)))
    except (EOFError, KeyboardInterrupt):
        console.print(f"\n[{C.WARNING}]Aborted.[/]")
        sys.exit(0)


if __name__ == "__main__":
    main()
