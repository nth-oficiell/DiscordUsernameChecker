# ⚡ NTH Checker v3.3.2

<p align="center">
  <img src="https://img.shields.io/badge/version-3.3.2-0A84FF?style=for-the-badge" />
  <img src="https://img.shields.io/badge/python-3.9%2B-30D158?style=for-the-badge" />
  <img src="https://img.shields.io/badge/async-aiohttp-FF9F0A?style=for-the-badge" />
  <img src="https://hits.sh/github.com/nth-oficiell/DiscordUsernameChecker.svg?style=for-the-badge&label=views&color=98989D" />
</p>

<p align="center">
  <b>Tokenless Discord username availability checker. Async. Fast. Beautiful.</b><br>
  <sub><a href="https://github.com/nth-oficiell/DiscordUsernameChecker">github.com/nth-oficiell/DiscordUsernameChecker</a></sub>
</p>

---

## ✨ What is this?

NTH Checker checks Discord username availability through Discord's public username-attempt endpoint. It uses async I/O (`aiohttp`), a health-aware proxy pool, and a `rich`-powered terminal UI. **No Discord token is needed.**

---

## 🆕 What changed in 3.3

**3.3.2**
- The tool is renamed to NTH Checker (banner, version output, webhook name, docs).
- `run.bat` downloads missing files from GitHub, then starts the checker. If all files are already there, it starts right away.
- On Windows, asyncio no longer prints `ConnectionResetError` tracebacks when a proxy closes a connection. The request is still retried as usual.

**3.3.1**
- The pre-run proxy test was removed. The check starts right away; dead proxies are dropped during the run by the proxy pool.

**Faster hot path**
- Stats counters no longer take a lock or `await` on every request. They are plain counters updated on the single event loop.
- Workers take usernames from a shared iterator without a per-name lock.
- Proxy selection is lock-free. Failed/rate-limited proxies go on cooldown without blocking the other workers.
- Connections are pooled per worker (`concurrency + 10` limit) with 60 s keep-alive, so warm tunnels through proxies are reused.
- Webhook and UI work stay off the request path.

**Better proxies**
- The proxy pool tracks health and latency (smoothed average):
  - Free proxies are picked by weight = score ÷ latency, so fast working proxies get used more often.
  - Your own proxies are picked among the ready ones by weight = 1 ÷ latency once latency is known, so slow proxies get less traffic.
  - Consecutive failures on a static proxy put it on cooldown; 2 in a row remove it when auto-remove is on.
  - A `429` puts that proxy on cooldown for `retry_after`. When every remaining free proxy is only cooling down, the tool waits briefly for the earliest one instead of stopping the run.
  - On a single rotating gateway, repeated connection errors or `429`s pause all workers through the circuit breaker.
- Duplicate proxies are detected by `host:port` (ignoring login and scheme), because Discord rate-limits per IP.

**Still from 3.2**
- `--no-wizard` reuses the last proxy and username files.
- Usernames are cleaned, deduped and validated before any request.
- Unchecked names go to `results/unchecked.txt`; runs stop cleanly when proxies are exhausted.
- Atomic config writes and recovery from corrupt JSON.
- `run.sh` creates `.venv` and installs `requirements.txt`.

---

## 🚀 Quick Start

### Prerequisites

