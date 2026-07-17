<div align="center">

# 🛰️ portal-sentinel

### A resilient runner for scheduled, unattended web actions — and a synthetic login monitor for authenticated portals

**Logs into a web portal on a schedule with a *real browser*, does one thing, and reports what it saw. The interesting part isn't the Selenium — it's the three architectures it took to make a "simple cron job" fire reliably every single day, for months, unattended.**

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](https://python.org)
[![Selenium](https://img.shields.io/badge/Selenium-4.x-43B02A?logo=selenium&logoColor=white)](https://selenium.dev)
[![systemd](https://img.shields.io/badge/systemd-timers-30B6E6?logo=linux&logoColor=white)](https://www.freedesktop.org/software/systemd/man/systemd.timer.html)
[![License](https://img.shields.io/badge/License-MIT-3DA639)](LICENSE)

</div>

> **Note on privacy:** this is a sanitized, generic version of a bot I run in production. No portal URL, employer, or credentials are included — everything sensitive comes from environment variables.

---

## Why this exists

Two real needs, one shape of problem:

1. **Synthetic login monitoring.** A plain HTTP `200` doesn't tell you a portal actually *works*. `portal-sentinel` drives a **real headless browser**, performs a **real login**, and captures a **screenshot as evidence** — so you find out the auth flow broke *before* your users do. (In practice this is exactly how it caught an upstream portal being intermittently unreachable at specific hours — the "login timeout" story below.)
2. **Reliable scheduled web actions (RPA).** Some recurring web task has to happen in a time window, unattended, and *must not* be silently skipped. The runner reads the portal's current state and acts **idempotently** — it never repeats an action that's already done.

The **action is pluggable** and the **scheduler is swappable**. The reference action shipped here is a two-state check-in / check-out on a portal (a clean example of "an authenticated, stateful, twice-a-day web transaction"); swap in your own — a health check, a form submission, a session keep-alive — and the reliability machinery underneath is identical.

The easy part is the click. The hard part — and the reason this repo exists — is making a scheduled job **fire reliably, unattended, every day, for months**. That took three architectures.

---

## 🏛️ The architecture story

```mermaid
flowchart TD
    subgraph V1 [v1 · GitHub Actions cron as the clock]
        A1[schedule: cron] --> A2[run job]
    end
    subgraph V2 [v2 · Cloudflare Worker as the clock]
        B1[Worker cron] -->|workflow_dispatch API| B2[GitHub Actions runner]
        B3[schedule: backup] -.redundant.-> B2
    end
    subgraph V3 [v3 · Self-hosted on a 24/7 mini-PC]
        C1[systemd timer] --> C2[run job on owned box]
    end

    V1 -->|"❌ crons drop & drift 1-1.5h"| V2
    V2 -->|"❌ login times out from datacenter IPs"| V3
    V3 -->|"✅ reliable"| DONE([Runs every day])

    classDef bad fill:#7f1d1d,stroke:#f87171,color:#fef2f2;
    classDef good fill:#064e3b,stroke:#34d399,color:#ecfdf5;
    class DONE good;
```

### v1 — GitHub Actions `schedule` *(the naive version)*
Put a `cron:` in a workflow, done. Except GitHub's scheduled events are **best-effort**: under load they get **delayed 1–1.5 h or dropped entirely**. Some days the job fired late; some days it never fired and nobody knew. A monitor that silently skips days is worse than no monitor.

**Lesson:** a cron you don't control is a *suggestion*, not a schedule.

### v2 — Cloudflare Worker as the real clock
Move the *timekeeping* to a Cloudflare Worker (cron triggers there start in ~4–7 s, no queue) that calls GitHub's `workflow_dispatch` API to launch the runner on time. GitHub's own `schedule` stays as a **redundant backup** — belt and suspenders, and the job's idempotency makes duplicate fires harmless.

Timing was now solid. New failure surfaced: the portal **timed out on login from GitHub's datacenter IPs** (cloud IP ranges get throttled / treated as suspicious). The job fired perfectly and then couldn't log in — *which is exactly the kind of real-world degradation a synthetic monitor should surface.*

**Lesson:** fixing the trigger exposed the *next* weakest link — the runner's network identity.

### v3 — Self-hosted on a 24/7 mini-PC *(the version that works)*
Run it on an always-on mini-PC under **systemd timers**. Residential IP → no login throttling. Full control over the clock, the browser, and retries. ~20 W, runs unattended for months.

**Lesson:** the right place for a small, private, always-on job is often a box you own — not someone else's CI.

> Both schedulers are included: [`examples/github-actions/`](examples/github-actions/) (v2) and [`systemd/`](systemd/) (v3). The job logic is identical across them — the scheduler is swappable.

---

## 🔁 Idempotency — read state, never assume it

The runner never assumes state; it reads what the portal **offers** and reconciles it with what it came to do. (Outcome labels below are for the reference check-in/out action.)

```mermaid
flowchart TD
    S([Trigger: action = A/B]) --> W{In allowed<br/>time window?}
    W -- no --> OW[["OUT_OF_WINDOW (silent)"]]:::warn
    W -- yes --> L{Login OK?}
    L -- no --> R{Retries left?}
    R -- yes --> L
    R -- no --> ERR[["ERROR → alert"]]:::bad
    L -- yes --> P[Read what the portal offers]
    P --> D{intended vs offered}
    D -- "A + Start" --> CI[["ACTION A done ✅"]]:::good
    D -- "A + Finish" --> AL[["ALREADY (no-op)"]]:::warn
    D -- "B + Finish" --> CO[["ACTION B done ✅"]]:::good
    D -- "B + Start" --> NA[["NOT_APPLICABLE (no-op)"]]:::warn
    D -- "unexpected" --> MM[["MISMATCH → alert"]]:::bad

    classDef good fill:#064e3b,stroke:#34d399,color:#ecfdf5;
    classDef warn fill:#78350f,stroke:#fbbf24,color:#fffbeb;
    classDef bad fill:#7f1d1d,stroke:#f87171,color:#fef2f2;
```

This is what makes the redundant triggers safe: if two schedulers both fire, the second run sees the action already done, reports `ALREADY`, and clicks nothing.

---

## ⏱️ Jitter: spread the load, avoid a synchronized spike

Firing at **exactly the same second every day** hammers the target at a fixed instant and creates a brittle, fixed-minute fingerprint. The systemd timers use `RandomizedDelaySec=600` to spread each run across a **10-minute window** — `systemd` delays by a random `0..600s`, always *forward*, never earlier. The target sees naturally-paced traffic instead of a synchronized spike. The catch worth knowing: if your two daily runs have a **minimum-gap constraint** between them, size the *nominal* gap so the *worst case* jitter still satisfies it (e.g. nominal 9h00m → floor 8h50m).

---

## 🛡️ Reliability features

| Feature | Why it's there |
|---|---|
| **Idempotent** (`ALREADY` / `NOT_APPLICABLE`) | Safe under duplicate/redundant triggers and manual intervention |
| **Retries + backoff** | Portals are flaky; 3 attempts before giving up |
| **Time windows** | Refuses to act outside sane hours, even if mis-triggered |
| **Weekend + holiday gating** (two layers) | Workflow check + in-code check — defense in depth |
| **`--is-last` contract** | The workflow computes which trigger is the last chance of the window and passes the flag; the runner logs it and reports its status. **This repo ships the contract and the structured result, not a notifier** — the caller decides what to do with them |
| **Screenshots on every outcome that opens a browser** | `post_login.png` always, plus `clock_ok` / `current_state` / `mismatch` per branch. `OUT_OF_WINDOW` has none by definition: it returns before launching Chrome |
| **Structured result** (`STATUS\|HOUR\|MESSAGE`) | The scheduler decides notifications from a clean contract |
| **Timestamp jitter** | Spreads load; no synchronized spike on the target |

---

**See it decide:** the [project page](https://portal-sentinel.vercel.app) runs these five outcomes — clocks in, already clocked in, nothing to close, outside the window, portal misbehaves — as a live diagram.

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
cp .env.example .env   # fill in PORTAL_URL / PORTAL_USER / PORTAL_PASS
python clock_bot.py --action in --dry-run    # navigates & decides, clicks nothing
python clock_bot.py --action in              # for real
```

**Self-hosted (systemd, the production setup):**
```bash
# edit systemd/*.service|*.timer (replace USER, paths) then:
sudo cp systemd/*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now portal-in.timer portal-out.timer
systemctl list-timers 'portal-*'
```

**GitHub Actions:** copy the workflow from [`examples/github-actions/`](examples/github-actions/) into `.github/workflows/` in your own repo, then set repo **secrets** `PORTAL_URL`, `PORTAL_USER`, `PORTAL_PASS` and (optionally) a repo **variable** `TZ_NAME`. It runs on the redundant schedule described above. *(Kept under `examples/` here so it isn't an active workflow in this showcase repo.)*

---

## 🧠 Lessons (the TL;DR)

1. **A cron you don't own is a suggestion.** If reliability matters, control the clock.
2. **Every fix reveals the next weakest link** — trigger → network identity → host.
3. **Idempotency is what makes redundancy safe.** Read state, don't assume it.
4. **Unattended means observable** — screenshots, structured results, a dead-man's switch, and an alert that fires only when a human actually needs to act.

---

<div align="center">
<sub>A small job, taken seriously — reliability engineering on a scheduled web task.</sub>
</div>
