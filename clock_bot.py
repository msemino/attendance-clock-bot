"""
portal-sentinel — idempotent scheduled action on an authenticated web portal.

Drives a headless browser to a portal, logs in (a real login = a synthetic
monitor), and performs a stateful two-step action *only if it actually needs
to*. Reference action: a two-state check-in / check-out. The runner is
idempotent: it reads what the portal currently offers and never repeats a
completed action.

Designed to be triggered by an external scheduler (a Cloudflare Worker, a
systemd timer, or a GitHub Actions cron) — see the README for the architecture
story behind that decision.

Config comes entirely from environment variables (no secrets in code):
    PORTAL_URL   full URL of the portal login page
    PORTAL_USER   username
    PORTAL_PASS   password
    TZ_NAME      IANA timezone (default: America/Argentina/Buenos_Aires)
"""

import time
import sys
import os
import random
import argparse
import traceback
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

# --- CONFIG (everything from the environment; nothing sensitive in code) ---
PORTAL_URL = os.environ.get("PORTAL_URL")
TZ = ZoneInfo(os.environ.get("TZ_NAME", "America/Argentina/Buenos_Aires"))
PORTAL_USER = os.environ.get("PORTAL_USER")
PORTAL_PASS = os.environ.get("PORTAL_PASS")

# Allowed windows (local time). Outside the window the bot does NOT clock.
# Wide windows on purpose: they also catch best-effort scheduler triggers that
# arrive late (see the GitHub Actions cron drift discussion in the README).
CLOCK_IN_WINDOW = (dtime(6, 0), dtime(10, 0))     # target ~08:00
CLOCK_OUT_WINDOW = (dtime(16, 30), dtime(18, 30))  # target ~16:30

# Retries on transient failures (slow portal, timeout, etc.)
MAX_RETRIES = 3
BACKOFF_SECONDS = 15

# Structured result the calling workflow reads to decide notifications.
RESULT_FILE = "result.txt"


class Logger:
    @staticmethod
    def log(kind, message):
        ts = datetime.now(TZ).strftime("%H:%M:%S")
        print(f"[{kind}] {ts} - {message}", flush=True)


def now_local():
    return datetime.now(TZ)


