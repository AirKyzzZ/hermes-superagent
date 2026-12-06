from __future__ import annotations

import json
import shutil
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from superagent.connectors import ConnectorConfigError, ConnectorError, ConnectorSpec, ics, parse_specs
from superagent.ledger import Ledger, Upstream
from superagent.polling import poll_sources

FAKE_CURL = Path(__file__).with_name("fake_curl_ics.py")
CALENDAR = Path(__file__).with_name("fixtures").joinpath("calendar.synthetic.ics").read_text(encoding="utf-8")
SECRET = "s3cr3tT0ken"
URL = f"https://user:pa55@calendar.example.com/private-{SECRET}/basic.ics?key={SECRET}&x=%20"
PARIS = ZoneInfo("Europe/Paris")
MONDAY = datetime(2026, 11, 9, 8, 0, tzinfo=PARIS).timestamp()
TUESDAY = datetime(2026, 11, 10, 8, 0, tzinfo=PARIS).timestamp()


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ics.json"
    monkeypatch.setenv("FAKE_ICS_FIXTURE", str(path))
    return path


def write(path: Path, **data: Any) -> None:
    path.write_text(json.dumps({"url": URL, "body": CALENDAR, **data}), encoding="utf-8")


def calendar(*events: str) -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def vevent(*lines: str) -> str:
    return "BEGIN:VEVENT\r\n" + "".join(f"{line}\r\n" for line in lines) + "END:VEVENT\r\n"


def spec_for(tmp_path: Path, **extra: object) -> ConnectorSpec:
    wrapper = tmp_path / "curl"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_CURL} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    body = {
        "type": "ics",
        "every": "0s",
        "url": URL,
        "timezone": "Europe/Paris",
        "curl": str(wrapper),
        "env": ["FAKE_ICS_FIXTURE"],
        **extra,
    }
    return parse_specs({"team-calendar": body})[0]


def connector(spec: ConnectorSpec, at: float = MONDAY) -> ics.IcsConnector:
    return replace(ics.build(spec), clock=lambda: at)


