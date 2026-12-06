from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from datetime import time as clock_time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..framing import sanitize
from ..ledger import SourceItem, Upstream
from . import ConnectorConfigError, ConnectorError, ConnectorSpec, Poll
from .process import run_text

KEYS = frozenset({"url", "days", "timezone", "curl", "timeout", "env"})
DEFAULT_DAYS = 3
MAX_DAYS = 30
MAX_BYTES = 32 * 1024 * 1024
EXCERPT_CHARS = 500
MAX_DEPTH = 16
MAX_PROBLEMS = 20
TITLE_CHARS = 300
FIELD_CHARS = 200
TOO_BIG = f"over {MAX_BYTES // (1024 * 1024)} MB"
_SAFE_URL = re.compile(r"https?://[!#-\[\]-~]+", re.IGNORECASE)
_DATE = re.compile(r"\d{8}")
_DATE_TIME = re.compile(r"\d{8}T\d{6}Z?")
_DURATION = re.compile(r"\+?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")
_UNTIL = re.compile(r"UNTIL=([0-9TZ]+)", re.IGNORECASE)
_PARAM = re.compile(r';([^=;]+)=("[^"]*"|[^;]*)')
_CURL_EXIT = re.compile(r"exited (\d+):(.*)", re.S)
_HTTP_STATUS = re.compile(r"returned error: (\d{3})")
_CURL_CAUSES = {
    "3": "the url is malformed",
    "5": "its proxy couldn't be resolved",
    "6": "its host couldn't be resolved",
    "7": "its server couldn't be reached",
    "28": "it took too long",
    "35": "the TLS handshake failed",
    "47": "it redirected too many times",
    "52": "the server sent nothing",
    "56": "the connection dropped",
    "60": "its TLS certificate isn't trusted",
    "63": f"the calendar is {TOO_BIG}",
}
_PROPERTIES = frozenset(
    {"UID", "SUMMARY", "DESCRIPTION", "LOCATION", "URL", "STATUS", "ORGANIZER"}
    | {"DTSTART", "DTEND", "DURATION", "RRULE", "RDATE", "RECURRENCE-ID"}
)

Property = tuple[Mapping[str, str], str]


@dataclass
class _Problems:
    kept: list[str] = field(default_factory=list)
    dropped: int = 0

    def add(self, text: str) -> None:
        if len(self.kept) < MAX_PROBLEMS:
            self.kept.append(text)
        else:
            self.dropped += 1

    def all(self) -> tuple[str, ...]:
        return (*self.kept, *([f"and {self.dropped} more problems"] if self.dropped else []))


@dataclass(frozen=True)
class IcsConnector:
    url: str
    days: int
    zone: ZoneInfo | None
    curl: tuple[str, ...]
    timeout: float
    env_names: tuple[str, ...]
    clock: Callable[[], float] = time.time

    def poll(self, cursor: str) -> Poll:
        text = self._fetch(time.monotonic() + self.timeout)
        if len(text) > MAX_BYTES:
            raise ConnectorError(f"the calendar from {_shown(self.url)} is {TOO_BIG}")
        if "BEGIN:VCALENDAR" not in text:
            raise ConnectorError(f"{_shown(self.url)} didn't return a calendar")
        if "END:VCALENDAR" not in text:
            raise ConnectorError(f"the calendar from {_shown(self.url)} is cut short")
        now = datetime.fromtimestamp(self.clock(), UTC).astimezone(self.zone)
        window_end = _midnight(now.date() + timedelta(days=self.days), self.zone)
        items: dict[str, SourceItem] = {}
        events, problems = _events(text)
        repeating = 0
        unknown_zones: set[str] = set()
        for event in events:
            if _text(event, "STATUS").upper() == "CANCELLED":
                continue
            if ("RRULE" in event or "RDATE" in event) and "RECURRENCE-ID" not in event:
                repeating += _may_repeat_in_window(event, now, window_end, self.zone)
                continue
            try:
                item = _item(event, now, window_end, self.zone, unknown_zones)
            except ConnectorError as error:
                problems.add(str(error))
                continue
            if item is not None:
                items[item.external_id] = item
        notes = []
        if repeating:
            notes.append(
                f"{repeating} repeating event{'' if repeating == 1 else 's'} left out, RRULE isn't expanded yet"
            )
        if unknown_zones:
            used = self.zone.key if self.zone else "this machine's timezone"
            notes.append(f"unknown timezones read as {used}: {', '.join(sorted(unknown_zones)[:3])}")
        return Poll(tuple(items.values()), complete=False, problems=problems.all(), notes=tuple(notes))

    def confirm(self, external_id: str) -> Upstream:
        return Upstream.UNKNOWN

    def _fetch(self, deadline: float) -> str:
        left = deadline - time.monotonic()
        argv = [
            *self.curl,
            "-q",
            "-sS",
            "--fail",
            "--location",
            "--proto",
            "=https" if self.url.lower().startswith("https://") else "=http,https",
            "--max-redirs",
            "5",
            "--max-filesize",
            str(MAX_BYTES),
            "--max-time",
            f"{max(left, 1):.0f}",
            "--config",
            "-",
        ]
        # the url goes in on stdin so a secret feed never shows in the process list
        try:
            return run_text(argv, self.env_names, left, stdin=f'url = "{self.url}"\n')
        except ConnectorError as error:
            raise ConnectorError(f"fetching {_shown(self.url)} failed: {_cause(str(error))}") from None


