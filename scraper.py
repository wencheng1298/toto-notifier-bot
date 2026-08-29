"""Fetch and parse TOTO results from Singapore Pools.

The public results page is server-rendered, so three plain GETs cover everything:

  * the draw list      -> which draws exist, and whether prizes are final
  * a single draw page -> winning numbers + prize breakdown
  * the next-draw file  -> upcoming draw date + estimated jackpot
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.singaporepools.com.sg"
DRAW_LIST_URL = f"{BASE}/DataFileArchive/Lottery/Output/toto_result_draw_list_en.html"
NEXT_DRAW_URL = f"{BASE}/DataFileArchive/Lottery/Output/toto_next_draw_estimate_en.html"
RESULT_URL = f"{BASE}/en/product/pages/toto_results.aspx"

# Singapore Pools serves a different (JS-only) page to clients it doesn't recognise.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-SG,en;q=0.9",
}
TIMEOUT = httpx.Timeout(20.0)


class ScrapeError(RuntimeError):
    """Raised when the page loads but doesn't look like we expect."""


# --------------------------------------------------------------------------- models


@dataclass(frozen=True)
class DrawRef:
    """One entry in the draw dropdown."""

    number: int
    date_text: str          # "Thu, 27 Aug 2026"
    query_string: str       # "sppl=RHJhd051bWJlcj00MjEy"
    shares_uploaded: bool   # prize breakdown is final
    cancelled: bool

    @property
    def draw_date(self) -> date | None:
        return _parse_draw_date(self.date_text)


@dataclass(frozen=True)
class PrizeGroup:
    name: str          # "Group 1"
    share_amount: float
    share_text: str    # "$1,242,725"
    winners: int


@dataclass(frozen=True)
class DrawResult:
    number: int
    date_text: str
    winning_numbers: list[int]
    additional_number: int | None
    jackpot: float | None            # Group 1 prize
    jackpot_text: str | None
    groups: list[PrizeGroup] = field(default_factory=list)

    @property
    def draw_date(self) -> date | None:
        return _parse_draw_date(self.date_text)

    @property
    def url(self) -> str:
        return f"{RESULT_URL}?{encode_draw_query(self.number)}"

    @property
    def top_payout(self) -> float:
        """The amount a single winning share is worth at the top prize group.

        Falls back to the best group actually won when Group 1 rolls over.
        """
        if self.jackpot:
            return self.jackpot
        won = [g.share_amount for g in self.groups if g.winners > 0]
        return max(won) if won else 0.0


@dataclass(frozen=True)
class NextDraw:
    date_text: str | None     # "Mon, 31 Aug 2026 , 6.30pm"
    jackpot: float | None
    jackpot_text: str | None

    @property
    def draw_date(self) -> date | None:
        return _parse_draw_date(self.date_text or "")

    @property
    def draw_time(self) -> time:
        """Time of day the draw closes. Regular draws are 6.30pm."""
        return _parse_draw_time(self.date_text or "") or DEFAULT_DRAW_TIME

    @property
    def draw_datetime(self) -> datetime | None:
        """Naive local (SGT) datetime of the draw, for 'has it happened yet'."""
        day = self.draw_date
        return datetime.combine(day, self.draw_time) if day else None


# --------------------------------------------------------------------------- helpers


def encode_draw_query(draw_number: int) -> str:
    """Build the obfuscated query string the results page expects."""
    token = base64.b64encode(f"DrawNumber={draw_number}".encode()).decode()
    return f"sppl={token}"


_MONEY_RE = re.compile(r"-?[\d,]+(?:\.\d+)?")


def parse_money(text: str | None) -> float | None:
    """'$1,242,725' -> 1242725.0. Returns None if there's no number in there."""
    if not text:
        return None
    match = _MONEY_RE.search(text.replace("\xa0", " "))
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def parse_int(text: str | None) -> int | None:
    value = parse_money(text)
    return int(value) if value is not None else None


_DATE_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3,})\s+(\d{4})")

# "6.30pm", "6:30 pm", "9pm" - Singapore Pools writes it with a dot.
_TIME_RE = re.compile(r"(\d{1,2})(?:[.:](\d{2}))?\s*([ap])\.?m\.?", re.IGNORECASE)

DEFAULT_DRAW_TIME = time(18, 30)