Install **Python 3.9+** — [python.org/downloads](https://python.org/downloads)

> ⚠️ On Windows: check **"Add Python to PATH"** during installation.

### Setup

**One command (macOS / Linux):**
```bash
git clone https://github.com/nth-oficiell/DiscordUsernameChecker.git
cd DiscordUsernameChecker
./run.sh
```
`run.sh` creates `.venv`, installs `requirements.txt` on first run, and starts the wizard.

**One click on Windows:**
Double-click `run.bat` (or put it alone in a folder and double-click it). It downloads the missing files from GitHub, creates `.venv`, installs `requirements.txt` on first run, and starts the wizard. If all files are already there, it starts right away.

**Manual setup (all systems):**
```bash
git clone https://github.com/nth-oficiell/DiscordUsernameChecker.git
cd DiscordUsernameChecker

python3 -m venv .venv          # macOS / Linux
python -m venv .venv           # Windows

source .venv/bin/activate      # macOS / Linux
.venv\Scripts\activate         # Windows

pip install -r requirements.txt
python checker.py
```

### Run again without the wizard

```bash
python checker.py --no-wizard
```
This reuses the saved settings and the last proxy and username files. Add `-d` / `--debug` for request logs (includes latency per request).

---

## 🖥️ Live Dashboard

```
┌─ NTH Checker · 1247/5000 (25%) · 18s ─────────────────────────────┐
│                                                                    │
│  Available   4          Taken        1243                          │
│  Req/s       823         Requests     9641                         │
│  Progress    1247/5000   Elapsed      18s                          │
│  Proxies     48 alive    Workers      active                       │
│                                                                    │
│  Recent  cloud  zen  f9  xo  aero                                  │
│  ✓ cloud  ✗ zen  ✗ f9  ✓ xo  ✓ aero  ✗ pixel  ✗ blaze  ✗ frost  │
│                                                                    │
└────────────────────────────────────────────────────────────────────┘
```

---

## 🔧 The Wizard

```
 Step 1  ● Proxies   — file, paste, or scrape public lists
 Step 2  ○ Usernames — file or generate
 Step 3  ○ Speed     — concurrency + timeout
 Step 4  ○ Webhook   — optional Discord notifications
```

Settings are saved to `data/config.json`. Pasted and scraped proxy lists are saved to `data/proxies.txt`.

---

## 🌐 Proxy Modes

| Mode | Setup | Notes |
|------|-------|-------|
| 🟢 Your proxies | file or paste | Best performance. Supports `host:port`, `user:pass@host:port`, with optional `http://` / `https://`. Dead proxies are cooled down and removed during the run. |
| 🟡 Free scrape | one key press | Scrapes 17 public HTTP proxy lists, dedupes by `host:port`, then scores and rotates them by latency. Bad proxies lose score and are dropped. Free proxies are unreliable; expect failures. |
| 🔴 Proxyless | automatic fallback | 1 worker with a delay between checks. Discord will rate-limit you; the tool waits when told to. |

Speed depends on your proxies, their latency, and Discord's rate limits. The tool honours `retry_after` cooldowns instead of retrying in a tight loop.

---

## 📁 Files & Outputs

| Path | Purpose |
|------|---------|
| `data/config.json` | Saved settings (including the webhook URL — keep it private) |
| `data/proxies.txt` | Last pasted / scraped proxy list |
| `data/names_to_check.txt` | Last generated username list |
| `results/hits.txt` | Available usernames found (appended across runs) |
| `results/unchecked.txt` | Names that could not be checked (network errors, no proxies left) |
| `logs/` | Reserved for logs |

`results/unchecked.txt` can be used as the input file for another run.

---

## 🧩 Error handling

- **429 rate limit:** reads `retry_after`. Proxyless/static modes wait or put that proxy on cooldown; scraped proxies are marked rate-limited and other proxies are used; a single rotating gateway feeds the circuit breaker.
- **Connection errors:** static proxies get a cooldown and are marked dead after 2 failures in a row (when auto-remove is on). Free proxies lose score and are dropped at 0.
- **All free proxies cooling down:** the pool waits up to 15 s for the earliest cooldown to end, then continues. If proxies are dead or the wait is longer, the run stops and saves remaining names to `results/unchecked.txt`.
- **Invalid usernames:** filtered on the client before any request is sent.
- **Webhook failures:** hits are still saved to `results/hits.txt`; the webhook retries 429 responses and flushes the last batch at shutdown.

---

## 📁 Project Structure

```
checker.py         entry point & runner
config.py          settings, Stats, JSON config, helpers
wizard.py          interactive setup, proxy scraper
proxy.py           proxy pool: health, latency, rotation, scoring
engine.py          HTTP checker, circuit breaker, webhook
ui.py              rich-powered live dashboard
run.sh             Linux/macOS launcher (creates .venv, installs requirements)
run.bat            Windows launcher (downloads missing files, creates .venv, starts)
requirements.txt   runtime dependencies
```

---

## ⚠️ Responsible use

Automated checking may conflict with Discord's Terms of Service. Use this tool at your own risk. Keep concurrency reasonable, respect rate limits, and prefer small lists. Do not use it to spam, to abuse public proxies, or to automate account creation.

---

## 🙏 Credits

- **NTH Checker** — [nth-oficiell](https://github.com/nth-oficiell)
- **Original CloudChecker author** — [cloudzik1337](https://guns.lol/cloudzik1337)
- **Original** — `old/v1_threaded/old.py`

<sub>made with DeepSeek · polished in v3.2, v3.3, v3.3.1 and v3.3.2</sub>
