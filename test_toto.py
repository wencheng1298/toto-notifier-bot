"""Tests for the parsing and notification logic, plus a live smoke test.

    pytest                    # everything
    pytest -m "not live"      # offline only
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

import pytest

import formatting as fmt
import notify
import scraper
from scraper import DrawRef, DrawResult, NextDraw, PrizeGroup


# ------------------------------------------------------------------- amounts


@pytest.mark.parametrize(
    "text,expected",
    [
        ("3000000", 3_000_000),
        ("$3,000,000", 3_000_000),
        ("3m", 3_000_000),
        ("1.5M", 1_500_000),
        ("500k", 500_000),
        ("  $2.25m ", 2_250_000),
        ("0", 0),
    ],
)
def test_parse_amount(text, expected):
    assert fmt.parse_amount(text) == expected


@pytest.mark.parametrize("text", ["", "abc", "lots", "$", "-5", "1m2"])
def test_parse_amount_rejects_junk(text):
    assert fmt.parse_amount(text) is None


def test_fmt_money():
    assert fmt.fmt_money(3_000_000.0) == "$3,000,000"
    assert fmt.fmt_money(10.5) == "$10.50"
    assert fmt.fmt_money(None) == "—"


# -------------------------------------------------------------------- parsing


def test_parse_money_and_date():
    assert scraper.parse_money("$1,242,725") == 1_242_725
    assert scraper.parse_money("no digits here") is None
    assert scraper._parse_draw_date("Thu, 27 Aug 2026").isoformat() == "2026-08-27"
    assert scraper._parse_draw_date("Mon, 31 Aug 2026 , 6.30pm").isoformat() == "2026-08-31"
    assert scraper._parse_draw_date("nonsense") is None


def test_encode_draw_query():
    # Exactly what the site's own dropdown emits for draw 4212.
    assert scraper.encode_draw_query(4212) == "sppl=RHJhd051bWJlcj00MjEy"


def test_top_payout_falls_back_when_jackpot_missing():
    rolled = DrawResult(
        1, "d", [1, 2, 3, 4, 5, 6], 7, None, None,
        [PrizeGroup("Group 1", 5_000_000, "$5,000,000", 0),   # nobody won it
         PrizeGroup("Group 2", 120_000, "$120,000", 3)],
    )
    assert rolled.top_payout == 120_000


# ---------------------------------------------------------------- state file


def test_state_roundtrip(tmp_path):
    path = tmp_path / "state.txt"
    state = notify.State(path)
    assert state.get_int("last_draw") is None          # never run
    state.set("last_draw", 4212)
    state.set("alerted_for", "2026-08-31")
    assert notify.State(path).get_int("last_draw") == 4212
    assert notify.State(path).get("alerted_for") == "2026-08-31"
    assert "last_draw=4212" in path.read_text()


def test_state_migrates_from_bare_number(tmp_path):
    """Older versions wrote just the draw number - don't lose it."""
    path = tmp_path / "state.txt"
    path.write_text("4212\n")
    assert notify.State(path).get_int("last_draw") == 4212


def test_state_survives_garbage(tmp_path):
    path = tmp_path / "state.txt"
    path.write_text("last_draw=not-a-number\n")
    assert notify.State(path).get_int("last_draw") is None


# ---------------------------------------------------- notification decisions


DRAW = DrawRef(4212, "Thu, 27 Aug 2026", "sppl=x", True, False)


def _result(payout: float, number: int = 4212) -> DrawResult:
    return DrawResult(
        number, "Thu, 27 Aug 2026", [8, 9, 14, 17, 35, 40], 18, payout,
        fmt.fmt_money(payout), [PrizeGroup("Group 1", payout, fmt.fmt_money(payout), 1)],
    )


def _last_draw(path):
    """Read the recorded draw number back off disk."""
    return notify.State(path).get_int("last_draw")


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """Run notify.run() with the network stubbed out."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setenv("MIN_PAYOUT", "3000000")
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.txt"))

    sent: list[str] = []

    class Ctx:
        state = tmp_path / "state.txt"
        messages = sent

        def go(self, payout=5_000_000.0, draw=DRAW, **flags):
            async def fake_latest(client):
                return draw

            async def fake_result(client, d):
                return _result(payout, d.number)

            async def fake_send(client, config, text):
                sent.append(text)

            monkeypatch.setattr(scraper, "fetch_latest_final_draw", fake_latest)
            monkeypatch.setattr(scraper, "fetch_result", fake_result)
            monkeypatch.setattr(notify, "send_telegram", fake_send)

            args = argparse.Namespace(
                upcoming=False, results=True,
                dry_run=flags.get("dry_run", False),
                force=flags.get("force", False),
                init=flags.get("init", False),
            )
            return asyncio.run(notify.run(args))

    return Ctx()


def test_first_run_records_without_notifying(harness):
    """A result that was already public shouldn't ambush you on install."""
    assert harness.go(payout=9_000_000) == 0
    assert harness.messages == []
    assert _last_draw(harness.state) == 4212


