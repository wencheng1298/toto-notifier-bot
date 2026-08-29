#!/usr/bin/env python3
"""TOTO alerts: a heads-up before the draw, and the result after it.

Run from cron; each invocation does one pass and exits. No long-running
process, no database.

Two independent checks:

  --upcoming   Is the NEXT draw's estimated jackpot at or above my limit?
               This is the one that's actually actionable - it fires days
               ahead, while you can still buy a ticket.

  --results    Has a draw been published, and did it pay at or above my
               limit? This is the after-the-fact one.

With neither flag, both run.

    python notify.py                  # both checks, as cron invokes it
    python notify.py --upcoming       # only the pre-draw heads-up
    python notify.py --dry-run        # print what would be sent
    python notify.py --force          # ignore thresholds and dedup
    python notify.py --init           # mark everything current as seen
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

import formatting as fmt
import scraper

HERE = Path(__file__).resolve().parent
SGT = ZoneInfo("Asia/Singapore")
log = logging.getLogger("toto")

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"


class ConfigError(RuntimeError):
    pass


def now_sgt() -> datetime:
    """Current Singapore time. A function so tests can pin it."""
    return datetime.now(SGT)


# --------------------------------------------------------------------- config


class Config:
    def __init__(self) -> None:
        load_dotenv(HERE / ".env")
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.min_payout = fmt.parse_amount(os.getenv("MIN_PAYOUT", "3000000")) or 0.0
        self.remind_on_draw_day = (
            os.getenv("REMIND_ON_DRAW_DAY", "true").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        self.state_file = Path(
            os.getenv("STATE_FILE", HERE / "state.txt")
        ).expanduser()

        if not self.token:
            raise ConfigError(
                "TELEGRAM_BOT_TOKEN is not set. Run `python setup.py` first."
            )
        if not self.chat_id:
            raise ConfigError(
                "TELEGRAM_CHAT_ID is not set. Run `python setup.py` to find it."
            )


# ---------------------------------------------------------------------- state


class State:
    """A handful of `key=value` lines: what we've already told you about.

    Without this, a cron schedule that runs repeatedly would repeat itself.
    Kept as plain text so you can read or reset it with an editor.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.data: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            text = self.path.read_text().strip()
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning("couldn't read %s (%s) - starting fresh", self.path, exc)
            return

        if text.isdigit():
            # Older versions stored just the draw number.
            self.data["last_draw"] = text
            return
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if key.strip():
                self.data[key.strip()] = value.strip()

    def get(self, key: str, default: str | None = None) -> str | None:
        return self.data.get(key, default)

    def get_int(self, key: str) -> int | None:
        try:
            return int(self.data[key])
        except (KeyError, ValueError):
            return None

    def set(self, key: str, value) -> None:
        self.data[key] = str(value)
        self._flush()

    def _flush(self) -> None:
        body = "".join(f"{k}={v}\n" for k, v in sorted(self.data.items()))
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(body)
        os.replace(tmp, self.path)  # atomic: no half-written state


# ------------------------------------------------------------------- telegram


