<div align="center">

# ⏱️ Attendance Clock Bot

### An idempotent web attendance bot — and the story of making a scheduled job *actually reliable*

**Clocks in/out on a web portal on a schedule. The interesting part isn't the Selenium — it's the three architectures it took to make a "simple cron job" fire reliably every single workday.**

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](https://python.org)
[![Selenium](https://img.shields.io/badge/Selenium-4.x-43B02A?logo=selenium&logoColor=white)](https://selenium.dev)
[![systemd](https://img.shields.io/badge/systemd-timers-30B6E6?logo=linux&logoColor=white)](https://www.freedesktop.org/software/systemd/man/systemd.timer.html)
[![License](https://img.shields.io/badge/License-MIT-3DA639)](LICENSE)

</div>

> **Note on privacy:** this is a sanitized, generic version of a bot I run in production. No employer, portal URL, or credentials are included — everything sensitive comes from environment variables.

---

## What it does

A headless browser logs into a web attendance portal twice a day and clicks **clock-in** in the morning / **clock-out** in the evening — but only if it actually needs to. It reads the portal's current state and is **idempotent**: it never double-clocks, and a manual clock-in by the user is detected and respected.

That part is easy. The hard part — and the reason this repo exists — is making a scheduled job **fire reliably, unattended, every workday, for months**. That took three different architectures.

---

## 🏛️ The architecture story

```mermaid
flowchart TD
    subgraph V1 [v1 · GitHub Actions cron as the clock]
        A1[schedule: cron] --> A2[run bot]
    end
    subgraph V2 [v2 · Cloudflare Worker as the clock]
        B1[Worker cron] -->|workflow_dispatch API| B2[GitHub Actions runner]
        B3[schedule: backup] -.redundant.-> B2
    end
    subgraph V3 [v3 · Self-hosted on a 24/7 mini-PC]
        C1[systemd timer] --> C2[run bot on home box]
    end

    V1 -->|"❌ crons drop & drift 1-1.5h"| V2
    V2 -->|"❌ login times out from datacenter IPs"| V3
    V3 -->|"✅ reliable"| DONE([Runs every workday])

    classDef bad fill:#7f1d1d,stroke:#f87171,color:#fef2f2;
    classDef good fill:#064e3b,stroke:#34d399,color:#ecfdf5;
    class DONE good;
```

### v1 — GitHub Actions `schedule` *(the naive version)*
Put a `cron:` in a workflow, done. Except GitHub's scheduled events are **best-effort**: under load they get **delayed 1–1.5 h or dropped entirely**. Some days the bot fired late; some days it never fired and nobody knew. A clock-in bot that silently skips days is worse than no bot.

**Lesson:** a cron you don't control is a *suggestion*, not a schedule.

### v2 — Cloudflare Worker as the real clock
Move the *timekeeping* to a Cloudflare Worker (cron triggers there start in ~4–7 s, no queue) that calls GitHub's `workflow_dispatch` API to launch the runner on time. GitHub's own `schedule` stays as a **redundant backup** — belt and suspenders, and the bot's idempotency makes duplicate fires harmless.

Timing was now solid. New failure surfaced: the portal **timed out on login from GitHub's datacenter IPs** (cloud IP ranges get throttled / treated as suspicious). The job fired perfectly and then couldn't log in.

**Lesson:** fixing the trigger exposed the *next* weakest link — the runner's network identity.

### v3 — Self-hosted on a 24/7 mini-PC *(the version that works)*
Run it on an always-on mini-PC at home under **systemd timers**. Residential IP → no login throttling. Full control over the clock, the browser, and retries. ~20 W, runs unattended for months.

**Lesson:** the right place for a small, private, always-on job is often a box you own — not someone else's CI.

> Both schedulers are included in this repo: [`examples/github-actions/clock.yml`](examples/github-actions/clock.yml) (v2) and [`systemd/`](systemd/) (v3). The bot logic (`clock_bot.py`) is identical across them — the scheduler is swappable.

---

## 🔁 Idempotency — never double-clock

The bot never assumes state; it reads what the portal **offers** and reconciles it with what it came to do:

```mermaid
flowchart TD
    S([Trigger: action = in/out]) --> W{In allowed<br/>time window?}
    W -- no --> OW[["OUT_OF_WINDOW (silent)"]]:::warn
    W -- yes --> L{Login OK?}
    L -- no --> R{Retries left?}
    R -- yes --> L
    R -- no --> ERR[["ERROR → alert"]]:::bad
    L -- yes --> P[Read button the portal offers]
    P --> D{action vs offered}
    D -- "in + Start" --> CI[["CLOCKED in ✅"]]:::good
    D -- "in + Finish" --> AL[["ALREADY (no-op)"]]:::warn
    D -- "out + Finish" --> CO[["CLOCKED out ✅"]]:::good
    D -- "out + Start" --> NA[["NOT_APPLICABLE (no-op)"]]:::warn
    D -- "unexpected" --> MM[["MISMATCH → alert"]]:::bad

    classDef good fill:#064e3b,stroke:#34d399,color:#ecfdf5;
    classDef warn fill:#78350f,stroke:#fbbf24,color:#fffbeb;
    classDef bad fill:#7f1d1d,stroke:#f87171,color:#fef2f2;
```

This is what makes the redundant triggers safe: if two schedulers both fire, the second run sees a shift already open, reports `ALREADY`, and clicks nothing.

---

## 🕵️ Anti-pattern: don't look like a robot

A bot that clocks in at **exactly 07:55:00 every single day** is trivially detectable. The systemd timers use `RandomizedDelaySec=600` to spread each day's run across a ±5-minute jitter window — natural-looking timestamps, no fixed fingerprint. The catch worth knowing: with independent jitter on both ends, set the **nominal gap** so the *worst case* still meets your minimum workday (nominal 9h00m → floor 8h50m).

---

## 🛡️ Reliability features

| Feature | Why it's there |
|---|---|
| **Idempotent** (`ALREADY`/`NOT_APPLICABLE`) | Safe under duplicate/redundant triggers and manual clocking |
| **Retries + backoff** | Portals are flaky; 3 attempts before giving up |
| **Time windows** | Refuses to act outside sane hours, even if mis-triggered |
| **Weekend + holiday gating** (two layers) | Workflow check + in-code check — defense in depth |
| **`--is-last` alerting** | Only the *final* trigger of a window alerts "do it manually" — no premature noise |
| **Screenshots on every outcome** | Visual evidence for debugging unattended runs |
| **Structured result** (`STATUS\|HOUR\|MESSAGE`) | The scheduler decides notifications from a clean contract |
| **Timestamp jitter** | Avoids a robotic, fixed-minute fingerprint |

---

## 🛠️ Tech Stack

| Layer | Technology |
|---|---|
| Automation | Selenium (headless Chrome) + webdriver-manager |
| Scheduler (cloud) | Cloudflare Worker → GitHub Actions `workflow_dispatch` |
| Scheduler (self-hosted) | systemd timers on a 24/7 Linux mini-PC |
| Runtime | Python 3.11+, `zoneinfo` for TZ correctness |

---

## 🚀 Setup

All secrets come from the environment — copy `.env.example` to `.env` first.

**Local / manual:**
```bash
pip install -r requirements.txt
cp .env.example .env   # fill in PORTAL_URL / CLOCK_USER / CLOCK_PASS
python clock_bot.py --action in --dry-run    # navigates & decides, clicks nothing
python clock_bot.py --action in              # for real
```

**Self-hosted (systemd, the production setup):**
```bash
# edit systemd/*.service|*.timer (replace USER, paths) then:
sudo cp systemd/clock-*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now clock-in.timer clock-out.timer
systemctl list-timers 'clock-*'
```

**GitHub Actions:** copy [`examples/github-actions/clock.yml`](examples/github-actions/clock.yml) into `.github/workflows/` in your own repo, then set repo **secrets** `PORTAL_URL`, `CLOCK_USER`, `CLOCK_PASS` and (optionally) a repo **variable** `TZ_NAME`. It runs on the redundant schedule described above. *(Kept under `examples/` here so it isn't an active workflow in this showcase repo.)*

---

## 🧠 Lessons (the TL;DR)

1. **A cron you don't own is a suggestion.** If reliability matters, control the clock.
2. **Every fix reveals the next weakest link** — trigger → network identity → host.
3. **Idempotency is what makes redundancy safe.** Read state, don't assume it.
4. **Unattended means observable** — screenshots, structured results, and an alert that fires only when a human actually needs to act.

---

<div align="center">
<sub>A small job, taken seriously. Built and run in a home lab.</sub>
</div>
