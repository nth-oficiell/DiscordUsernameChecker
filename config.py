#!/usr/bin/env python3
"""CloudChecker v3.3 – Configuration, constants, helpers, and data models."""

from __future__ import annotations

import json
import os
import string
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

# ---------------------------------------------------------------------------
# Paths – resolved relative to project root
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
RESULTS_DIR = PROJECT_ROOT / "results"


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VERSION = "3.3.0"
ENDPOINT = "https://discord.com/api/v9/unique-username/username-attempt-unauthed"
USERNAME_CHARS = string.ascii_lowercase + string.digits + "_" + "."
MAX_CONCURRENCY = 2000  # hard cap — beyond this asyncio/aiohttp stalls
DEFAULT_WEBHOOK_MESSAGE = "**<name>** available | <t:time:R>"

# Neutral HTTPS endpoint used to test proxies before a run.
# It is not Discord, so validation does not spend Discord rate limits.
# Any lightweight URL returning HTTP 2xx/3xx works (e.g. gstatic.com/generate_204).
PROXY_CHECK_URL = "https://cp.cloudflare.com/generate_204"
PROXY_CHECK_TIMEOUT = 5.0
PROXY_CHECK_CONCURRENCY = 250


# ---------------------------------------------------------------------------
# Colour palette (Rich hex codes)
# ---------------------------------------------------------------------------

class C:
    """Semantic colour constants – vibrant terminal-optimized palette."""

    PRIMARY   = "#0A84FF"   # bright blue – headers, accents, borders
    SUCCESS   = "#30D158"   # bright green – available, hits
    DANGER    = "#FF453A"   # bright red – taken, errors
    WARNING   = "#FF9F0A"   # bright orange – warnings, rate-limits
    MUTED     = "#98989D"   # light gray – secondary text
    BORDER    = "#48484A"   # subtle border – cards


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def ensure_dir(*paths: str | Path) -> None:
    """Create directories if they don't exist."""
    for p in paths:
        Path(p).mkdir(parents=True, exist_ok=True)


def ensure_file(filepath: str | Path, *, clean: bool = False) -> None:
    """Create a file (and its parents). If *clean*, truncate it."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    if clean or not path.exists():
        path.write_text("", encoding="utf-8")


def load_lines(filepath: str | Path) -> list[str]:
    """Read non-empty lines from a file. Returns [] if missing."""
    path = Path(filepath)
    if not path.exists() or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def clamp_int(value, default: int, minimum: int, maximum: int | None = None) -> int:
    """Convert *value* to an int and clamp it to [minimum, maximum]."""
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    result = max(minimum, result)
    if maximum is not None:
        result = min(result, maximum)
    return result


def is_valid_username(name: str) -> bool:
    """Check whether a username passes Discord's basic client-side rules.

    - 2–32 characters
    - only a–z, 0–9, '_', '.'
    - no consecutive dots ('..')
    - cannot start or end with a dot
    """
    if not (2 <= len(name) <= 32):
        return False
    if ".." in name:
        return False
    if name.startswith(".") or name.endswith("."):
        return False
    return all(c in USERNAME_CHARS for c in name)


def clean_usernames(names: Iterable[str]) -> tuple[list[str], int]:
    """Normalize, validate and dedupe usernames.

    Discord usernames are lower-case, so input is lower-cased. Returns
    ``(valid_unique_names, skipped_count)`` where *skipped_count* counts
    invalid or duplicate entries.
    """
    seen: set[str] = set()
    cleaned: list[str] = []
    skipped = 0
    for raw in names:
        name = raw.strip().lower()
        if not name:
            continue
        if name in seen or not is_valid_username(name):
            skipped += 1
            continue
        seen.add(name)
        cleaned.append(name)
    return cleaned, skipped


# ---------------------------------------------------------------------------
# Persistent JSON config
# ---------------------------------------------------------------------------

class Config:
    """JSON-backed persistent config with in-memory caching."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else DATA_DIR / "config.json"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._data: dict = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists() or self._path.stat().st_size == 0:
            self._save()
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("config root must be a JSON object")
            self._data = data
        except (json.JSONDecodeError, OSError, ValueError):
            # Keep the broken file for inspection, then start fresh.
            try:
                self._path.replace(self._path.with_name(self._path.name + ".bak"))
            except OSError:
                pass
            self._data = {}
            self._save()

    def _save(self) -> None:
        """Write atomically so a crash cannot leave a half-written config."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value) -> None:
        self._data[key] = value
        self._save()

    def get_all(self) -> dict:
        return dict(self._data)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class AppSettings:
    """Application-level settings (from CLI args)."""
    debug: bool = False
    verbose: bool = False
    no_wizard: bool = False


@dataclass
class RunConfig:
    """All user choices gathered during setup."""
    proxies: list[str]
    remove_bad_proxies: bool
    usernames: list[str]
    concurrency: int
    timeout: int
    scraped: bool = False
    webhook_url: str | None = None
    webhook_message: str | None = None


@dataclass
class Stats:
    """Stats counters. Lock-free: one event loop, updates contain no awaits."""
    requests: int = 0
    works: int = 0
    taken: int = 0
    ratelimited: int = 0
    circuit_opens: int = 0
    rps: float = 0.0
    checks_rps: float = 0.0
    peak_rps: float = 0.0
    best_streak: int = 0
    _streak: int = 0

    def inc_requests(self, count: int = 1) -> None:
        self.requests += count

    def inc_works(self) -> None:
        self.works += 1
        self._streak += 1
        if self._streak > self.best_streak:
            self.best_streak = self._streak

    def inc_taken(self) -> None:
        self.taken += 1
        self._streak = 0

    def inc_ratelimited(self) -> None:
        self.ratelimited += 1

    def inc_circuit_open(self) -> None:
        self.circuit_opens += 1

    def set_rps(self, value: float) -> None:
        self.rps = value
        if value > self.peak_rps:
            self.peak_rps = value

    def set_checks_rps(self, value: float) -> None:
        self.checks_rps = value

    def snapshot(self) -> dict:
        return {
            "requests": self.requests,
            "works": self.works,
            "taken": self.taken,
            "ratelimited": self.ratelimited,
            "circuit_opens": self.circuit_opens,
            "rps": self.rps,
            "checks_rps": self.checks_rps,
            "peak_rps": self.peak_rps,
            "best_streak": self.best_streak,
        }
