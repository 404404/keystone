"""Natural-language temporal parser for Find Anything search queries.

Combines ``dateparser`` for arbitrary relative/absolute English date resolution with a
clean compositional interval layer for clock ranges, boundary modifiers, calendar spans,
and non-destructive compound-noun protection (so phrases like "night vision" or "evening
dress" are never mistaken for time filters).
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import dateparser
from dateparser.date import DateDataParser
from dateutil.relativedelta import relativedelta

_WORD_NUMBERS: dict[str, int] = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "couple": 2,
    "few": 3,
}

_QTY_PAT = (
    r"(?:a\s+couple(?:\s+of)?|a\s+few|half\s+an?|a\s+half|"
    + "|".join(sorted(_WORD_NUMBERS, key=len, reverse=True))
    + r"|\d{1,6})"
)

_WEEKDAYS = {name.lower(): i for i, name in enumerate(calendar.day_name)}
_WEEKDAY_ABBR = {name.lower(): i for i, name in enumerate(calendar.day_abbr)}
_ALL_WEEKDAYS = {**_WEEKDAYS, **_WEEKDAY_ABBR}
_MONTHS = {
    name.lower(): i
    for names in (calendar.month_name, calendar.month_abbr)
    for i, name in enumerate(names)
    if i
}

# Visual / non-temporal compounds whose tokens must never be consumed as time expressions.
_PROTECTED_COMPOUNDS = re.compile(
    r"\b(?:"
    r"night\s+(?:vision|sky|light|lights|owl|mode|shirt|gown|dress|stand|club|life|mare|time\s+mode)"
    r"|evening\s+(?:dress|gown|wear|bag|coat|suit|shoes)"
    r"|morning\s+(?:glory|star|dew|coat)"
    r"|day\s+(?:light|bed|care|pack|dream)"
    r"|sun\s*(?:glasses|hat|flower|roof|screen|set\s+strip)"
    r"|may\s+(?:flower|pole|be|have)"
    r"|march\s+(?:hare|ing)"
    r")\b",
    re.I,
)

# Leading conversational command prefixes only (never strip words mid-query).
_LEADING_FILLER = re.compile(
    r"^(?:(?:please\s+)?(?:show\s+me|find|search\s+for|look\s+for|get\s+me|list)"
    r"(?:\s+(?:any|all))?(?:\s+events?\s+(?:of|with))?"
    r"|(?:were\s+there|was\s+there|are\s+there|is\s+there)\s+(?:any\s+)?"
    r"|when\s+(?:did|was|were)\s+(?:the\s+|a\s+|an\s+)?"
    r"|did\s+(?:any\s+|a\s+|an\s+|the\s+)?)\s*",
    re.I,
)

# Clock token patterns.
_CLOCK_12H = r"(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*[ap]\.?m\.?"
_CLOCK_24H = r"(?:[01]?\d|2[0-3]):[0-5]\d"
_CLOCK_NAMED = r"noon|midday|midnight"
_CLOCK_FULL = rf"(?:{_CLOCK_12H}|{_CLOCK_24H}|{_CLOCK_NAMED})"
_CLOCK_BARE = r"(?:1[0-2]|0?[1-9])(?::[0-5]\d)?"

_CLOCK_RANGE_RE = re.compile(
    rf"\b(?:between|from)\s+({_CLOCK_FULL}|{_CLOCK_BARE})\s+(?:and|to|through|thru|-)\s+({_CLOCK_FULL})\b",
    re.I,
)
_CLOCK_BOUND_RE = re.compile(
    rf"\b(since|after|before|until|till|around|at)\s+({_CLOCK_FULL})\b",
    re.I,
)
_ROLLING_RE = re.compile(
    rf"\b(?:(?:in|over|during|for|within)\s+)?(?:the\s+)?(?:last|past)\s+"
    rf"(?:({_QTY_PAT})\s+)?(minutes?|mins?|hours?|hrs?|days?|weeks?|months?)\b",
    re.I,
)
_AGO_RE = re.compile(
    rf"\b(?:(?:about|around)\s+)?({_QTY_PAT})\s+"
    r"(minutes?|mins?|hours?|hrs?|days?|weeks?|months?)\s+ago\b",
    re.I,
)
_SPAN_RE = re.compile(
    r"\b(?:(?:during|over|on|in)\s+)?(?:the\s+)?"
    r"(this\s+week|last\s+week|past\s+week|(?:this\s+past|this|last|past)\s+weekend|weekend"
    r"|last\s+night|earlier\s+today)\b",
    re.I,
)

_DAY_TOKEN = (
    r"(?:today|yesterday|(?:(?:this\s+past|this|last|past)\s+)?(?:"
    + "|".join(sorted(_WEEKDAYS, key=len, reverse=True))
    + r")|(?:"
    + "|".join(sorted(_MONTHS, key=len, reverse=True))
    + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?"
    + r"|\d{4}-\d{1,2}-\d{1,2}"
    + r"|\d{1,2}/\d{1,2}(?:/\d{2,4})?)"
)
_DAY_RANGE_RE = re.compile(
    rf"\b(?:(?:from|between)\s+)?({_DAY_TOKEN})\s+(?:through|thru|to|and)\s+({_DAY_TOKEN})\b",
    re.I,
)
_SINGLE_DAY_RE = re.compile(
    rf"\b(?:(?:on|from|since|during)\s+)?({_DAY_TOKEN})\b",
    re.I,
)
_MONTH_ONLY_RE = re.compile(
    r"\b(?:in|during)\s+("
    + "|".join(sorted(_MONTHS, key=len, reverse=True))
    + r")(?:\s+(\d{4}))?\b",
    re.I,
)
_DAYPART_RE = re.compile(
    r"\b(?:(?:in\s+the|this|during\s+the)\s+)?(morning|afternoon|evening|night|tonight)\b",
    re.I,
)

_UNIT_MAP = {
    "min": "minute",
    "minute": "minute",
    "hr": "hour",
    "hour": "hour",
    "day": "day",
    "week": "week",
    "month": "month",
}

_DAYPARTS: dict[str, tuple[int, int]] = {
    "morning": (5, 12),
    "afternoon": (12, 18),
    "evening": (18, 24),
    "night": (18, 24),
    "tonight": (18, 24),
}


def _parse_quantity(raw: str | None) -> tuple[float, bool]:
    """Return ``(amount, is_half_hour_special)`` for a digit or English quantity phrase."""
    if not raw:
        return 1.0, False
    cleaned = " ".join(raw.lower().split())
    if cleaned in {"half a", "half an", "a half"}:
        return 0.5, True
    if cleaned.startswith("a couple"):
        return 2.0, False
    if cleaned == "a few":
        return 3.0, False
    if cleaned in _WORD_NUMBERS:
        return float(_WORD_NUMBERS[cleaned]), False
    return float(max(1, int(cleaned))), False


def _canonical_unit(raw: str) -> str:
    return _UNIT_MAP[raw.lower().rstrip("s")]


def _parse_clock_hm(token: str, fallback_meridiem: str | None = None) -> tuple[int, int, str | None]:
    """Parse 12h, 24h, named ('noon'/'midnight'), or bare clock into ``(hour, minute, meridiem)``."""
    s = " ".join(token.strip().lower().replace(".", "").split())
    if s in {"noon", "midday"}:
        return 12, 0, "pm"
    if s == "midnight":
        return 0, 0, "am"
    if s.endswith(("am", "pm")):
        mer = s[-2:]
        core = s[:-2].strip()
        h_s, _, m_s = core.partition(":")
        hour = int(h_s) % 12 + (12 if mer == "pm" else 0)
        return hour, int(m_s or 0), mer
    if ":" in s:
        h_s, _, m_s = s.partition(":")
        hour, minute = int(h_s), int(m_s)
        if fallback_meridiem and hour <= 12:
            hour = hour % 12 + (12 if fallback_meridiem == "pm" else 0)
            return hour, minute, fallback_meridiem
        return hour, minute, None
    hour = int(s)
    if fallback_meridiem:
        hour = hour % 12 + (12 if fallback_meridiem == "pm" else 0)
        return hour, 0, fallback_meridiem
    return hour, 0, None


def _clock_on(day: datetime, hour: int, minute: int) -> datetime:
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _protected_spans(text: str) -> list[tuple[int, int]]:
    return [m.span() for m in _PROTECTED_COMPOUNDS.finditer(text)]


def _overlaps_protected(span: tuple[int, int], protected: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(s < pe and ps < e for ps, pe in protected)


def _find_unprotected(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    protected = _protected_spans(text)
    for match in pattern.finditer(text):
        if not _overlaps_protected(match.span(), protected):
            return match
    return None


def _resolve_day_token(token: str, now: datetime) -> tuple[datetime, str] | None:
    """Resolve a single day expression into local midnight ``datetime`` + short tag."""
    tz = now.tzinfo
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    raw = " ".join(token.strip().lower().split())

    if raw == "today":
        return today, "today"
    if raw == "yesterday":
        return today - timedelta(days=1), "yesterday"

    # Weekday handling: bare matching weekday means today (e.g. "on Wednesday afternoon"),
    # whereas "last Wednesday" on a Wednesday means 7 days ago.
    wd_match = re.fullmatch(
        r"(?:(this\s+past|this|last|past)\s+)?("
        + "|".join(sorted(_WEEKDAYS, key=len, reverse=True))
        + r")",
        raw,
    )
    if wd_match:
        mod, wd_name = wd_match.groups()
        target_wd = _WEEKDAYS[wd_name]
        delta = (today.weekday() - target_wd) % 7
        if delta == 0 and mod in {"last", "past", "this past"}:
            delta = 7
        day = today - timedelta(days=delta)
        tag = f"last_{wd_name}" if mod in {"last", "past", "this past"} else wd_name
        return day, tag

    # Delegate ISO, slash, and month-day dates to dateparser with strict past preference.
    naive_now = now.replace(tzinfo=None)
    parsed = dateparser.parse(
        raw,
        languages=["en"],
        settings={
            "RELATIVE_BASE": naive_now,
            "PREFER_DATES_FROM": "past",
            "RETURN_AS_TIMEZONE_AWARE": False,
            "DATE_ORDER": "MDY",
        },
    )
    if parsed is None:
        # Handle leap day fallback (e.g. "Feb 29" in a non-leap year) cleanly.
        md = re.fullmatch(
            r"(?:(" + "|".join(_MONTHS) + r")\.?\s+(\d{1,2})|(\d{1,2})/(\d{1,2}))",
            raw,
        )
        if md:
            m = _MONTHS[md[1]] if md[1] else int(md[3])
            d = int(md[2] or md[4])
            year = today.year - ((m, d) > (today.month, today.day))
            for y in range(year, year - 8, -1):
                try:
                    day = today.replace(year=y, month=m, day=d)
                except ValueError:
                    continue
                return day, day.date().isoformat()
        return None

    day = datetime(parsed.year, parsed.month, parsed.day, tzinfo=tz)
    return day, day.date().isoformat()


def _dateparser_fallback_date(text: str, now: datetime) -> tuple[tuple[int, int], datetime, str, str] | None:
    """Use ``dateparser`` to resolve remaining natural date phrases (e.g. '2 weeks ago')."""
    protected = _protected_spans(text)
    ddp = DateDataParser(
        languages=["en"],
        settings={
            "RELATIVE_BASE": now.replace(tzinfo=None),
            "PREFER_DATES_FROM": "past",
            "RETURN_AS_TIMEZONE_AWARE": False,
            "STRICT_PARSING": False,
        },
    )
    # Only try structured natural-date patterns dateparser excels at without matching noise.
    candidates = re.finditer(
        r"\b(?:(?:on|in|from|during)\s+)?(?:"
        r"\d{4}-\d{1,2}-\d{1,2}"
        r"|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        r"\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?"
        r"|\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|"
        r"apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
        r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?:,?\s+\d{4})?"
        r")\b",
        text,
        re.I,
    )
    for match in candidates:
        if _overlaps_protected(match.span(), protected):
            continue
        data = ddp.get_date_data(match.group(0))
        if data and data.date_obj is not None:
            dt = datetime(
                data.date_obj.year,
                data.date_obj.month,
                data.date_obj.day,
                tzinfo=now.tzinfo,
            )
            return match.span(), dt, data.period or "day", dt.date().isoformat()
    return None


def _clean_visual_query(text: str) -> str:
    """Strip only leading conversational command phrasing and dangling boundary punctuation."""
    cleaned = " ".join(text.split())
    # Apply leading filler strip up to twice for stacked prefixes ("show me any ...").
    for _ in range(2):
        updated = _LEADING_FILLER.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    # Remove orphaned trailing prepositions left behind when a trailing time phrase was consumed.
    cleaned = re.sub(r"\s+\b(?:on|from|at|in|during|over|since|before|after|between)\s*$", "", cleaned, flags=re.I)
    return " ".join(cleaned.split()).strip(" ,.!?")


def parse_time_window(query: str, now_epoch_ms: int, tz_name: str = "UTC") -> dict[str, Any]:
    """Parse temporal constraints from a natural-language Find Anything query.

    Returns ``{"visualQuery": str}`` plus optional ``startTime`` (epoch ms),
    ``endTime`` (epoch ms), and ``timeTag`` (short label).
    """
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")

    now = datetime.fromtimestamp(now_epoch_ms / 1000, tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    visual = " ".join((query or "").split())

    def consume_span(span: tuple[int, int]) -> None:
        nonlocal visual
        visual = " ".join((visual[: span[0]] + " " + visual[span[1] :]).split())

    def consume(match: re.Match[str]) -> None:
        consume_span(match.span())

    start: datetime | None = None
    end: datetime | None = None
    tag = ""

    # 1. Named calendar spans ("this week", "last week", "this past weekend", "last night")
    # Checked before rolling durations so "last week" maps to the previous calendar week (Mon-Mon).
    if span := _find_unprotected(_SPAN_RE, visual):
        raw_span = " ".join(span[1].lower().split())
        monday = today - timedelta(days=today.weekday())
        if raw_span == "last night":
            start, end, tag = today - timedelta(hours=6), today + timedelta(hours=6), "last_night"
        elif raw_span == "earlier today":
            start, end, tag = today, now, "earlier_today"
        elif "weekend" in raw_span:
            sat = today - timedelta(days=(today.weekday() - 5) % 7)
            if ("last" in raw_span or "past" in raw_span) and today.weekday() >= 5:
                sat -= timedelta(days=7)
            start = sat
            end = min(sat + timedelta(days=2), now)
            tag = raw_span.replace(" ", "_")
        elif raw_span in {"last week", "past week"}:
            start, end, tag = monday - timedelta(days=7), monday, "last_week"
        else:
            start, end, tag = monday, now, "this_week"
        consume(span)

    # 2. Rolling elapsed durations ("past 25 minutes", "last 48 hours", "last 2 weeks")
    elif rolling := _find_unprotected(_ROLLING_RE, visual):
        qty, is_half = _parse_quantity(rolling[1])
        unit = _canonical_unit(rolling[2])
        utc_now = now.astimezone(UTC)
        if is_half and unit == "hour":
            elapsed = timedelta(minutes=30)
            tag = "last_30_minutes"
        elif unit == "month":
            start = now - relativedelta(months=max(1, int(qty)))
            end = now
            tag = f"last_{int(qty)}_months" if rolling[1] else "last_month"
            consume(rolling)
            elapsed = None
        else:
            kwargs = {unit + "s": qty}
            elapsed = timedelta(**kwargs)
            n_int = int(qty) if qty.is_integer() else qty
            tag = f"last_{n_int}_{unit}s" if rolling[1] else f"last_{unit}"
        if elapsed is not None:
            start = utc_now - min(elapsed, utc_now - datetime.min.replace(tzinfo=UTC))
            end = utc_now
            consume(rolling)

    # 3. Multi-day ranges ("Monday through Wednesday", "from Nov 28 to Dec 1")
    elif day_range := _find_unprotected(_DAY_RANGE_RE, visual):
        r1 = _resolve_day_token(day_range[1], now)
        r2 = _resolve_day_token(day_range[2], now)
        if r1 and r2:
            d1, t1 = r1
            d2, t2 = r2
            if d2 < d1:
                # Weekday range like "Monday through Wednesday" where dateparser pushed end back a week.
                wd2 = _WEEKDAYS.get(day_range[2].strip().lower())
                if wd2 is not None:
                    d2 = d1 + timedelta(days=(wd2 - d1.weekday()) % 7)
                else:
                    d1, d2 = d2, d1
            start = d1
            end = min(d2 + timedelta(days=1), now) if d2 >= today else d2 + timedelta(days=1)
            tag = f"{t1}_to_{t2}"
            consume(day_range)

    # 4. Compositional day anchor + relative "ago" + month + clock range/bound + daypart
    if start is None:
        anchor_day = today
        has_day_anchor = False
        day_tag = ""
        clock_applied = False

        # 4a. Extract explicit clock range or boundary first so dateparser doesn't swallow it.
        clock_kind: str | None = None
        clock_spec: tuple[Any, ...] = ()
        if cr := _find_unprotected(_CLOCK_RANGE_RE, visual):
            raw_start, raw_end = cr[1], cr[2]
            eh, em, end_mer = _parse_clock_hm(raw_end)
            sh, sm, start_mer = _parse_clock_hm(raw_start, fallback_meridiem=end_mer)
            # "between 11 and 2pm": if bare start hour (1..11) > end hour in 12h, flip to opposite meridiem
            if start_mer == end_mer and not re.search(r"[ap]\.?m|:", raw_start, re.I):
                bare_h = int(raw_start.strip())
                if sh > eh and end_mer == "pm" and 1 <= bare_h < 12:
                    sh = bare_h % 12
            clock_kind = "range"
            clock_spec = (sh, sm, eh, em)
            consume(cr)
        elif cb := _find_unprotected(_CLOCK_BOUND_RE, visual):
            mode = cb[1].lower()
            h, m, _ = _parse_clock_hm(cb[2])
            clock_kind = "bound"
            clock_spec = (mode, h, m)
            consume(cb)

        # 4b. Relative "N units ago" ("two days ago", "a couple hours ago", "30 minutes ago")
        if ago := _find_unprotected(_AGO_RE, visual):
            qty, is_half = _parse_quantity(ago[1])
            unit = _canonical_unit(ago[2])
            if is_half and unit == "hour":
                target = now - timedelta(minutes=30)
                start = target - timedelta(minutes=10)
                end = min(now, target + timedelta(minutes=10))
                tag = "30_minutes_ago"
                clock_applied = True
            elif unit == "minute":
                target = now - timedelta(minutes=qty)
                start = target - timedelta(minutes=10)
                end = min(now, target + timedelta(minutes=10))
                tag = f"{int(qty)}_minutes_ago"
                clock_applied = True
            elif unit == "hour":
                target = now - timedelta(hours=qty)
                start = target - timedelta(minutes=30)
                end = min(now, target + timedelta(minutes=30))
                tag = f"{int(qty)}_hours_ago"
                clock_applied = True
            elif unit == "day":
                anchor_day = today - timedelta(days=int(qty))
                has_day_anchor = True
                day_tag = f"{int(qty)}_days_ago"
            elif unit == "week":
                anchor_day = today - timedelta(weeks=int(qty))
                has_day_anchor = True
                day_tag = f"{int(qty)}_weeks_ago"
            elif unit == "month":
                anchor_day = today - relativedelta(months=int(qty))
                has_day_anchor = True
                day_tag = f"{int(qty)}_months_ago"
            consume(ago)

        # 4c. Month-only anchor ("in November", "during Oct 2026")
        if not has_day_anchor and not clock_applied:
            if m_only := _find_unprotected(_MONTH_ONLY_RE, visual):
                m_num = _MONTHS[m_only[1].lower()]
                if m_only[2]:
                    yr = int(m_only[2])
                else:
                    yr = today.year - (1 if m_num > today.month else 0)
                start = datetime(yr, m_num, 1, tzinfo=tz)
                next_month = start + relativedelta(months=1)
                end = min(next_month, now) if (yr == today.year and m_num == today.month) else next_month
                tag = f"{calendar.month_name[m_num].lower()}_{yr}"
                clock_applied = True
                consume(m_only)

        # 4d. Single day anchor (weekday, today/yesterday, ISO date, "Dec 1", "12/1", or dateparser)
        if not has_day_anchor and not clock_applied:
            if single_day := _find_unprotected(_SINGLE_DAY_RE, visual):
                resolved = _resolve_day_token(single_day[1], now)
                if resolved is not None:
                    anchor_day, day_tag = resolved
                    has_day_anchor = True
                    consume(single_day)
            elif fb := _dateparser_fallback_date(visual, now):
                fb_span, fb_day, fb_period, fb_tag = fb
                if fb_period == "month":
                    start = fb_day.replace(day=1)
                    end = start + relativedelta(months=1)
                    tag = fb_tag
                    clock_applied = True
                else:
                    anchor_day = fb_day
                    day_tag = fb_tag
                    has_day_anchor = True
                consume_span(fb_span)

        # 4e. Daypart ("morning", "afternoon", "evening", "night", "tonight") — protected against compounds
        daypart_name: str | None = None
        if not clock_applied and clock_kind is None:
            if dp := _find_unprotected(_DAYPART_RE, visual):
                daypart_name = dp[1].lower()
                consume(dp)

        # 4f. Compose final [start, end] from day anchor + clock/daypart
        if not clock_applied:
            if clock_kind == "range":
                sh, sm, eh, em = clock_spec
                start = _clock_on(anchor_day, sh, sm)
                end = _clock_on(anchor_day, eh, em)
                if end <= start:
                    end += timedelta(days=1)
                tag = f"{day_tag}_range".lstrip("_")
            elif clock_kind == "bound":
                mode, h, m = clock_spec
                clock = _clock_on(anchor_day, h, m)
                if mode == "since":
                    if not has_day_anchor and clock > now:
                        clock -= timedelta(days=1)
                    start, end = clock, now
                elif mode == "after":
                    start = clock
                    end = now if (not has_day_anchor and anchor_day == today and clock <= now) else anchor_day + timedelta(days=1)
                elif mode in {"before", "until", "till"}:
                    start, end = anchor_day, clock
                else:
                    radius = timedelta(minutes=30 if mode == "around" else 5)
                    start, end = clock - radius, clock + radius
                tag = f"{day_tag}_{mode}".lstrip("_")
            elif daypart_name is not None:
                lo, hi = _DAYPARTS[daypart_name]
                start = anchor_day + timedelta(hours=lo)
                end = anchor_day + timedelta(hours=hi)
                base_lbl = day_tag or "this"
                tag = f"{base_lbl}_{'evening' if daypart_name == 'tonight' else daypart_name}"
            elif has_day_anchor:
                start = anchor_day
                end = now if day_tag == "today" else anchor_day + timedelta(days=1)
                tag = day_tag

    result: dict[str, Any] = {"visualQuery": _clean_visual_query(visual)}
    if start is not None and end is not None and tag:
        result.update(
            startTime=int(start.timestamp() * 1000),
            endTime=int(end.timestamp() * 1000),
            timeTag=tag,
        )
    return result
