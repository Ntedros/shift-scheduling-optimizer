"""Calendar files (.ics) so staff can add their shifts to Google, Apple or Outlook calendars.

Follows RFC 5545: CRLF line endings, lines folded at 75 bytes, escaped text,
a stable UID per shift (re-importing updates events instead of duplicating them),
and Winnipeg time with a VTIMEZONE block so Outlook reads it correctly too.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from datetime import datetime, timedelta, timezone

from roster import QH, Problem, assignments_by_person

TZID = "America/Winnipeg"
VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    f"TZID:{TZID}",
    "BEGIN:STANDARD",
    "DTSTART:19701101T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0600",
    "TZNAME:CST",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:19700308T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
    "TZOFFSETFROM:-0600",
    "TZOFFSETTO:-0500",
    "TZNAME:CDT",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
]


def escape(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def fold(line: str) -> str:
    """Split lines longer than 75 bytes, continuing with a space, without breaking a UTF-8 character."""
    out, current = [], ""
    for ch in line:
        limit = 75 if not out else 74
        if len((current + ch).encode("utf-8")) > limit:
            out.append(current)
            current = ch
        else:
            current += ch
    out.append(current)
    return "\r\n ".join(out)


def safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "staff"


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%S")


def person_ics(problem: Problem, schedule: dict, name: str, now: datetime | None = None) -> str:
    """Every shift for one person as a calendar file."""
    if name not in problem.staff_by_name():
        raise ValueError(f"{name} is not on the team")
    now = now or datetime.now(timezone.utc)
    period_start = datetime.combine(problem.start, datetime.min.time())
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Naod Tedros//24-7 Staff Scheduler//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{escape('Shifts: ' + name)}",
        f"X-WR-TIMEZONE:{TZID}",
        *VTIMEZONE,
    ]
    for s in assignments_by_person(problem, schedule)[name]:
        start = period_start + timedelta(minutes=s.start * 60 // QH)
        end = period_start + timedelta(minutes=s.end * 60 // QH)  # overnight shifts end the next day
        uid = hashlib.sha1(f"{s.id}|{name}".encode()).hexdigest()[:20]
        notes = [f"{s.hours:g} hour shift at {s.home}."]
        if s.holiday:
            notes.append(f"Stat holiday ({problem.holidays.get(s.date, 'general holiday')}): paid at 1.5x.")
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}@247-scheduler",
            f"DTSTAMP:{now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART;TZID={TZID}:{_stamp(start)}",
            f"DTEND;TZID={TZID}:{_stamp(end)}",
            f"SUMMARY:{escape(f'{s.name} shift, {s.home}')}",
            f"LOCATION:{escape(s.home)}",
            f"DESCRIPTION:{escape(' '.join(notes))}",
            "STATUS:CONFIRMED",
            "TRANSP:OPAQUE",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(line) for line in lines) + "\r\n"


def all_staff_zip(problem: Problem, schedule: dict) -> bytes:
    """A zip with one calendar file per person who has shifts."""
    buf = io.BytesIO()
    worked = assignments_by_person(problem, schedule)
    used = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in problem.staff:
            if not worked[p.name]:
                continue
            fname = safe_filename(p.name)
            while fname in used:
                fname += "_"
            used.add(fname)
            z.writestr(f"shifts_{fname}.ics", person_ics(problem, schedule, p.name))
    return buf.getvalue()
