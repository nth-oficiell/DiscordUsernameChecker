#!/usr/bin/env python3
"""CloudChecker v3.3 – Checker engine, circuit breaker, error aggregation, webhook."""

from __future__ import annotations

import asyncio
import sys
import time

import aiohttp

from config import ENDPOINT, Stats
from proxy import ProxyManager

# ---------------------------------------------------------------------------
# Debug control
# ---------------------------------------------------------------------------

_debug: bool = False


def set_debug(enabled: bool) -> None:
    global _debug
    _debug = enabled


def dbg(*args, **kwargs) -> None:
    """Debug print – only when --debug is active."""
    if _debug:
        print(*args, file=sys.stderr, flush=True, **kwargs)


# ---------------------------------------------------------------------------
# Circuit breaker – prevents thundering herd on rotating proxy
# ---------------------------------------------------------------------------

class CircuitBreaker:
    """Shared across all workers using a single rotating proxy.

    When too many failures happen in a short window (connection errors or
    429s), the circuit opens and all workers pause briefly before retrying.
    This prevents hammering a struggling gateway. The opening callback
    fires once per opening, not once per failure.
    """

    def __init__(
        self,
        threshold: int = 8,
        window: float = 2.0,
        cooldown: float = 2.0,
        on_open=None,
    ) -> None:
        self.threshold = threshold
        self.window = window
        self.cooldown = cooldown
        self._failures: list[float] = []
        self._lock = asyncio.Lock()
        self._open_until: float = 0.0
        self._on_open = on_open  # callback when circuit opens
        self._callback_tasks: set[asyncio.Task] = set()

    async def record_failure(self) -> bool:
        """Record a failure and open the circuit if threshold crossed.

        Returns True when this call opened the circuit.
        """
        opened = False
        async with self._lock:
            now = time.monotonic()
            if now < self._open_until:
                # Already open – failures during cooldown do not re-open it.
                return False
            self._failures.append(now)
            # Purge old failures
            self._failures = [t for t in self._failures if now - t < self.window]
            if len(self._failures) >= self.threshold:
                self._open_until = now + self.cooldown
                self._failures.clear()
                opened = True

        if opened and self._on_open is not None:
            result = self._on_open()
            if asyncio.iscoroutine(result):
                task = asyncio.create_task(result)
                self._callback_tasks.add(task)
                task.add_done_callback(self._callback_tasks.discard)
        return opened

    async def wait_if_open(self) -> None:
        """Block until the circuit closes."""
        async with self._lock:
            wait = self._open_until - time.monotonic()
        if wait > 0:
            dbg(f"[cb] circuit open, waiting {wait:.1f}s")
            await asyncio.sleep(wait)


# ---------------------------------------------------------------------------
# ErrorAggregator – batch error counting
# ---------------------------------------------------------------------------

class ErrorAggregator:
    """Aggregates error counts instead of spamming logs."""

    def __init__(
        self,
        flush_interval: float = 30.0,
        flush_count: int = 500,
    ) -> None:
        self.flush_interval = flush_interval
        self.flush_count = flush_count
        self._lock = asyncio.Lock()
        self._counters: dict[str, int] = {}
        self._last_flush = time.monotonic()

    async def inc(self, category: str) -> None:
        async with self._lock:
            self._counters[category] = self._counters.get(category, 0) + 1
            total = sum(self._counters.values())
            if total >= self.flush_count or (time.monotonic() - self._last_flush) >= self.flush_interval:
                self._flush_locked()

    async def flush(self) -> None:
        async with self._lock:
            self._flush_locked()

    def _flush_locked(self) -> None:
        if self._counters:
            summary = ", ".join(f"{k}={v}" for k, v in sorted(self._counters.items()))
            dbg(f"[errors] {summary}")
            self._counters.clear()
        self._last_flush = time.monotonic()


# ---------------------------------------------------------------------------
# Checker – the core async checking loop
# ---------------------------------------------------------------------------