def test_notifies_above_threshold(harness):
    harness.go(init=True)                       # pretend we've seen draw 4212
    newer = DrawRef(4213, "Mon, 31 Aug 2026", "sppl=y", True, False)
    assert harness.go(payout=5_000_000, draw=newer) == 0
    assert len(harness.messages) == 1
    assert "$5,000,000" in harness.messages[0]


def test_stays_quiet_below_threshold(harness):
    harness.go(init=True)
    newer = DrawRef(4213, "Mon, 31 Aug 2026", "sppl=y", True, False)
    assert harness.go(payout=1_200_000, draw=newer) == 0
    assert harness.messages == []
    # Still recorded, so the next cron run doesn't re-check the same draw.
    assert _last_draw(harness.state) == 4213


def test_exactly_at_threshold_notifies(harness):
    harness.go(init=True)
    newer = DrawRef(4213, "Mon, 31 Aug 2026", "sppl=y", True, False)
    harness.go(payout=3_000_000, draw=newer)
    assert len(harness.messages) == 1


def test_repeated_cron_runs_send_once(harness):
    """The whole point of the state file: 10 runs an evening, 1 message."""
    harness.go(init=True)
    newer = DrawRef(4213, "Mon, 31 Aug 2026", "sppl=y", True, False)
    for _ in range(10):
        harness.go(payout=5_000_000, draw=newer)
    assert len(harness.messages) == 1


def test_low_draw_then_high_draw_still_notifies(harness):
    """The sequence that matters: a draw under the threshold must not block
    the next one over it.

    Thu pays $1M (silent, but recorded), Mon pays $4M (must notify).
    If the skipped draw failed to advance the state, or advanced it too far,
    Monday would be wrong.
    """
    harness.go(init=True)                                    # seen up to 4212

    thu = DrawRef(4213, "Thu, 27 Aug 2026", "sppl=b", True, False)
    harness.go(payout=1_000_000, draw=thu)                   # below $3M
    assert harness.messages == []
    assert _last_draw(harness.state) == 4213      # recorded anyway

    mon = DrawRef(4214, "Mon, 31 Aug 2026", "sppl=c", True, False)
    harness.go(payout=4_000_000, draw=mon)                   # above $3M
    assert len(harness.messages) == 1
    assert "$4,000,000" in harness.messages[0]

    # And the rest of Monday evening's cron runs stay quiet.
    for _ in range(5):
        harness.go(payout=4_000_000, draw=mon)
    assert len(harness.messages) == 1


def test_dry_run_sends_nothing_and_keeps_state(harness):
    harness.go(init=True)
    newer = DrawRef(4213, "Mon, 31 Aug 2026", "sppl=y", True, False)
    harness.go(payout=5_000_000, draw=newer, dry_run=True)
    assert harness.messages == []
    assert _last_draw(harness.state) == 4212   # unchanged


def test_force_ignores_threshold_and_state(harness):
    harness.go(init=True)
    harness.go(payout=100.0, force=True)      # same draw, tiny payout
    assert len(harness.messages) == 1


