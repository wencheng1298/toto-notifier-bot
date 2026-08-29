#!/usr/bin/env python3
"""One-time setup: minimum payout, chat ID, and the cron schedule.

    python setup.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

import formatting as fmt

HERE = Path(__file__).resolve().parent
ENV_PATH = HERE / ".env"
PYTHON = HERE / ".venv" / "bin" / "python"

CRON_MARKER = "# toto-notifier"
LAUNCHD_LABEL = "com.toto-notifier"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
LOG_PATH = HERE / "notifier.log"

# Every 30 minutes, running both checks. One schedule covers both because the
# script decides for itself what's due, and the state file stops it repeating.
#
# On macOS this is a launchd agent rather than cron, for one reason: cron has
# no catch-up. If the laptop is shut at 9am, cron simply skips that run and
# the pre-draw heads-up is lost. launchd runs a missed StartInterval job when
# the machine wakes, and RunAtLoad fires it again at login after a boot - so a
# machine that was off all morning still alerts you the moment it's back, as
# long as the draw hasn't closed yet.
INTERVAL_SECONDS = 1800

PLIST_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" \
"http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python}</string>
        <string>{script}</string>
        <string>--quiet</string>
    </array>
    <key>WorkingDirectory</key>
    <string>{workdir}</string>
    <key>StartInterval</key>
    <integer>{interval}</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{log}</string>
    <key>StandardErrorPath</key>
    <string>{log}</string>
</dict>
</plist>
"""


def ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nSetup cancelled.")
        raise SystemExit(1)
    return answer or (default or "")


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


def write_env(values: dict[str, str]) -> None:
    lines = [
        "# Get this from @BotFather on Telegram",
        f"TELEGRAM_BOT_TOKEN={values.get('TELEGRAM_BOT_TOKEN', '')}",
        "",
        "# Your Telegram chat ID - where notifications get sent.",
        f"TELEGRAM_CHAT_ID={values.get('TELEGRAM_CHAT_ID', '')}",
        "",
        "# Only notify me when the top prize is at least this much.",
        f"MIN_PAYOUT={values.get('MIN_PAYOUT', '3000000')}",
        "",
        "# Remembers the last draw you were told about, so cron can run",
        "# repeatedly across the evening without repeating itself.",
        f"STATE_FILE={values.get('STATE_FILE', 'last_draw.txt')}",
    ]
    ENV_PATH.write_text("\n".join(lines) + "\n")
    ENV_PATH.chmod(0o600)  # it holds your bot token


def resolve_chat_id(token: str) -> str | None:
    """Find your chat ID from a message you've sent the bot."""
    print("\nOpen your bot in Telegram and send it any message (e.g. 'hi').")
    ask("Press Enter once you've sent it")

    try:
        response = httpx.get(
            f"https://api.telegram.org/bot{token}/getUpdates", timeout=30.0
        )
        payload = response.json()
    except Exception as exc:
        print(f"  Couldn't reach Telegram: {exc}")
        return None

    if not payload.get("ok"):
        print(f"  Telegram said: {payload.get('description', payload)}")
        return None

    for update in reversed(payload.get("result", [])):
        message = update.get("message") or update.get("channel_post") or {}
        chat = message.get("chat") or {}
        if chat.get("id"):
            name = chat.get("first_name") or chat.get("title") or chat.get("username")
            print(f"  Found chat: {name} ({chat['id']})")
            return str(chat["id"])

    print("  No messages found. Make sure you sent one, then try again.")
    return None


def _run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run with a timeout, so a stuck tool can't wedge setup."""
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=30, **kwargs)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 1, "", "timed out")


def remove_legacy_cron() -> bool:
    """Drop the old cron entries, if an earlier setup left any behind."""
    existing = _run(["crontab", "-l"]).stdout
    if CRON_MARKER not in existing:
        return False

    kept = [ln for ln in existing.splitlines()
            if CRON_MARKER not in ln and ln.strip()]
    if kept:
        _run(["crontab", "-"], input="\n".join(kept) + "\n")
    else:
        # `crontab -` hangs on macOS when handed empty input, so when nothing
        # is left, remove the crontab outright instead.
        _run(["crontab", "-r"])
    return True


def install_launchd() -> bool:
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(PLIST_TEMPLATE.format(
        label=LAUNCHD_LABEL,
        python=PYTHON if PYTHON.exists() else sys.executable,
        script=HERE / "notify.py",
        workdir=HERE,
        interval=INTERVAL_SECONDS,
        log=LOG_PATH,
    ))

    target = f"gui/{os.getuid()}"
    # Tear down any previous copy first; ignore failures (it may not be loaded).
    _run(["launchctl", "bootout", f"{target}/{LAUNCHD_LABEL}"])
    result = _run(["launchctl", "bootstrap", target, str(PLIST_PATH)])
    if result.returncode != 0:
        # Older macOS releases only understand load/unload.
        result = _run(["launchctl", "load", "-w", str(PLIST_PATH)])
    if result.returncode != 0:
        print(f"  Couldn't load the agent: {result.stderr.strip()}")
        print(f"  Load it yourself with:\n    launchctl bootstrap {target} "
              f"{PLIST_PATH}")
        return False
    return True


