import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from expiry_calendar import get_expiry_status

IST = timezone(timedelta(hours=5, minutes=30))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def check_secrets():
    missing = []
    if not os.environ.get("IND_ACCESS_TOKEN", "").strip():
        missing.append("IND_ACCESS_TOKEN")
    if not (
        os.environ.get("TG_BOT_TOKEN", "").strip()
        or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    ):
        missing.append("TG_BOT_TOKEN (or TELEGRAM_BOT_TOKEN)")
    if not (
        os.environ.get("TG_CHAT_ID", "").strip()
        or os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    ):
        missing.append("TG_CHAT_ID (or TELEGRAM_CHAT_ID)")
    if missing:
        print("⚠️ Missing GitHub Secrets / env vars:", ", ".join(missing))
    return len(missing) == 0


def start_script(filename, extra_env=None):
    path = os.path.join(BASE_DIR, filename)
    if not os.path.exists(path):
        print(f"⚠️ {filename} repo-la illa — skip pannugiren.")
        return None
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    if extra_env:
        env.update(extra_env)
    print(f"▶️ Starting {filename}...")
    return subprocess.Popen([sys.executable, "-u", path], env=env, cwd=BASE_DIR)


def stop_all(procs):
    for name, proc in procs:
        if proc.poll() is None:
            print(f"⏹️ Stopping {name}...")
            proc.terminate()
    deadline = time.time() + 10
    for _, proc in procs:
        if proc.poll() is None:
            rem = max(0, deadline - time.time())
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                proc.kill()


def main():
    now = datetime.now(IST)
    force_expiry = os.environ.get("FORCE_EXPIRY", "false").strip().lower() == "true"
    st = get_expiry_status(now.date())

    print(
        f"[{now.strftime('%Y-%m-%d %H:%M IST')}] "
        f"Trading={st['is_trading_day']} | "
        f"NIFTY_EXP={st['nifty_expiry']} | SENSEX_EXP={st['sensex_expiry']} | "
        f"FORCE_EXPIRY={force_expiry}"
    )

    check_secrets()

    if not st["is_trading_day"] and not force_expiry:
        print("🛑 Weekend or Market Holiday. Exiting cleanly.")
        return

    expiry_indices = []
    if st["nifty_expiry"] or force_expiry:
        expiry_indices.append("NIFTY")
    if st["sensex_expiry"] or force_expiry:
        expiry_indices.append("SENSEX")

    procs = []

    def _handle_sig(signum, frame):
        print(f"Signal {signum} received — shutting down scripts...")
        stop_all(procs)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    # 1. FCR runs every trading day
    p_fcr = start_script("fcr_alert.py")
    if p_fcr:
        procs.append(("fcr_alert.py", p_fcr))

    # 2. STR (st_scalp_alert.py) & Gamma Blast run only on expiry days
    if expiry_indices:
        exp_env = {"EXPIRY_INDICES": ",".join(expiry_indices)}
        print(f"🔥 Expiry session active for: {exp_env['EXPIRY_INDICES']}")
        p_str = start_script("st_scalp_alert.py", extra_env=exp_env)
        if p_str:
            procs.append(("st_scalp_alert.py", p_str))
        p_gamma = start_script("gamma_alert.py", extra_env=exp_env)
        if p_gamma:
            procs.append(("gamma_alert.py", p_gamma))
    else:
        print("ℹ️ Not an expiry day — only FCR runs today (STR & Gamma skipped).")

    if not procs:
        print("⚠️ No scripts were started.")
        return

    try:
        while any(proc.poll() is None for _, proc in procs):
            time.sleep(5)
    except KeyboardInterrupt:
        stop_all(procs)
        return

    print("✅ All scripts finished:")
    failed = False
    for name, proc in procs:
        print(f"   - {name}: exit code {proc.returncode}")
        if proc.returncode not in (0, None):
            failed = True
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