def _shown(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or ''}/…"


def _cause(message: str) -> str:
    failed = _CURL_EXIT.search(message)
    if failed is None:
        return message
    code, stderr = failed.groups()
    if code == "22" and (status := _HTTP_STATUS.search(stderr)):
        return f"the server answered HTTP {status.group(1)}"
    return _CURL_CAUSES.get(code, f"curl exited {code}")


def _lines(text: str) -> list[str]:
    return re.split(r"\r?\n", re.sub(r"\r?\n[ \t]", "", text))


def _events(text: str) -> tuple[list[dict[str, Property]], _Problems]:
    events: list[dict[str, Property]] = []
    problems = _Problems()
    stack: list[str] = []
    for line in _lines(text):
        name, params, value = _property(line)
        if name == "BEGIN":
            if len(stack) >= MAX_DEPTH:
                raise ConnectorError(f"the calendar nests components more than {MAX_DEPTH} deep")
            stack.append(value.strip().upper())
            if stack == ["VCALENDAR", "VEVENT"]:
                events.append({})
        elif name == "END":
            closing = value.strip().upper()
            if closing not in stack:
                problems.add(f"END:{closing[:20]!r} closes nothing that's open")
                continue
            if stack[-1] != closing:
                problems.add(f"END:{closing[:20]!r} also closes {stack[-1][:20]!r}")
            del stack[len(stack) - 1 - stack[::-1].index(closing) :]
        elif stack == ["VCALENDAR", "VEVENT"] and name in _PROPERTIES:
            events[-1].setdefault(name, (params, value))
    for name in stack:
        problems.add(f"BEGIN:{name[:20]!r} is never closed")
    return events, problems


def _property(line: str) -> tuple[str, dict[str, str], str]:
    quoted = False
    for index, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == ":" and not quoted:
            head, value = line[:index], line[index + 1 :]
            params = {key.upper(): raw.strip('"') for key, raw in _PARAM.findall(head)}
            return head.split(";", 1)[0].upper(), params, value
    return "", {}, ""


def _text(event: Mapping[str, Property], name: str) -> str:
    return event[name][1] if name in event else ""


def _unescape(value: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda match: "\n" if match.group(1) in "nN" else match.group(1), value)


def _flat(value: str, limit: int) -> str:
    return " ".join(sanitize(_unescape(value), limit=limit).split())


def _may_repeat_in_window(
    event: Mapping[str, Property], now: datetime, window_end: datetime, zone: ZoneInfo | None
) -> bool:
    try:
        start, _ = _moment(event["DTSTART"], zone, set(), "")
        if start >= window_end:
            return False
        until = _UNTIL.search(_text(event, "RRULE"))
        if until is None or "RDATE" in event:
            return True
        last, all_day = _moment(({}, until.group(1)), zone, set(), "")
    except (KeyError, ConnectorError):
        return True
    return last + timedelta(days=1 if all_day else 0) >= now