def _parse_draw_date(text: str) -> date | None:
    """Pull a date out of 'Thu, 27 Aug 2026' / 'Mon, 31 Aug 2026 , 6.30pm'."""
    match = _DATE_RE.search(text or "")
    if not match:
        return None
    day, month, year = match.groups()
    for fmt in ("%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(f"{day} {month[:9]} {year}", fmt).date()
        except ValueError:
            continue
    return None


def _parse_draw_time(text: str) -> time | None:
    """Pull '6.30pm' out of 'Mon, 31 Aug 2026 , 6.30pm'."""
    match = _TIME_RE.search(text or "")
    if not match:
        return None
    hour, minute, meridiem = match.groups()
    hour = int(hour) % 12
    if meridiem.lower() == "p":
        hour += 12
    try:
        return time(hour, int(minute or 0))
    except ValueError:
        return None


def _clean(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _attr(node, name: str) -> str:
    """Read an attribute case-insensitively.

    The markup uses camelCase (``winningSharesUploaded``) but html.parser
    lowercases attribute names, so look both up.
    """
    value = node.get(name)
    if value is None:
        value = node.get(name.lower())
    if isinstance(value, list):  # bs4 splits some attrs into lists
        value = " ".join(value)
    return (value or "").strip()


async def _get(client: httpx.AsyncClient, url: str, **kwargs) -> str:
    response = await client.get(url, headers=HEADERS, timeout=TIMEOUT,
                                follow_redirects=True, **kwargs)
    response.raise_for_status()
    return response.text


# --------------------------------------------------------------------------- fetchers


async def fetch_draw_list(client: httpx.AsyncClient) -> list[DrawRef]:
    """All available draws, newest first."""
    soup = BeautifulSoup(await _get(client, DRAW_LIST_URL), "html.parser")
    draws: list[DrawRef] = []
    for option in soup.select("option"):
        number = parse_int(_attr(option, "value"))
        if number is None:
            continue
        draws.append(
            DrawRef(
                number=number,
                date_text=_clean(option),
                query_string=_attr(option, "queryString") or encode_draw_query(number),
                shares_uploaded=_attr(option, "winningSharesUploaded").lower() == "true",
                cancelled=bool(_attr(option, "isCancelled")),
            )
        )
    if not draws:
        raise ScrapeError("draw list contained no draws")
    draws.sort(key=lambda d: d.number, reverse=True)
    return draws


async def fetch_latest_final_draw(client: httpx.AsyncClient) -> DrawRef | None:
    """Newest draw whose prize breakdown has been published."""
    for draw in await fetch_draw_list(client):
        if draw.shares_uploaded and not draw.cancelled:
            return draw
    return None


async def fetch_result(client: httpx.AsyncClient, draw: DrawRef | int) -> DrawResult:
    """Winning numbers and prize table for one draw."""
    query = draw.query_string if isinstance(draw, DrawRef) else encode_draw_query(draw)
    html = await _get(client, f"{RESULT_URL}?{query}")
    soup = BeautifulSoup(html, "html.parser")

    wrap = soup.select_one(".tables-wrap") or soup
    number = parse_int(_clean(wrap.select_one(".drawNumber")))
    if number is None:
        number = draw.number if isinstance(draw, DrawRef) else int(draw)

    numbers = [
        n for n in (parse_int(_clean(wrap.select_one(f".win{i}"))) for i in range(1, 7))
        if n is not None
    ]
    if not numbers:
        raise ScrapeError(f"no winning numbers found for draw {number}")

    jackpot_text = _clean(wrap.select_one(".jackpotPrize")) or None

    groups: list[PrizeGroup] = []
    for row in wrap.select(".tableWinningShares tbody tr"):
        cells = row.find_all("td")
        if len(cells) < 3:
            continue  # header row
        name = _clean(cells[0])
        amount = parse_money(_clean(cells[1]))
        winners = parse_int(_clean(cells[2]))
        if not name:
            continue
        groups.append(
            PrizeGroup(
                name=name,
                share_amount=amount or 0.0,
                share_text=_clean(cells[1]),
                winners=winners or 0,
            )
        )

    return DrawResult(
        number=number,
        date_text=_clean(wrap.select_one(".drawDate")),
        winning_numbers=numbers,
        additional_number=parse_int(_clean(wrap.select_one(".additional"))),
        jackpot=parse_money(jackpot_text),
        jackpot_text=jackpot_text,
        groups=groups,
    )


async def fetch_next_draw(client: httpx.AsyncClient) -> NextDraw:
    """Upcoming draw date and its estimated jackpot."""
    soup = BeautifulSoup(await _get(client, NEXT_DRAW_URL), "html.parser")
    date_text = _clean(soup.select_one(".toto-draw-date")) or None

    jackpot_text = None
    for span in soup.select("span"):
        text = _clean(span)
        if "$" in text:
            jackpot_text = text
            break

    return NextDraw(
        date_text=date_text,
        jackpot=parse_money(jackpot_text),
        jackpot_text=jackpot_text,
    )


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(headers=HEADERS, timeout=TIMEOUT, follow_redirects=True)