def test_an_event_becomes_an_item_titled_with_when_it_is(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    poll = connector(spec_for(tmp_path)).poll("")
    assert poll.problems == () and not poll.complete
    dentist = poll.items[0]
    assert dentist.external_id == "dentist-1@example.com"
    assert dentist.title == "Mon 09 Nov 14:00 Dentist"
    assert dentist.due == "2026-11-09T14:00:00+01:00"
    assert dentist.url == "https://example.com/events/1"
    assert dentist.excerpt == "Bring the x-ray\nand the insurance card; both are in the blue folder"
    assert dentist.meta == {
        "days_away": "0",
        "end": "2026-11-09T14:30:00+01:00",
        "location": "1 Example Street, Bordeaux",
        "organizer": "owner@example.com",
    }


def test_the_window_holds_the_next_few_days_and_whats_ongoing(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    items = {item.title: item for item in connector(spec_for(tmp_path)).poll("").items}
    assert set(items) == {
        "Mon 09 Nov 14:00 Dentist",
        "Tue 10 Nov 09:00 Team standup",
        "Wed 11 Nov Day off",
        "ongoing until Thu 12 Nov Conference",
        "Tue 10 Nov 01:00 Late call",
        "Tue 10 Nov 12:00 Lunch",
        "Tue 10 Nov 11:00 Weekly sync (moved)",
    }
    day_off = items["Wed 11 Nov Day off"]
    assert (day_off.due, day_off.meta["all_day"], day_off.meta["end"]) == ("2026-11-11", "true", "2026-11-12")
    assert items["ongoing until Thu 12 Nov Conference"].meta["days_away"] == "-3"
    assert items["Tue 10 Nov 09:00 Team standup"].meta["status"] == "tentative"
    assert items["Tue 10 Nov 11:00 Weekly sync (moved)"].external_id == "weekly-1@example.com/20261116T100000"


def test_utc_and_tzid_times_are_shown_in_the_configured_timezone(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    items = {item.external_id: item for item in connector(spec_for(tmp_path)).poll("").items}
    assert items["standup-1@example.com"].due == "2026-11-10T09:00:00+01:00"
    late = items["late-call-1@example.com"]
    assert (late.due, late.meta["end"], late.meta["days_away"]) == (
        "2026-11-10T01:00:00+01:00",
        "2026-11-10T02:00:00+01:00",
        "1",
    )
    tokyo = connector(spec_for(tmp_path, timezone="Asia/Tokyo")).poll("").items
    assert {item.external_id: item.due for item in tokyo}["standup-1@example.com"] == "2026-11-10T17:00:00+09:00"


def test_a_floating_time_is_read_in_the_configured_timezone(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    items = {item.external_id: item for item in connector(spec_for(tmp_path, timezone="Asia/Tokyo")).poll("").items}
    assert items["lunch-1@example.com"].due == "2026-11-10T12:00:00+09:00"


@pytest.fixture
def new_york(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_without_a_timezone_times_are_this_machines_local_time(tmp_path: Path, fixture: Path, new_york: None) -> None:
    utc_call = vevent("UID:u1", "DTSTART:20261109T130000Z", "SUMMARY:Call")
    floating = vevent("UID:u2", "DTSTART:20261109T150000", "SUMMARY:Floating")
    all_day = vevent("UID:u3", "DTSTART;VALUE=DATE:20261110", "SUMMARY:Holiday")
    write(fixture, body=calendar(utc_call, floating, all_day))
    items = {item.external_id: item for item in connector(spec_for(tmp_path, timezone="")).poll("").items}
    assert items["u1"].due == "2026-11-09T08:00:00-05:00"
    assert items["u2"].due == "2026-11-09T15:00:00-05:00"
    assert items["u3"].due == "2026-11-10" and items["u3"].meta["days_away"] == "1"


def test_cancelled_past_and_far_events_are_left_out(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    titles = " ".join(item.title for item in connector(spec_for(tmp_path)).poll("").items)
    assert "Cancelled" not in titles and "Yesterday" not in titles and "Next week" not in titles
    assert "Alarm" not in json.dumps([item.excerpt for item in connector(spec_for(tmp_path)).poll("").items])


def test_repeating_events_are_left_out_with_a_note(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    poll = connector(spec_for(tmp_path)).poll("")
    assert "weekly-1@example.com" not in {item.external_id for item in poll.items}
    assert poll.notes == ("1 repeating event left out, RRULE isn't expanded yet",)
    assert poll.problems == ()


def test_only_repeating_events_that_could_fall_in_the_window_are_counted(tmp_path: Path, fixture: Path) -> None:
    ended = vevent("UID:r1", "DTSTART:20250106T090000Z", "RRULE:FREQ=WEEKLY;UNTIL=20250630T090000Z")
    ended_by_date = vevent("UID:r2", "DTSTART;VALUE=DATE:20250106", "RRULE:FREQ=DAILY;UNTIL=20261108")
    not_yet = vevent("UID:r3", "DTSTART:20261201T090000Z", "RRULE:FREQ=DAILY")
    open_ended = vevent("UID:r4", "DTSTART:20250106T090000Z", "RRULE:FREQ=WEEKLY")
    until_today = vevent("UID:r5", "DTSTART;VALUE=DATE:20250106", "RRULE:FREQ=DAILY;UNTIL=20261109")
    with_dates = vevent("UID:r6", "DTSTART:20250106T090000Z", "RDATE:20261110T090000Z")
    write(fixture, body=calendar(ended, ended_by_date, not_yet, open_ended, until_today, with_dates))
    poll = connector(spec_for(tmp_path)).poll("")
    assert poll.items == () and poll.notes == ("3 repeating events left out, RRULE isn't expanded yet",)


def test_crlf_line_endings_and_folds_read_the_same(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    plain = connector(spec_for(tmp_path)).poll("").items
    write(fixture, body=CALENDAR.replace("\n", "\r\n"))
    assert connector(spec_for(tmp_path)).poll("").items == plain
    write(fixture, body=calendar(vevent("UID:u1", "DTSTART:20261109T130000Z", "SUMMARY:Quarterly plan", "\tning")))
    [item] = connector(spec_for(tmp_path)).poll("").items
    assert item.title == "Mon 09 Nov 14:00 Quarterly planning"


def test_more_days_reach_further(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    titles = {item.title for item in connector(spec_for(tmp_path, days=14)).poll("").items}
    assert "Fri 20 Nov 10:00 Next week" in titles


def test_an_event_without_a_title_still_shows(tmp_path: Path, fixture: Path) -> None:
    write(fixture, body=calendar(vevent("UID:u1", "DTSTART;VALUE=DATE:20261110")))
    [item] = connector(spec_for(tmp_path)).poll("").items
    assert item.title == "Tue 10 Nov (no title)"


def test_an_unknown_tzid_is_read_in_the_configured_timezone_with_a_note(tmp_path: Path, fixture: Path) -> None:
    write(fixture, body=calendar(vevent("UID:u1", "DTSTART;TZID=W. Europe Standard Time:20261109T150000")))
    poll = connector(spec_for(tmp_path)).poll("")
    assert poll.items[0].due == "2026-11-09T15:00:00+01:00"
    assert poll.notes == ("unknown timezones read as Europe/Paris: W. Europe Standard Time",)


def test_a_quoted_tzid_and_durations_in_weeks_are_read(tmp_path: Path, fixture: Path) -> None:
    quoted = vevent("UID:u1", 'DTSTART;TZID="America/New_York":20261109T190000', "DURATION:+P1W")
    write(fixture, body=calendar(quoted, vevent("UID:u2", "DTSTART:20261109T130000Z", "DURATION:-PT1H")))
    poll = connector(spec_for(tmp_path)).poll("")
    [item] = poll.items
    assert (item.due, item.meta["end"]) == ("2026-11-10T01:00:00+01:00", "2026-11-17T01:00:00+01:00")
    assert len(poll.problems) == 1 and "DURATION" in poll.problems[0]


def test_an_all_day_start_ignores_a_timed_end(tmp_path: Path, fixture: Path) -> None:
    write(fixture, body=calendar(vevent("UID:u1", "DTSTART;VALUE=DATE:20261110", "DTEND:20261112T100000Z")))
    [item] = connector(spec_for(tmp_path)).poll("").items
    assert (item.title, item.meta["end"]) == ("Tue 10 Nov (no title)", "2026-11-11")


def test_calendar_text_is_cleaned_and_capped(tmp_path: Path, fixture: Path) -> None:
    long = "x" * 5000
    event = vevent(
        f"UID:u1\x00{long}",
        "DTSTART:20261109T130000Z",
        f"SUMMARY:Call\x07 \u202eevil {long}",
        f"LOCATION:Room\x1b[31m {long}",
        f"ORGANIZER:mailto:a@example.com{long}",
        f"URL:https://example.com/{long}",
        f"DESCRIPTION:line one\\nline\ttwo\x00{long}",
    )
    write(fixture, body=calendar(event))
    [item] = connector(spec_for(tmp_path)).poll("").items
    assert len(item.external_id) == 200 and "\x00" not in item.external_id
    assert item.title.startswith("Mon 09 Nov 14:00 Call evil xxx") and len(item.title) < 330
    assert item.meta["location"].startswith("Room[31m x") and len(item.meta["location"]) <= 200
    assert len(item.meta["organizer"]) <= 200 and len(item.url) <= 500
    assert item.excerpt.startswith("line one\nline\ttwo") and len(item.excerpt) == 500
    assert "\x00" not in item.excerpt


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (calendar(vevent("UID:u1", "DTSTART:20261109T130000Z", "END:VALARM")), "closes nothing"),
        ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:u1\r\nDTSTART:20261109T130000Z\r\nEND:VCALENDAR\r\n", "also closes"),
        ("BEGIN:VCALENDAR\r\nBEGIN:VTODO\r\nEND:VCALENDAR\r\nEND:VTODO\r\n", "closes nothing"),
    ],
)
def test_a_mismatched_end_is_reported(tmp_path: Path, fixture: Path, body: str, problem: str) -> None:
    write(fixture, body=body)
    assert problem in "; ".join(connector(spec_for(tmp_path)).poll("").problems)


def test_a_component_never_closed_is_reported(tmp_path: Path, fixture: Path) -> None:
    write(fixture, body="BEGIN:VCALENDAR\r\nBEGIN:VTODO\r\nEND:VCALENDAR\r\nBEGIN:VEVENT\r\n")
    assert "'VEVENT' is never closed" in "; ".join(connector(spec_for(tmp_path)).poll("").problems)


def test_deep_nesting_fails_fast(tmp_path: Path, fixture: Path) -> None:
    deep = "BEGIN:VCALENDAR\r\n" + "BEGIN:X\r\n" * 200_000 + "END:Y\r\n" * 200_000 + "END:VCALENDAR\r\n"
    write(fixture, body=deep)
    started = time.monotonic()
    with pytest.raises(ConnectorError, match="nests components more than 16 deep"):
        connector(spec_for(tmp_path)).poll("")
    assert time.monotonic() - started < 10


def test_many_bad_events_keep_a_capped_problem_list(tmp_path: Path, fixture: Path) -> None:
    bad = [vevent(f"UID:b{index}", "DTSTART:never") for index in range(500)]
    write(fixture, body=calendar(*bad, "END:VTODO\r\n" * 500))
    problems = connector(spec_for(tmp_path)).poll("").problems
    assert len(problems) == 21 and problems[-1] == "and 980 more problems"
    assert "closes nothing" in problems[0]


def test_one_unreadable_event_doesnt_hide_the_others(tmp_path: Path, fixture: Path) -> None:
    bad = [
        vevent("SUMMARY:no uid", "DTSTART:20261109T130000Z"),
        vevent("UID:b1", "SUMMARY:no start"),
        vevent("UID:b2", "DTSTART:tomorrow"),
        vevent("UID:b3", "DTSTART;VALUE=DATE:20261340"),
        vevent("UID:b4", "DTSTART:20261109T130000Z", "DURATION:soon"),
    ]
    write(fixture, body=calendar(vevent("UID:ok", "DTSTART:20261109T130000Z", "SUMMARY:Fine"), *bad))
    poll = connector(spec_for(tmp_path)).poll("")
    assert [item.external_id for item in poll.items] == ["ok"]
    assert len(poll.problems) == 5 and "b2" in poll.problems[2] and "DURATION" in poll.problems[4]
    spec = spec_for(tmp_path)
    ledger = Ledger(tmp_path / "s.db")
    poll_sources(ledger, [spec], {spec.name: connector(spec)}, 300)
    assert ledger.source(spec.name).failures == 1 and len(ledger.items()) == 1


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<html>Sign in</html>", "didn't return a calendar"),
        ("", "didn't return a calendar"),
        ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:u1\r\n", "cut short"),
    ],
)
def test_something_that_isnt_a_whole_calendar_fails_the_poll(
    tmp_path: Path, fixture: Path, body: str, message: str
) -> None:
    write(fixture, body=body)
    with pytest.raises(ConnectorError, match=message):
        connector(spec_for(tmp_path)).poll("")


@pytest.mark.parametrize(
    ("exit_code", "stderr", "cause"),
    [
        (22, "curl: (22) The requested URL returned error: 404", "the server answered HTTP 404"),
        (6, f"curl: (6) Could not resolve host: {URL}", "its host couldn't be resolved"),
        (7, f"curl: (7) Failed to connect to {URL}", "its server couldn't be reached"),
        (60, "curl: (60) SSL certificate problem", "its TLS certificate isn't trusted"),
        (99, f"curl: (99) something about {URL}", "curl exited 99"),
    ],
)
def test_a_failed_fetch_names_the_cause_without_the_url(
    tmp_path: Path, fixture: Path, exit_code: int, stderr: str, cause: str
) -> None:
    write(fixture, exit=exit_code, stderr=stderr)
    with pytest.raises(ConnectorError) as raised:
        connector(spec_for(tmp_path)).poll("")
    assert str(raised.value) == f"fetching https://calendar.example.com/… failed: {cause}"
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_the_secret_url_never_reaches_the_ledger(tmp_path: Path, fixture: Path) -> None:
    write(fixture, exit=6, stderr=f"curl: (6) Could not resolve host: {URL}")
    spec = spec_for(tmp_path)
    ledger = Ledger(tmp_path / "s.db")
    poll_sources(ledger, [spec], {spec.name: connector(spec)}, 300)
    state = ledger.source(spec.name)
    assert state.failures == 1 and "calendar.example.com" in state.last_error
    assert SECRET not in (tmp_path / "s.db").read_bytes().decode("utf-8", "replace")
    assert "pa55" not in state.last_error


def test_an_https_feed_is_never_fetched_or_redirected_over_http(tmp_path: Path, fixture: Path) -> None:
    write(fixture, proto="=https")
    assert connector(spec_for(tmp_path)).poll("").items
    plain = "http://calendar.example.com/feed.ics"
    write(fixture, url=plain, proto="=http,https")
    assert connector(spec_for(tmp_path, url=plain)).poll("").items


def test_an_oversized_body_is_refused(tmp_path: Path, fixture: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(fixture)
    monkeypatch.setattr(ics, "MAX_BYTES", 100)
    with pytest.raises(ConnectorError, match="over 32 MB"):
        connector(spec_for(tmp_path)).poll("")


def test_a_missing_curl_is_named(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    with pytest.raises(ConnectorError, match="could not run"):
        connector(spec_for(tmp_path, curl=str(tmp_path / "nope"))).poll("")


def test_an_event_leaving_the_window_closes_nothing(tmp_path: Path, fixture: Path) -> None:
    write(fixture)
    spec = spec_for(tmp_path)
    ledger, source = Ledger(tmp_path / "s.db"), connector(spec)
    assert source.confirm("dentist-1@example.com") is Upstream.UNKNOWN
    poll_sources(ledger, [spec], {spec.name: source}, 300)
    assert len(ledger.items()) == 7
    write(fixture, body=calendar())
    poll_sources(ledger, [spec], {spec.name: connector(spec, TUESDAY)}, 300)
    assert all(item.missing_since is None for item in ledger.items())


def test_ics_is_informational_and_can_never_be_trusted() -> None:
    [spec] = parse_specs({"c": {"type": "ics", "url": URL}})
    assert not spec.track
    with pytest.raises(ConnectorConfigError, match="informational"):
        parse_specs({"c": {"type": "ics", "url": URL, "track": True}})
    with pytest.raises(ConnectorConfigError, match="other people's words"):
        parse_specs({"c": {"type": "ics", "url": URL, "trusted": True}})


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"url": "ftp://calendar.example.com/x.ics"}, "url must be"),
        ({"url": "--upload-file=/etc/hosts"}, "url must be"),
        ({"url": 'https://calendar.example.com/"x'}, "url must be"),
        ({"url": "https://calendar.example.com/a b"}, "url must be"),
        ({"url": "https:///nohost"}, "url must be"),
        ({"url": "https://calendar.example.com/a\\b"}, "url must be"),
        ({"url": "https://calendar.example.com/a\nb"}, "url must be"),
        ({"url": "https://calendar.example.com/a\x00b"}, "url must be"),
        ({"url": f"webcal://calendar.example.com/{SECRET}.ics"}, "webcal"),
        ({"days": 0}, "days"),
        ({"days": 31}, "days"),
        ({"days": True}, "days"),
        ({"timezone": "Nope/Zone"}, "timezone"),
        ({"timezone": 1}, "timezone"),
        ({"curl": ""}, "curl"),
        ({"curl": ["ssh", 1]}, "curl"),
        ({"timeout": 0}, "timeout"),
        ({"env": "X"}, "env"),
    ],
)
def test_bad_settings_are_refused_without_echoing_the_url(extra: dict[str, object], message: str) -> None:
    with pytest.raises(ConnectorConfigError, match=message) as raised:
        parse_specs({"c": {"type": "ics", "url": URL, **extra}})
    assert SECRET not in str(raised.value)


def test_a_url_is_required() -> None:
    with pytest.raises(ConnectorConfigError, match="url must be"):
        parse_specs({"c": {"type": "ics"}})


class _Calendar(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.endswith(f"/{SECRET}.ics"):
            body = calendar(vevent("UID:u1", "DTSTART:20261109T130000Z", "SUMMARY:Served")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/calendar")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Calendar)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs curl")
def test_real_curl_reads_a_local_feed_and_hides_a_failing_one(server: str) -> None:
    def real(url: str) -> ics.IcsConnector:
        spec = parse_specs({"c": {"type": "ics", "url": url, "timezone": "Europe/Paris", "timeout": 20}})[0]
        return connector(spec)

    [item] = real(f"{server}/private/{SECRET}.ics").poll("").items
    assert item.title == "Mon 09 Nov 14:00 Served"
    with pytest.raises(ConnectorError) as raised:
        real(f"{server}/private/{SECRET}-old.ics?key={SECRET}").poll("")
    assert str(raised.value) == "fetching http://127.0.0.1/… failed: the server answered HTTP 404"