class Checker:
    """Async username checker with keep-alive sessions and retry loop.

    Key behaviour:
    - Rotating proxy: retries until Discord gives a definitive answer.
      Connection errors and 429s feed a circuit breaker + progressive backoff.
      The only hard stop is Discord returning 200/201/204/400.
    - Static proxy list: cooldowns, dead marking after repeated failures,
      20 retries, 120 s total timeout.
    - Scraped free proxies: a few retries with different proxies;
      bad proxies lose score and are removed.
    """

    MAX_RETRIES = 20                # hard cap for static list
    MAX_RETRIES_ROTATING = 100      # generous cap for rotating (should never hit)
    MAX_RETRIES_SCRAPED = 3         # attempts with different free proxies
    STATIC_TOTAL_TIMEOUT = 120.0    # total timeout per username

    def __init__(
        self,
        proxy_manager: ProxyManager,
        timeout: int = 10,
        scraped: bool = False,
        circuit_breaker: CircuitBreaker | None = None,
        stats: Stats | None = None,
        endpoint: str = ENDPOINT,
    ) -> None:
        self.pm = proxy_manager
        self.timeout = max(1, int(timeout))
        self.endpoint = endpoint
        self._err = ErrorAggregator()
        self._rotating = proxy_manager.is_single
        self._scraped = scraped
        self._cb = circuit_breaker
        self._stats = stats  # Stats object for live counters

        if scraped:
            self._max_retries = self.MAX_RETRIES_SCRAPED
            total = 5
        elif self._rotating:
            self._max_retries = self.MAX_RETRIES_ROTATING
            total = min(self.timeout, 5)
        else:
            self._max_retries = self.MAX_RETRIES
            total = self.timeout

        total = max(1, total)
        self._req_timeout = aiohttp.ClientTimeout(total=total, sock_connect=min(total, 8))

    async def flush_errors(self) -> None:
        await self._err.flush()

    async def check(
        self,
        session: aiohttp.ClientSession,
        username: str,
    ) -> tuple[bool | str, dict | None, int | None]:
        """Check a single username.

        Returns:
            (True, data, code)  – available
            (False, data, code) – taken or invalid
            ("EXHAUSTED", None, None) – no proxies left
            ("ERROR", None, None) – max retries exceeded
        """
        attempt = 0
        started = time.monotonic()

        while attempt < self._max_retries:
            # Total timeout cap (static lists, scraped and proxyless modes)
            if not self._rotating and time.monotonic() - started > self.STATIC_TOTAL_TIMEOUT:
                return ("ERROR", None, None)

            proxy = await self.pm.next()
            if proxy is None and not self.pm.is_proxyless:
                return ("EXHAUSTED", None, None)

            attempt += 1
            # Count every HTTP attempt (including 429 retries) for RPS
            if self._stats:
                self._stats.inc_requests()

            req_started = time.monotonic()
            try:
                async with session.post(
                    self.endpoint,
                    json={"username": username},
                    proxy=proxy,
                    headers={"Content-Type": "application/json"},
                    timeout=self._req_timeout,
                ) as resp:
                    latency = time.monotonic() - req_started
                    dbg(f"  [{attempt}] {username} → HTTP {resp.status} ({latency * 1000:.0f} ms)")

                    # Any HTTP answer proves the proxy works; record latency.
                    if proxy is not None:
                        self.pm.record_success(proxy, latency)

                    # ── 429 Rate Limited ──
                    if resp.status == 429:
                        cooldown = 5.0
                        try:
                            data = await resp.json()
                            cooldown = float(data.get("retry_after", 5))
                        except Exception:
                            cooldown = 5.0
                        cooldown = max(0.0, cooldown) if cooldown == cooldown else 5.0

                        if self._stats:
                            self._stats.inc_ratelimited()

                        if self._scraped:
                            self.pm.set_rate_limit(proxy, cooldown)
                            continue

                        if self._rotating:
                            # Fresh IP on the next request, but if the gateway
                            # keeps returning 429s, pause briefly.
                            if self._cb:
                                await self._cb.record_failure()
                                await self._cb.wait_if_open()
                            continue

                        if proxy:
                            self.pm.set_cooldown(proxy, cooldown)
                        else:
                            await self._err.inc("429_proxyless")
                            await asyncio.sleep(cooldown)
                        continue

                    # ── Success (taken/available) ──
                    if resp.status in (200, 201, 204):
                        try:
                            data = await resp.json()
                        except Exception:
                            data = {}
                        if not isinstance(data, dict):
                            data = {}
                        taken = bool(data.get("taken", True))
                        if self._scraped and proxy:
                            self.pm.score_hit(proxy)
                        return (not taken, data, resp.status)

                    # ── Invalid username (Discord says so) ──
                    if resp.status == 400:
                        try:
                            data = await resp.json()
                        except Exception:
                            data = {}
                        return (False, data if isinstance(data, dict) else {}, resp.status)

                    # ── Unknown status – brief wait, retry ──
                    await self._err.inc(f"http_{resp.status}")
                    if self._scraped and proxy:
                        self.pm.score_miss(proxy)
                        continue
                    if not self._rotating and proxy:
                        self.pm.set_cooldown(proxy, 2.0)
                    else:
                        await asyncio.sleep(0.5)
                    continue

            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                OSError,
            ) as exc:
                dbg(f"  [{attempt}] {username} → {type(exc).__name__}")

                # ── Scraped free proxies: penalise and try another proxy ──
                if self._scraped:
                    if proxy:
                        self.pm.score_miss(proxy)
                    continue

                # ── Rotating proxy: progressive backoff + circuit breaker ──
                if self._rotating:
                    if self._cb:
                        await self._cb.record_failure()
                        await self._cb.wait_if_open()
                    # Per-worker progressive backoff
                    backoff = min(attempt * 0.25, 3.0)
                    await asyncio.sleep(backoff)
                    continue

                # ── Static proxy list: failure tracking + cooldown + backoff ──
                await self._err.inc("proxy_conn_err")
                self.pm.record_failure(proxy, cooldown=3.0)
                backoff = min(attempt * 0.15, 5.0)
                await asyncio.sleep(backoff)
                continue

            except Exception as exc:
                dbg(f"  [{attempt}] {username} → {type(exc).__name__}: {exc!s:.100}")
                await asyncio.sleep(0.3)
                continue

        return ("ERROR", None, None)


