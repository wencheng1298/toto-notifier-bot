"""User-facing text: parsing amounts they type, and building bot messages."""

from __future__ import annotations

import html
import re

from scraper import DrawResult, NextDraw

_SUFFIXES = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
_AMOUNT_RE = re.compile(r"^\$?\s*([\d,]*\.?\d+)\s*([kmb])?$", re.IGNORECASE)


def parse_amount(text: str) -> float | None:
    """Accept '1000000', '$1,000,000', '1m', '1.5M', '500k'.

    Returns None if it isn't a usable amount.
    """
    cleaned = (text or "").strip().replace(" ", "")
    match = _AMOUNT_RE.match(cleaned)
    if not match:
        return None
    number, suffix = match.groups()
    try:
        value = float(number.replace(",", ""))
    except ValueError:
        return None
    if suffix:
        value *= _SUFFIXES[suffix.lower()]
    return value if value >= 0 else None


def fmt_money(value: float | None) -> str:
    """1242725.0 -> '$1,242,725'. Keeps cents only when there are any."""
    if value is None:
        return "—"
    if abs(value - round(value)) < 0.005:
        return f"${round(value):,}"
    return f"${value:,.2f}"


def _e(text: str) -> str:
    return html.escape(str(text), quote=False)


def format_result(result: DrawResult, *, header: str | None = None) -> str:
    """The full result message, in Telegram HTML."""
    numbers = "  ".join(f"<b>{n}</b>" for n in result.winning_numbers)
    lines = [
        header or "🎰 <b>TOTO results are out</b>",
        "",
        f"<b>{_e(result.date_text)}</b> · Draw No. {result.number}",
        "",
        f"Winning numbers:  {numbers}",
    ]
    if result.additional_number is not None:
        lines.append(f"Additional number:  <b>{result.additional_number}</b>")

    if result.jackpot is not None:
        lines += ["", f"💰 Group 1 prize: <b>{_e(fmt_money(result.jackpot))}</b>"]

    if result.groups:
        lines += ["", "<b>Prize breakdown</b>", "<pre>"]
        lines.append(f"{'Group':<8}{'Share':>13}{'Winners':>10}")
        for group in result.groups:
            name = group.name.replace("Group ", "G")
            winners = f"{group.winners:,}" if group.winners else "—"
            lines.append(f"{name:<8}{group.share_text:>13}{winners:>10}")
        lines.append("</pre>")

    lines += ["", f'<a href="{result.url}">View on Singapore Pools</a>']
    return "\n".join(lines)


def format_next_draw(next_draw: NextDraw) -> str:
    lines = ["🗓 <b>Next TOTO draw</b>", ""]
    lines.append(f"When: <b>{_e(next_draw.date_text or 'to be announced')}</b>")
    if next_draw.jackpot_text:
        lines.append(f"Estimated jackpot: <b>{_e(next_draw.jackpot_text)}</b>")
    return "\n".join(lines)


def format_upcoming_alert(next_draw: NextDraw, *, draw_day: bool = False) -> str:
    """Heads-up that the *next* draw is worth a ticket."""
    when = _e(next_draw.date_text or "the next draw")
    amount = _e(next_draw.jackpot_text or fmt_money(next_draw.jackpot))

    lines = [
        "⏰ <b>Draw is tonight</b>" if draw_day
        else "🎰 <b>Big TOTO jackpot coming up</b>",
        "",
        f"Estimated jackpot: <b>{amount}</b>",
        f"Draw: <b>{when}</b>",
    ]
    if draw_day:
        lines += ["", "Entries close shortly before 6.30pm."]
    lines += [
        "",
        '<a href="https://www.singaporepools.com.sg/en/product/pages/toto_results.aspx">Singapore Pools</a>',
    ]
    return "\n".join(lines)