def install_cron() -> bool:
    """Linux fallback: every 30 minutes, plus a catch-up run at boot."""
    runner = f"cd {HERE} && {PYTHON} notify.py --quiet >> {LOG_PATH} 2>&1"
    entries = [
        f"*/30 * * * * {runner} {CRON_MARKER}",
        f"@reboot {runner} {CRON_MARKER}",
    ]
    existing = _run(["crontab", "-l"]).stdout
    kept = [ln for ln in existing.splitlines() if CRON_MARKER not in ln]
    updated = "\n".join([ln for ln in kept if ln.strip()] + entries) + "\n"
    result = _run(["crontab", "-"], input=updated)
    if result.returncode != 0:
        print(f"  Couldn't install the cron jobs: {result.stderr.strip()}")
        for entry in entries:
            print(f"    {entry}")
        return False
    return True


def install_schedule() -> bool:
    if sys.platform == "darwin":
        return install_launchd()
    return install_cron()


def main() -> int:
    print("TOTO Notifier setup\n" + "=" * 19)
    load_dotenv(ENV_PATH)
    values = read_env()

    # 1. Token
    token = values.get("TELEGRAM_BOT_TOKEN", "")
    if token:
        print(f"\nUsing the bot token already in .env (...{token[-6:]}).")
    else:
        token = ask("\nBot token from @BotFather")
        if not token:
            print("A token is required. Get one from @BotFather, then re-run.")
            return 1
    values["TELEGRAM_BOT_TOKEN"] = token

    try:
        me = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=20.0).json()
        if me.get("ok"):
            print(f"  Connected to @{me['result']['username']}")
        else:
            print(f"  Telegram rejected that token: {me.get('description')}")
            return 1
    except Exception as exc:
        print(f"  Couldn't verify the token: {exc}")
        return 1

    # 2. Minimum payout - the first thing setup asks about.
    print("\nWhat's the minimum prize you want to be notified about?")
    print("Accepts 3000000, $3,000,000, 3m or 500k.")
    current = values.get("MIN_PAYOUT", "3000000")
    while True:
        raw = ask("Minimum payout", current)
        amount = fmt.parse_amount(raw)
        if amount is not None:
            break
        print("  I couldn't read that as an amount - try 3m or 3000000.")
    values["MIN_PAYOUT"] = str(int(amount))
    print(f"  You'll only hear about draws paying {fmt.fmt_money(amount)} or more.")

    # 3. Chat ID
    chat_id = values.get("TELEGRAM_CHAT_ID", "")
    if chat_id:
        print(f"\nUsing the chat ID already in .env ({chat_id}).")
        if ask("Look it up again? (y/N)", "n").lower().startswith("y"):
            chat_id = resolve_chat_id(token) or chat_id
    else:
        chat_id = resolve_chat_id(token) or ""
        if not chat_id:
            chat_id = ask("Enter your chat ID manually")
    if not chat_id:
        print("A chat ID is required. Re-run once you've messaged the bot.")
        return 1
    values["TELEGRAM_CHAT_ID"] = chat_id

    write_env(values)
    print(f"\nSaved to {ENV_PATH}")

    # 4. Send a test message so you know it works end to end.
    if ask("Send a test message now? (Y/n)", "y").lower().startswith("y"):
        try:
            response = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": (
                        "TOTO Notifier is set up.\n\n"
                        f"You'll get a message on draw nights when the top prize "
                        f"is <b>{fmt.fmt_money(amount)}</b> or more."
                    ),
                    "parse_mode": "HTML",
                },
                timeout=30.0,
            ).json()
            print("  Test message sent." if response.get("ok")
                  else f"  Telegram said: {response.get('description')}")
        except Exception as exc:
            print(f"  Couldn't send: {exc}")

    # 5. Don't fire off a notification for a draw that's already public.
    #    Pass the freshly chosen values explicitly: this process loaded .env
    #    before writing it, so its own environment still holds the old (often
    #    empty) values, and a child would inherit those over the new file.
    child_env = {
        **os.environ,
        "TELEGRAM_BOT_TOKEN": token,
        "TELEGRAM_CHAT_ID": chat_id,
        "MIN_PAYOUT": values["MIN_PAYOUT"],
    }
    init = _run(
        [str(PYTHON) if PYTHON.exists() else sys.executable,
         str(HERE / "notify.py"), "--init", "--quiet"],
        cwd=HERE, env=child_env,
    )
    if init.returncode != 0:
        print(f"\n  Warning: couldn't record the current draw "
              f"({(init.stderr or init.stdout).strip()})")
        print("  Run `.venv/bin/python notify.py --init` before the next draw.")

    # 6. Cron
    every = INTERVAL_SECONDS // 60
    print(f"\nSchedule: every {every} minutes, plus a catch-up run whenever "
          "the machine")
    print("wakes or logs in - so a laptop that was shut still alerts you as")
    print("soon as it's back, provided the draw hasn't closed yet.")
    if ask("Install the scheduler now? (Y/n)", "y").lower().startswith("y"):
        if remove_legacy_cron():
            print("  Removed the previous cron entries.")
        if install_schedule():
            if sys.platform == "darwin":
                print(f"  Installed: {PLIST_PATH}")
                print(f"  Check it with:  launchctl list | grep {LAUNCHD_LABEL}")
                print(f"  Remove it with: launchctl bootout gui/{os.getuid()}/"
                      f"{LAUNCHD_LABEL} && rm {PLIST_PATH}")
            else:
                print("  Installed. Check it with `crontab -l`.")

    print("\nDone. Test it any time with:  .venv/bin/python notify.py --force")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