# ---------------------------------------------------------------------------
# WebhookSender – async webhook dispatcher
# ---------------------------------------------------------------------------

class WebhookSender:
    """Sends found usernames to a Discord webhook in batches.

    Discord webhook limit: 5 requests / 2 seconds, 2000 chars / message.
    Strategy: accumulate hits, flush a batch every 3s, at 15 names, when the
    message is full, and one last time when close() is called. Long batches
    are split into several messages instead of being truncated.
    """

    DISCORD_MAX_CHARS = 1950  # leave 50 char margin
    BATCH_SIZE = 15
    FLUSH_INTERVAL = 3.0  # seconds
    MAX_429_RETRIES = 3

    def __init__(
        self,
        webhook_url: str,
        message_template: str,
        session: aiohttp.ClientSession,
        start_time: float = 0.0,
    ) -> None:
        self.url = webhook_url
        self.template = message_template
        self.session = session
        self.start_time = start_time
        self._sent: set[str] = set()
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._buffer: list[str] = []
        self._buffer_lock = asyncio.Lock()

    def enqueue(self, username: str) -> None:
        """Called by workers when a hit is found."""
        if username not in self._sent:
            self._sent.add(username)
            self._queue.put_nowait(username)

    def close(self) -> None:
        """Ask run() to flush the remaining hits and stop."""
        self._queue.put_nowait(None)

    def _fill(self, name: str, now: float | None = None) -> str:
        now = time.time() if now is None else now
        elapsed = max(0, int(now - self.start_time)) if self.start_time else 0
        ts_discord = f"<t:{int(now)}:R>"
        return (
            self.template
            .replace("<name>", name)
            .replace("<t:time:R>", ts_discord)
            .replace("<time>", ts_discord)
            .replace("<elapsed>", str(elapsed))
        )

    def _rendered_length(self) -> int:
        now = time.time()
        return len("\n".join(self._fill(name, now) for name in self._buffer))

    async def run(self) -> None:
        """Background task: accumulate hits, flush in batches, flush on close."""
        last_flush = time.monotonic()

        while True:
            try:
                username = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                async with self._buffer_lock:
                    if self._buffer and time.monotonic() - last_flush >= self.FLUSH_INTERVAL:
                        await self._flush_locked()
                        last_flush = time.monotonic()
                continue

            if username is None:
                break

            async with self._buffer_lock:
                self._buffer.append(username)
                should_flush = (
                    len(self._buffer) >= self.BATCH_SIZE
                    or self._rendered_length() >= self.DISCORD_MAX_CHARS
                    or time.monotonic() - last_flush >= self.FLUSH_INTERVAL
                )
                if should_flush:
                    await self._flush_locked()
                    last_flush = time.monotonic()

        # Final flush so no hit is lost on shutdown.
        async with self._buffer_lock:
            await self._flush_locked()

    async def _flush_locked(self) -> None:
        """Send buffered hits. Must be called with _buffer_lock held."""
        if not self._buffer:
            return

        names = list(self._buffer)
        self._buffer.clear()

        # Build messages, splitting at line boundaries when needed.
        now = time.time()
        chunks: list[str] = []
        current = ""
        for name in names:
            line = self._fill(name, now)
            if len(line) > self.DISCORD_MAX_CHARS:
                line = line[: self.DISCORD_MAX_CHARS - 3] + "..."
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > self.DISCORD_MAX_CHARS:
                if current:
                    chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)

        for chunk in chunks:
            await self._send(chunk)

    @staticmethod
    def _retry_after(resp: aiohttp.ClientResponse, data) -> float:
        try:
            if isinstance(data, dict) and "retry_after" in data:
                return max(0.0, float(data["retry_after"]))
        except (TypeError, ValueError):
            pass
        try:
            header = resp.headers.get("Retry-After")
            if header is not None:
                return max(0.0, float(header))
        except (TypeError, ValueError):
            pass
        return 5.0

    async def _send(self, message: str) -> bool:
        payload = {
            "content": message,
            "username": "CloudChecker",
            "avatar_url": "https://upload.wikimedia.org/wikipedia/commons/thumb/9/95/Burning_Yellow_Sunset.jpg/1280px-Burning_Yellow_Sunset.jpg",
        }

        for attempt in range(self.MAX_429_RETRIES + 1):
            try:
                async with self.session.post(self.url, json=payload) as resp:
                    if resp.status == 429:
                        try:
                            data = await resp.json()
                        except Exception:
                            data = {}
                        wait = self._retry_after(resp, data)
                        if attempt >= self.MAX_429_RETRIES:
                            return False
                        dbg(f"[webhook] 429 – retrying in {wait:.1f}s")
                        await asyncio.sleep(wait)
                        continue
                    if resp.status in (200, 204):
                        return True
                    dbg(f"[webhook] HTTP {resp.status}")
                    return False
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                dbg(f"[webhook] {type(exc).__name__}")
                if attempt >= self.MAX_429_RETRIES:
                    return False
                await asyncio.sleep(1.0)
        return False