def _item(
    event: Mapping[str, Property],
    now: datetime,
    window_end: datetime,
    zone: ZoneInfo | None,
    unknown_zones: set[str],
) -> SourceItem | None:
    uid = sanitize(_text(event, "UID"), limit=FIELD_CHARS).strip()
    if not uid:
        raise ConnectorError("an event without a UID")
    if "DTSTART" not in event:
        raise ConnectorError(f"event {uid[:40]} has no DTSTART")
    start, all_day = _moment(event["DTSTART"], zone, unknown_zones, uid)
    end, end_all_day = _moment(event["DTEND"], zone, unknown_zones, uid) if "DTEND" in event else (start, all_day)
    if "DTEND" not in event and "DURATION" in event:
        end = start + _duration(event["DURATION"][1], uid)
    elif "DTEND" not in event or end_all_day != all_day:
        end = start + timedelta(days=1) if all_day else start
    if start >= window_end or max(start, end) < now:
        return None
    days_away = (start.date() - now.date()).days
    last_day = (end - timedelta(days=1) if all_day else end).date()
    if days_away >= 0:
        when = start.strftime("%a %d %b" if all_day else "%a %d %b %H:%M")
    else:
        when = f"ongoing until {last_day:%a %d %b}"
    summary = _flat(_text(event, "SUMMARY"), TITLE_CHARS) or "(no title)"
    link = _flat(_text(event, "URL"), EXCERPT_CHARS)
    organizer = _flat(_text(event, "ORGANIZER"), FIELD_CHARS)
    status = _text(event, "STATUS").upper()
    meta = {
        "days_away": str(days_away),
        "all_day": "true" if all_day else "",
        "end": end.date().isoformat() if all_day else end.isoformat(),
        "location": _flat(_text(event, "LOCATION"), FIELD_CHARS),
        "organizer": organizer[7:] if organizer.lower().startswith("mailto:") else "",
        "status": "tentative" if status == "TENTATIVE" else "",
    }
    recurrence = _flat(_text(event, "RECURRENCE-ID"), 40)
    return SourceItem(
        external_id=f"{uid}/{recurrence}" if recurrence else uid,
        title=f"{when} {summary}",
        url=link if link.lower().startswith(("https://", "http://")) else "",
        due=start.date().isoformat() if all_day else start.isoformat(),
        excerpt=sanitize(_unescape(_text(event, "DESCRIPTION")), limit=EXCERPT_CHARS),
        meta={key: value for key, value in meta.items() if value},
    )


def _moment(prop: Property, zone: ZoneInfo | None, unknown_zones: set[str], uid: str) -> tuple[datetime, bool]:
    params, value = prop
    value = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or _DATE.fullmatch(value):
        if not _DATE.fullmatch(value):
            raise ConnectorError(f"event {uid[:40]} has an unreadable date {value[:40]!r}")
        try:
            return _midnight(datetime.strptime(value, "%Y%m%d").date(), zone), True
        except ValueError as error:
            raise ConnectorError(f"event {uid[:40]} has an unreadable date {value[:40]!r}") from error
    if not _DATE_TIME.fullmatch(value):
        raise ConnectorError(f"event {uid[:40]} has an unreadable time {value[:40]!r}")
    utc = value.endswith("Z")
    source: tzinfo | None = UTC if utc else _zone(params.get("TZID", ""), unknown_zones) or zone
    try:
        naive = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    except ValueError as error:
        raise ConnectorError(f"event {uid[:40]} has an unreadable time {value[:40]!r}") from error
    if source is None:
        return naive.astimezone(), False
    return naive.replace(tzinfo=source).astimezone(zone), False


def _zone(name: str, unknown_zones: set[str]) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, KeyError):
        unknown_zones.add(sanitize(name, limit=40))
        return None


def _midnight(day: date, zone: ZoneInfo | None) -> datetime:
    midnight = datetime.combine(day, clock_time())
    return midnight.replace(tzinfo=zone) if zone else midnight.astimezone()


def _duration(value: str, uid: str) -> timedelta:
    if not (match := _DURATION.fullmatch(value.strip())):
        raise ConnectorError(f"event {uid[:40]} has an unreadable DURATION {value[:40]!r}")
    weeks, days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def build(spec: ConnectorSpec) -> IcsConnector:
    where = f"[connectors.{spec.name}]"
    url = spec.settings.get("url")
    if isinstance(url, str) and url.lower().startswith("webcal://"):
        raise ConnectorConfigError(f"{where} url must start with https://, so write webcal:// as https://")
    if not isinstance(url, str) or not _SAFE_URL.fullmatch(url) or not urlsplit(url).hostname:
        raise ConnectorConfigError(f"{where} url must be the calendar's https:// or http:// address")
    days = spec.settings.get("days", DEFAULT_DAYS)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise ConnectorConfigError(f"{where} days must be a whole number from 1 to {MAX_DAYS}")
    zone_name = spec.settings.get("timezone", "")
    if not isinstance(zone_name, str) or (zone_name and _zone(zone_name, set()) is None):
        raise ConnectorConfigError(f"{where} timezone must be a name such as Europe/Paris")
    configured = spec.settings.get("curl", "curl")
    curl = [configured] if isinstance(configured, str) else configured
    if not isinstance(curl, list) or not curl or not all(isinstance(part, str) and part for part in curl):
        raise ConnectorConfigError(f"{where} curl must be a command name, a path, or a list of arguments")
    timeout = spec.settings.get("timeout", 60)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 300:
        raise ConnectorConfigError(f"{where} timeout must be between 0 and 300 seconds")
    env = spec.settings.get("env", [])
    if not isinstance(env, list) or not all(isinstance(name, str) for name in env):
        raise ConnectorConfigError(f"{where} env must be a list of variable names")
    zone = ZoneInfo(zone_name) if zone_name else None
    return IcsConnector(url, days, zone, tuple(curl), float(timeout), tuple(env))