def write_result(status, message, hour=None):
    """STATUS|HOUR|MESSAGE -> file + GITHUB_OUTPUT. Status is one of:
    CLOCKED / ALREADY / OUT_OF_WINDOW / NOT_APPLICABLE / MISMATCH / ERROR
    """
    hour = hour or now_local().strftime("%H:%M:%S")
    line = f"{status}|{hour}|{message}"
    try:
        with open(RESULT_FILE, "w", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:
        Logger.log("WARN", f"Could not write {RESULT_FILE}: {e}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        try:
            with open(gh_out, "a", encoding="utf-8") as f:
                f.write(f"status={status}\n")
                f.write(f"hour={hour}\n")
                f.write(f"detail={message}\n")
        except Exception as e:
            Logger.log("WARN", f"Could not write GITHUB_OUTPUT: {e}")
    Logger.log("RESULT", line)


def human_pause(base=2, spread=2):
    time.sleep(random.uniform(base, base + spread))


def in_window(action):
    n = now_local().time().replace(microsecond=0)
    lo, hi = CLOCK_IN_WINDOW if action == "in" else CLOCK_OUT_WINDOW
    return (lo <= n <= hi), n, lo, hi


def login_succeeded(driver):
    """Heuristic: look for visible error copy, or a still-visible password field."""
    lower = "translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')"
    error_indicators = driver.find_elements(
        By.XPATH,
        f"//*[contains({lower}, 'credential') or "
        f"contains({lower}, 'incorrect password') or "
        f"contains({lower}, 'user not found') or "
        f"contains({lower}, 'authentication error') or "
        f"contains({lower}, 'expired')]",
    )
    for el in error_indicators:
        if el.is_displayed():
            return False, el.text.strip()
    for pf in driver.find_elements(By.XPATH, "//input[@type='password']"):
        if pf.is_displayed():
            return False, "Password field still visible — login not completed"
    return True, "OK"


def classify_button(text):
    """Map the portal's action button text to 'start' | 'finish' | 'other'."""
    t = text.lower()
    if "finish" in t or "finalizar" in t or "clock out" in t:
        return "finish"
    if "start" in t or "iniciar" in t or "register" in t or "clock in" in t:
        return "start"
    return "other"


def one_attempt(action, dry_run):
    """One full pass. Returns (status, message). Raises only on transient
    failures, so the retry loop can catch them."""
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1920,1080")
    opts.add_argument("--ignore-certificate-errors")
    opts.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    driver = None
    try:
        service = Service(ChromeDriverManager().install())
        driver = webdriver.Chrome(service=service, options=opts)
        wait = WebDriverWait(driver, 40)

        Logger.log("INFO", "Opening portal...")
        driver.get(PORTAL_URL)
        human_pause()

        Logger.log("INFO", "Submitting credentials...")
        user_field = wait.until(
            EC.presence_of_element_located(
                (By.XPATH, "//input[@type='text' or @type='email']")
            )
        )
        user_field.send_keys(PORTAL_USER)
        pass_field = driver.find_element(By.XPATH, "//input[@type='password']")
        pass_field.send_keys(PORTAL_PASS + Keys.RETURN)

        time.sleep(10)
        driver.save_screenshot("post_login.png")
        Logger.log("INFO", f"Post-login URL: {driver.current_url}")

        ok, msg = login_succeeded(driver)
        if not ok:
            # Login failure is transient/serious -> let the retry loop handle it.
            raise RuntimeError(f"Login failed: {msg}")
        Logger.log("INFO", "Login verified OK.")

        # Open the action menu (button text varies by portal/locale).
        lower = "translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')"
        menu_xpath = (
            f"//button[contains({lower}, 'clock') or contains({lower}, 'fichar') "
            f"or contains({lower}, 'attendance') or contains({lower}, 'remote')]"
        )
        btn_menu = wait.until(EC.element_to_be_clickable((By.XPATH, menu_xpath)))
        Logger.log("INFO", f"Menu button: '{btn_menu.text.strip()}'")
        btn_menu.click()
        human_pause()

        # Find whatever action the portal is currently offering.
        action_xpath = (
            f"//button[contains({lower}, 'start') or contains({lower}, 'finish') "
            f"or contains({lower}, 'iniciar') or contains({lower}, 'finalizar') "
            f"or contains({lower}, 'register')]"
        )
        btn_action = wait.until(EC.element_to_be_clickable((By.XPATH, action_xpath)))
        btn_text = btn_action.text.strip()
        offered = classify_button(btn_text)
        Logger.log("INFO", f"Portal offers: '{btn_text}' -> {offered}")

        # --- IDEMPOTENCY: decide from what the portal offers vs what we came to do ---
        if action == "in":
            if offered == "start":
                if dry_run:
                    return "CLOCKED", f"DRY-RUN: would clock IN (button '{btn_text}')"
                btn_action.click()
                time.sleep(5)
                driver.save_screenshot("clock_ok.png")
                return "CLOCKED", f"Clocked in (button '{btn_text}')"
            if offered == "finish":
                # A shift is already open -> clock-in already happened.
                driver.save_screenshot("current_state.png")
                return "ALREADY", "Already clocked in (portal offers Finish)"
            driver.save_screenshot("mismatch.png")
            return "MISMATCH", f"Expected Start but portal offers '{btn_text}'"

        else:  # action == "out"
            if offered == "finish":
                if dry_run:
                    return "CLOCKED", f"DRY-RUN: would clock OUT (button '{btn_text}')"
                btn_action.click()
                time.sleep(5)
                driver.save_screenshot("clock_ok.png")
                return "CLOCKED", f"Clocked out (button '{btn_text}')"
            if offered == "start":
                # No open shift to close: either already closed, or never opened.
                # SAFETY: never click Start while in clock-out mode.
                driver.save_screenshot("current_state.png")
                return "NOT_APPLICABLE", "No open shift to close (portal offers Start)"
            driver.save_screenshot("mismatch.png")
            return "MISMATCH", f"Expected Finish but portal offers '{btn_text}'"

    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass


def run(action, is_last, dry_run):
    Logger.log("INFO", f"portal-sentinel — action={action} is_last={is_last} dry_run={dry_run}")

    if not PORTAL_URL or not PORTAL_USER or not PORTAL_PASS:
        write_result("ERROR", "Missing PORTAL_URL / PORTAL_USER / PORTAL_PASS")
        sys.exit(1)

    # 2nd line of defense: block weekends even if the scheduler fired.
    # (1st line is the workflow's holiday/weekend check.)
    dow = now_local().weekday()  # 0=Mon … 4=Fri, 5=Sat, 6=Sun
    if dow >= 5:
        day = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][dow]
        msg = f"Today is {day} — only Mon-Fri. Nothing to do."
        Logger.log("WARN", msg)
        write_result("OUT_OF_WINDOW", msg)
        sys.exit(0)

    ok, now, lo, hi = in_window(action)
    if not ok:
        msg = f"Ran at {now}, outside allowed window [{lo}-{hi}] for {action}"
        Logger.log("WARN", msg)
        write_result("OUT_OF_WINDOW", msg)
        sys.exit(0)  # not a technical error
    Logger.log("INFO", f"In window: {now} within [{lo}-{hi}]")

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            if attempt > 1:
                Logger.log("INFO", f"Retry {attempt}/{MAX_RETRIES} (backoff {BACKOFF_SECONDS}s)...")
                time.sleep(BACKOFF_SECONDS)
            status, message = one_attempt(action, dry_run)
            write_result(status, message)
            if status == "CLOCKED":
                Logger.log("OK", message)
                sys.exit(0)
            if status in ("ALREADY", "NOT_APPLICABLE"):
                Logger.log("INFO", message)
                sys.exit(0)
            if status == "MISMATCH":
                Logger.log("ERROR", message)
                sys.exit(2)
            raise RuntimeError(f"Unexpected status: {status} - {message}")
        except SystemExit:
            raise
        except Exception as e:
            last_error = e
            Logger.log("ERROR", f"Attempt {attempt} failed: {e}")

    detail = f"Exhausted {MAX_RETRIES} attempts. Last error: {last_error}"
    Logger.log("ERROR", detail)
    write_result("ERROR", detail)
    sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="portal-sentinel — idempotent scheduled web portal action / synthetic login monitor")
    parser.add_argument("--action", choices=["in", "out"], required=True)
    parser.add_argument("--is-last", action="store_true",
                        help="Marks the last trigger of the window (drives the 'do it manually' alert)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Navigates and decides but does NOT click the final button")
    args = parser.parse_args()

    try:
        run(args.action, args.is_last, args.dry_run)
    except SystemExit:
        raise
    except Exception as e:
        # Safety net: nothing ends without leaving a result.
        Logger.log("ERROR", f"Uncaught exception: {e}")
        traceback.print_exc()
        write_result("ERROR", f"Uncaught exception: {e}")
        sys.exit(1)