async def send_telegram(client: httpx.AsyncClient, config: Config, text: str) -> None:
    response = await client.post(
        TELEGRAM_API.format(token=config.token),
        json={
            "chat_id": config.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=30.0,
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Telegram rejected the message ({response.status_code}): {response.text}"
        )


async def deliver(config: Config, args, message: str) -> None:
    if args.dry_run:
        print("--- would send ---")
        print(message)
        return
    async with httpx.AsyncClient() as telegram:
        await send_telegram(telegram, config, message)


# ------------------------------------------------------------ upcoming check


async def check_upcoming(client, config: Config, state: State, args) -> None:
    """Alert if the NEXT draw's estimated jackpot clears the limit."""
    upcoming = await scraper.fetch_next_draw(client)
    if upcoming.jackpot is None or upcoming.draw_date is None:
        log.info("no usable next-draw estimate yet")
        return

    stamp = upcoming.draw_date.isoformat()
    log.info(
        "next draw %s is estimated at %s",
        stamp, fmt.fmt_money(upcoming.jackpot),
    )

    now = now_sgt()
    closes = upcoming.draw_datetime.replace(tzinfo=SGT)

    # The whole value of this alert is that you can still buy a ticket. If the
    # draw has already closed, stay quiet and let the results check handle it.
    # This matters on catch-up runs: the machine may have been off all day and
    # only come back after 6.30pm.
    if now >= closes and not args.force:
        log.info(
            "the %s draw closed at %s - too late for a heads-up, "
            "the result check will cover it",
            stamp, closes.strftime("%-I.%M%p").lower(),
        )
        return

    if upcoming.jackpot < config.min_payout and not args.force:
        log.info(
            "under the %s limit - no heads-up needed",
            fmt.fmt_money(config.min_payout),
        )
        return

    if args.init:
        state.set("alerted_for", stamp)
        state.set("reminded_for", stamp)
        return

    is_draw_day = upcoming.draw_date == now.date()

    # First time we've seen this draw above the limit: tell them now, while
    # there's still time to buy a ticket.
    if state.get("alerted_for") != stamp or args.force:
        await deliver(config, args,
                      fmt.format_upcoming_alert(upcoming))
        if not args.dry_run:
            state.set("alerted_for", stamp)
            if is_draw_day:
                # Already draw day - don't also send a reminder hours later.
                state.set("reminded_for", stamp)
        log.info("heads-up sent for the %s draw (%s)",
                 stamp, fmt.fmt_money(upcoming.jackpot))
        return

    # Already flagged days ago - nudge once more on the day itself.
    if (config.remind_on_draw_day and is_draw_day
            and state.get("reminded_for") != stamp):
        await deliver(config, args,
                      fmt.format_upcoming_alert(upcoming, draw_day=True))
        if not args.dry_run:
            state.set("reminded_for", stamp)
        log.info("draw-day reminder sent for %s", stamp)
        return

    log.info("already flagged the %s draw - nothing to do", stamp)


# ------------------------------------------------------------- results check


async def check_results(client, config: Config, state: State, args) -> None:
    """Notify about a published result that paid at or above the limit."""
    draw = await scraper.fetch_latest_final_draw(client)
    if draw is None:
        log.info("no draw with a published prize breakdown yet")
        return

    last_seen = state.get_int("last_draw")
    log.info(
        "latest published draw is %s (%s); last notified: %s",
        draw.number, draw.date_text, last_seen if last_seen else "never",
    )

    if args.init:
        state.set("last_draw", draw.number)
        log.info("recorded draw %s as seen", draw.number)
        return

    if last_seen is None and not args.force:
        # First run: don't ambush you with a result that's already days old.
        state.set("last_draw", draw.number)
        log.info("first run - recorded draw %s; alerts start from the next one",
                 draw.number)
        return

    if last_seen is not None and draw.number <= last_seen and not args.force:
        log.info("draw %s already handled", draw.number)
        return

    result = await scraper.fetch_result(client, draw)
    payout = result.top_payout
    log.info("draw %s paid %s", result.number, fmt.fmt_money(payout))

    if payout < config.min_payout and not args.force:
        log.info("below the %s limit - staying quiet",
                 fmt.fmt_money(config.min_payout))
        if not args.dry_run:
            # Handled, not pending. Store draw.number - the same value the
            # check above compares against - so the two can't drift apart.
            state.set("last_draw", draw.number)
        return

    await deliver(config, args, fmt.format_result(result))
    if not args.dry_run:
        state.set("last_draw", draw.number)
    log.info("result sent: draw %s, %s", result.number, fmt.fmt_money(payout))


# ----------------------------------------------------------------------- main


async def run(args: argparse.Namespace) -> int:
    config = Config()
    state = State(config.state_file)
    log.info("limit is %s", fmt.fmt_money(config.min_payout))

    # Neither flag given means "do both".
    do_upcoming = args.upcoming or not args.results
    do_results = args.results or not args.upcoming

    async with scraper.new_client() as client:
        if do_upcoming:
            await check_upcoming(client, config, state, args)
        if do_results:
            await check_results(client, config, state, args)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="TOTO alerts before and after the draw.",
    )
    parser.add_argument("--upcoming", action="store_true",
                        help="only check the next draw's estimated jackpot")
    parser.add_argument("--results", action="store_true",
                        help="only check for a published result")
    parser.add_argument("--dry-run", action="store_true",
                        help="print messages instead of sending them")
    parser.add_argument("--force", action="store_true",
                        help="ignore the limit and what's already been sent")
    parser.add_argument("--init", action="store_true",
                        help="mark everything current as seen, send nothing")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="only log warnings and errors")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
    )

    try:
        return asyncio.run(run(args))
    except ConfigError as exc:
        print(f"Configuration problem: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        log.error("run failed: %s", exc, exc_info=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
