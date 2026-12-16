#!/usr/bin/env python3
"""CloudChecker v3.3 – Proxy pool: validation, health tracking, smart rotation."""

from __future__ import annotations

import asyncio
import random
import re
import time
from typing import Callable, Iterable

import aiohttp

from config import (
    PROXY_CHECK_CONCURRENCY,
    PROXY_CHECK_TIMEOUT,
    PROXY_CHECK_URL,
)

# Proxy URL: optional scheme + optional credentials + host + port.
#   "1.2.3.4:8080", "http://1.2.3.4:8080", "user:pass@host.com:3128" ✓
#   '"ip":"1.2.3.4"' (JSON cruft) ✗
VALID_PROXY_RE = re.compile(
    r"^https?://(?:[^@\s]+@)?[a-zA-Z0-9](?:[a-zA-Z0-9\-.]*[a-zA-Z0-9])?:\d{1,5}$"
)


def _with_scheme(raw: str) -> str:
    entry = raw.strip()
    return entry if "://" in entry else f"http://{entry}"


def _host_key(entry: str) -> str:
    """Identity of a proxy: host:port, ignoring scheme and credentials."""
    candidate = _with_scheme(entry)
    return candidate.rsplit("@", 1)[-1].split("://", 1)[-1].lower()


def is_valid_proxy(raw: str) -> bool:
    """Return True if *raw* looks like a usable HTTP(S) proxy."""
    entry = raw.strip() if raw else ""
    if not entry or any(ch.isspace() for ch in entry):
        return False
    candidate = _with_scheme(entry)
    if not VALID_PROXY_RE.match(candidate):
        return False
    hostport = candidate.rsplit("@", 1)[-1].split("://", 1)[-1]
    try:
        port = int(hostport.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return False
    return 1 <= port <= 65535


def clean_proxies(proxies: Iterable[str | None]) -> list[str]:
    """Strip, validate and dedupe a proxy list, keeping the original order.

    Two entries with the same host:port count as one proxy, because Discord
    rate-limits per IP and duplicates would only waste workers.
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in proxies or []:
        if not raw:
            continue
        entry = raw.strip()
        if not entry or not is_valid_proxy(entry):
            continue
        key = _host_key(entry)
        if key not in seen:
            seen.add(key)
            cleaned.append(entry)
    return cleaned


def format_proxy(raw: str | None) -> str | None:
    if raw is None:
        return None
    entry = raw.strip()
    if not entry:
        return None
    return _with_scheme(entry)


async def filter_working_proxies(
    proxies: Iterable[str | None],
    *,
    timeout: float = PROXY_CHECK_TIMEOUT,
    concurrency: int = PROXY_CHECK_CONCURRENCY,
    check_url: str = PROXY_CHECK_URL,
    on_done: Callable[[int, int], None] | None = None,
) -> tuple[list[str], int]:
    """Test proxies and return ``(working, total)``.

    Each proxy receives one GET to *check_url* through the proxy. The default
    target is Cloudflare's ``generate_204``, not Discord. Because the request
    is HTTPS, CONNECT and TLS support are checked too — the same things
    Discord requests need. A proxy works when it returns HTTP 2xx/3xx.
    """
    pool = clean_proxies(proxies)
    total = len(pool)
    if total == 0:
        return [], 0

    results = [False] * total
    sem = asyncio.Semaphore(max(1, concurrency))
    done = 0
    connector = aiohttp.TCPConnector(limit=max(1, concurrency))
    client_timeout = aiohttp.ClientTimeout(
        total=max(0.5, timeout),
        sock_connect=max(0.5, min(timeout, 5.0)),
    )

    async with aiohttp.ClientSession(
        connector=connector,
        timeout=client_timeout,
        trust_env=False,
    ) as session:
        async def _test(index: int, raw: str) -> None:
            nonlocal done
            proxy = _with_scheme(raw)
            good = False
            try:
                async with sem:
                    async with session.get(check_url, proxy=proxy, allow_redirects=False) as resp:
                        good = 200 <= resp.status < 400
            except Exception:
                good = False
            results[index] = good
            done += 1
            if on_done is not None:
                try:
                    on_done(done, total)
                except Exception:
                    pass

        await asyncio.gather(*(_test(i, p) for i, p in enumerate(pool)))

    working = [p for p, good in zip(pool, results) if good]
    return working, total


class ProxyManager:
    """Proxy pool with health tracking, cooldowns and latency-aware selection.

    - Single proxy = rotating gateway: every request gets a fresh IP, the
      proxy itself is never marked dead.
    - Static list: round-robin over ready proxies, cooldown after a failure,
      2-strike death when *remove_on_fail* is on.
    - Scored list (free scraped proxies): weighted random pick by score and
      measured latency, per-proxy rate-limit cooldowns, bad proxies removed.
    """

    FAILURE_THRESHOLD = 2
    SCORED_MAX_WAIT = 15.0   # max wait when all free proxies are cooling down
    LATENCY_ALPHA = 0.25     # EWMA smoothing factor for latency

    def __init__(
        self,
        proxies: list[str] | None,
        remove_on_fail: bool = True,
        scored: bool = False,
    ) -> None:
        cleaned = clean_proxies(proxies or [])
        self._proxies: list[str] = []
        for raw in cleaned:
            formatted = format_proxy(raw)
            if formatted:
                self._proxies.append(formatted)
        self._proxyless = not self._proxies
        self._dead: set[str] = set()
        self._cooldowns: dict[str, float] = {}
        self._fail_counts: dict[str, int] = {}
        self._latency: dict[str, float] = {}
        self.remove_on_fail = remove_on_fail

        # ── scoring + latency (scraped free proxies) ──
        self._scored = scored
        self._scores: dict[str, int] = {}
        self._rate_limited_until: dict[str, float] = {}
        if scored:
            for proxy in self._proxies:
                self._scores[proxy] = 1

    # ── Properties ──

    @property
    def is_proxyless(self) -> bool:
        return self._proxyless

    @property
    def is_single(self) -> bool:
        """True if exactly one user-supplied proxy (rotating gateway).

        A scored (free/scraped) pool is never a rotating gateway: even with
        one proxy left, it must stay health-checked and removable.
        """
        return not self._scored and len(self._proxies) == 1 and not self._proxyless

    @property
    def alive_count(self) -> int:
        """Number of proxies that are not dead (for display)."""
        if self._proxyless:
            return 0
        if self.is_single:
            return 1  # rotating gateway is always "alive"
        return max(0, len(self._proxies) - len(self._dead))

    @property
    def total_count(self) -> int:
        return len(self._proxies)

    @staticmethod
    def _format(raw: str | None) -> str | None:
        return format_proxy(raw)

    # ── Core: next proxy ──

    async def next(self) -> str | None:
        """Return the next ready proxy.

        - Proxyless → None (valid).
        - Rotating gateway → always returns the proxy immediately.
        - Scored (free) → weighted pick by score and latency; waits briefly
          when every remaining proxy is only cooling down.
        - Static list → round-robin, skips dead & cooling proxies, waits for
          the earliest cooldown when all are busy.
        """
        if self._proxyless:
            return None

        # Rotating gateway – never block
        if self.is_single:
            return self._proxies[0]

        # Scored path (scraped free proxies) – health + latency weighted
        if self._scored:
            while True:
                now = time.monotonic()
                live = [
                    key for key, score in self._scores.items()
                    if score > 0
                    and key not in self._dead
                    and now >= self._cooldowns.get(key, 0.0)
                    and now >= self._rate_limited_until.get(key, 0.0)
                ]
                if live:
                    weights = [self._weight(key) for key in live]
                    pick = random.uniform(0.0, sum(weights))
                    acc = 0.0
                    for key, weight in zip(live, weights):
                        acc += weight
                        if acc >= pick:
                            return key
                    return live[-1]

                # Nothing ready. If some proxies are still alive (only cooling
                # down / rate-limited), wait for the earliest one — but not
                # forever, so a run cannot hang on a global rate limit.
                remaining = [key for key in self._scores if key not in self._dead]
                if not remaining:
                    return None
                earliest = min(
                    max(self._cooldowns.get(k, 0.0), self._rate_limited_until.get(k, 0.0))
                    for k in remaining
                )
                wait = earliest - now
                if wait > self.SCORED_MAX_WAIT:
                    return None
                await asyncio.sleep(max(wait, 0.05))

        # Static multi-proxy path — ready proxies are weighted by latency
        while True:
            if len(self._dead) >= len(self._proxies):
                return None

            now = time.monotonic()
            ready = [
                proxy for proxy in self._proxies
                if proxy not in self._dead and now >= self._cooldowns.get(proxy, 0.0)
            ]
            if ready:
                if len(ready) == 1:
                    return ready[0]
                weights = [self._static_weight(proxy) for proxy in ready]
                pick = random.uniform(0.0, sum(weights))
                acc = 0.0
                for proxy, weight in zip(ready, weights):
                    acc += weight
                    if acc >= pick:
                        return proxy
                return ready[-1]

            # All proxies are in cooldown — wait for the earliest one
            earliest = min(
                (
                    until for key, until in self._cooldowns.items()
                    if until > now and key not in self._dead
                ),
                default=now + 0.5,
            )
            await asyncio.sleep(max(earliest - now, 0.2))

    # ── Health tracking (static lists + latency for all proxies) ──

    def record_success(self, proxy: str | None, latency: float | None = None) -> None:
        """Reset consecutive failures and update the latency estimate."""
        if proxy is None:
            return
        self._fail_counts.pop(proxy, None)
        if latency is not None and latency >= 0:
            sample = max(float(latency), 0.001)
            prev = self._latency.get(proxy)
            if prev is None:
                self._latency[proxy] = sample
            else:
                alpha = self.LATENCY_ALPHA
                self._latency[proxy] = prev * (1.0 - alpha) + sample * alpha

    def get_latency(self, proxy: str) -> float | None:
        return self._latency.get(proxy)

    def record_failure(self, proxy: str | None, cooldown: float = 3.0) -> bool:
        """Count a failed attempt.

        Returns True when the proxy was marked dead (only when
        *remove_on_fail* is enabled and FAILURE_THRESHOLD is reached).
        Otherwise the proxy is put on cooldown for *cooldown* seconds.
        """
        if proxy is None:
            return False
        count = self._fail_counts.get(proxy, 0) + 1
        self._fail_counts[proxy] = count
        if self.remove_on_fail and count >= self.FAILURE_THRESHOLD:
            self._dead.add(proxy)
            self._cooldowns.pop(proxy, None)
            return True
        try:
            seconds = max(0.0, float(cooldown))
        except (TypeError, ValueError):
            seconds = 3.0
        self._cooldowns[proxy] = time.monotonic() + seconds
        return False

    def _weight(self, key: str) -> float:
        """Scored-pool weight: score divided by measured latency."""
        score = max(self._scores.get(key, 1), 1)
        latency = self._latency.get(key)
        if not latency:
            return float(score)
        return score / max(latency, 0.05)

    def _static_weight(self, proxy: str) -> float:
        """Static-pool weight: faster proxies get more traffic."""
        latency = self._latency.get(proxy)
        if not latency:
            return 1.0
        return 1.0 / max(latency, 0.05)

    # ── Scoring API (called by Checker for scraped proxies) ──

    def score_hit(self, proxy: str | None) -> None:
        """+5 points for a working proxy."""
        if not self._scored or not proxy:
            return
        if proxy in self._scores:
            self._scores[proxy] = min(self._scores[proxy] + 5, 100)

    def set_rate_limit(self, proxy: str | None, seconds: float) -> None:
        """Mark proxy as rate-limited until *now + seconds*."""
        if not self._scored or not proxy:
            return
        try:
            seconds = max(0.0, float(seconds))
        except (TypeError, ValueError):
            seconds = 5.0
        if proxy in self._scores:
            self._rate_limited_until[proxy] = time.monotonic() + seconds

    def score_miss(self, proxy: str | None) -> None:
        """-1 point for a failed proxy.  Score ≤ 0 → removed."""
        if not self._scored or not proxy:
            return
        if proxy in self._scores:
            self._scores[proxy] -= 1
            if self._scores[proxy] <= 0:
                self._dead.add(proxy)
                self._scores.pop(proxy, None)
                self._rate_limited_until.pop(proxy, None)

    def mark_dead(self, proxy: str | None) -> None:
        if not self.remove_on_fail or proxy is None:
            return
        self._dead.add(proxy)
        self._cooldowns.pop(proxy, None)
        self._rate_limited_until.pop(proxy, None)

    def set_cooldown(self, proxy: str | None, seconds: float) -> None:
        if proxy is None:
            return
        try:
            seconds = max(0.0, float(seconds))
        except (TypeError, ValueError):
            seconds = 3.0
        self._cooldowns[proxy] = time.monotonic() + seconds

    # ── Validation (for testing proxies) ──

    async def validate(
        self,
        timeout: float = PROXY_CHECK_TIMEOUT,
        concurrency: int = PROXY_CHECK_CONCURRENCY,
        sample: int | None = None,
        check_url: str = PROXY_CHECK_URL,
    ) -> tuple[int, int]:
        """Test proxies concurrently. Returns (working, total)."""
        if self._proxyless:
            return 0, 0
        pool = list(self._proxies)
        if sample is not None:
            pool = random.sample(pool, min(max(sample, 0), len(pool)))
        working, total = await filter_working_proxies(
            pool,
            timeout=timeout,
            concurrency=concurrency,
            check_url=check_url,
        )
        return len(working), total