def test_missing_token_is_a_clear_error(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    with pytest.raises(notify.ConfigError, match="TELEGRAM_BOT_TOKEN"):
        notify.Config()


# ------------------------------------------------------- upcoming-draw alerts


def sgt(year, month, day, hour=9, minute=0):
    """An aware Singapore-time datetime, for pinning 'now' in tests."""
    return datetime(year, month, day, hour, minute, tzinfo=notify.SGT)


@pytest.fixture
def upcoming(tmp_path, monkeypatch):
    """Run the --upcoming check with the network stubbed out."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setenv("MIN_PAYOUT", "3000000")
    monkeypatch.setenv("REMIND_ON_DRAW_DAY", "true")
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.txt"))

    sent: list[str] = []

    class Ctx:
        messages = sent
        state = tmp_path / "state.txt"

        def go(self, jackpot, when="Mon, 31 Aug 2026 , 6.30pm", now=None, **flags):
            if now is not None:
                monkeypatch.setattr(notify, "now_sgt", lambda: now)

            async def fake_next(client):
                return NextDraw(when, jackpot, fmt.fmt_money(jackpot) + " est")

            async def fake_send(client, config, text):
                sent.append(text)

            monkeypatch.setattr(scraper, "fetch_next_draw", fake_next)
            monkeypatch.setattr(notify, "send_telegram", fake_send)
            args = argparse.Namespace(
                upcoming=True, results=False,
                dry_run=flags.get("dry_run", False),
                force=flags.get("force", False),
                init=flags.get("init", False),
            )
            return asyncio.run(notify.run(args))

    return Ctx()


def test_upcoming_below_limit_is_silent(upcoming):
    upcoming.go(1_000_000)
    assert upcoming.messages == []


def test_upcoming_above_limit_alerts(upcoming):
    """The point of the whole feature: warn me BEFORE the draw."""
    upcoming.go(8_000_000)
    assert len(upcoming.messages) == 1
    assert "coming up" in upcoming.messages[0]
    assert "$8,000,000" in upcoming.messages[0]


def test_upcoming_alerts_only_once(upcoming):
    for _ in range(7):                       # a week of daily cron runs
        upcoming.go(8_000_000)
    assert len(upcoming.messages) == 1


def test_upcoming_alerts_again_for_the_next_draw(upcoming):
    upcoming.go(8_000_000, when="Mon, 31 Aug 2026 , 6.30pm")
    upcoming.go(9_000_000, when="Thu, 03 Sep 2026 , 6.30pm")
    assert len(upcoming.messages) == 2


def test_upcoming_crossing_the_limit_later_still_alerts(upcoming):
    """Jackpots roll over and grow - a draw that starts small can qualify."""
    upcoming.go(1_000_000)                   # under, silent
    upcoming.go(2_000_000)                   # still under
    assert upcoming.messages == []
    upcoming.go(4_000_000)                   # rolled over the limit
    assert len(upcoming.messages) == 1


def test_draw_day_reminder(upcoming):
    """Flagged days ahead, then nudged again on the morning of the draw."""
    draw = "Mon, 31 Aug 2026 , 6.30pm"

    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 29, 9, 0))  # 2 days out
    assert len(upcoming.messages) == 1
    assert "coming up" in upcoming.messages[0]

    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 30, 9, 0))  # day before
    assert len(upcoming.messages) == 1                           # still quiet

    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 31, 9, 0))  # draw day
    assert len(upcoming.messages) == 2
    assert "tonight" in upcoming.messages[1]

    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 31, 10, 0)) # and no more
    assert len(upcoming.messages) == 2


def test_draw_day_alert_does_not_double_up(upcoming):
    """First sighting already on draw day: one message, not a heads-up
    immediately followed by a reminder."""
    draw = "Mon, 31 Aug 2026 , 6.30pm"
    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 31, 9, 0))
    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 31, 10, 0))
    assert len(upcoming.messages) == 1


def test_no_headsup_once_the_draw_has_closed(upcoming):
    """A catch-up run after 6.30pm must not tell you to buy a ticket."""
    draw = "Mon, 31 Aug 2026 , 6.30pm"
    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 31, 19, 0))
    assert upcoming.messages == []


def test_headsup_right_up_to_the_deadline(upcoming):
    """Late is still useful - until entries actually close."""
    draw = "Mon, 31 Aug 2026 , 6.30pm"
    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 31, 18, 25))
    assert len(upcoming.messages) == 1


def test_catch_up_after_a_missed_morning(upcoming):
    """The laptop was shut all morning; it wakes at 3pm on draw day."""
    draw = "Mon, 31 Aug 2026 , 6.30pm"
    upcoming.go(8_000_000, when=draw, now=sgt(2026, 8, 31, 15, 0))
    assert len(upcoming.messages) == 1
    assert "$8,000,000" in upcoming.messages[0]


def test_special_draw_time_is_respected(upcoming):
    """A 9pm special draw is still open at 7pm."""
    draw = "Fri, 04 Sep 2026 , 9pm"
    upcoming.go(8_000_000, when=draw, now=sgt(2026, 9, 4, 19, 0))
    assert len(upcoming.messages) == 1


def test_upcoming_dry_run_keeps_state(upcoming):
    upcoming.go(8_000_000, dry_run=True)
    assert upcoming.messages == []
    upcoming.go(8_000_000)                   # not recorded, so it still fires
    assert len(upcoming.messages) == 1


# ----------------------------------------------------------------------- live


@pytest.mark.live
def test_live_scrape():
    async def run():
        async with scraper.new_client() as client:
            draws = await scraper.fetch_draw_list(client)
            assert len(draws) > 10
            assert draws[0].number > draws[1].number

            latest = await scraper.fetch_latest_final_draw(client)
            assert latest is not None

            result = await scraper.fetch_result(client, latest)
            assert len(result.winning_numbers) == 6
            assert all(1 <= n <= 49 for n in result.winning_numbers)
            assert result.additional_number is not None
            assert result.groups, "expected a prize breakdown"
            assert result.top_payout > 0
            assert fmt.format_result(result)

    asyncio.run(run())
