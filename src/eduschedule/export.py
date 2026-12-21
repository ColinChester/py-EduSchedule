"""Write saved shifts to CSV or iCalendar (.ics)."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

from eduschedule.domain.employee import Employee
from eduschedule.domain.schedule import Schedule

CSV_FIELDS = ["employee_id", "name", "email", "role", "start", "end", "hours"]


def to_csv(shifts: Sequence[Schedule], employees: Mapping[int, Employee], tz: str) -> str:
    """One row per shift, with local start and end times."""

    zone = ZoneInfo(tz)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for sh in shifts:
        emp = employees.get(sh.employeeId)
        writer.writerow(
            {
                "employee_id": sh.employeeId,
                "name": emp.name if emp else "",
                "email": emp.email if emp else "",
                "role": (emp.role or "") if emp else "",
                "start": sh.startUTC.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
                "end": sh.endUTC.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
                "hours": f"{(sh.endUTC - sh.startUTC).total_seconds() / 3600:g}",
            }
        )
    return buf.getvalue()


def to_ics(
    shifts: Sequence[Schedule],
    employees: Mapping[int, Employee],
    *,
    calendar_name: str = "EduSchedule",
    now: datetime | None = None,
) -> str:
    """An iCalendar file with one event per shift, times in UTC.

    Calendar apps (Apple Calendar, Google Calendar, Outlook) show the events in
    the viewer's own time zone.
    """

    stamp = _ics_time(now or datetime.now(timezone.utc))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//EduSchedule//EN",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_escape(calendar_name)}",
    ]
    for sh in shifts:
        emp = employees.get(sh.employeeId)
        name = emp.name if emp else f"Employee {sh.employeeId}"
        uid = f"shift-{sh.employeeId}-{_ics_time(sh.startUTC)}-{_ics_time(sh.endUTC)}@eduschedule"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{_ics_time(sh.startUTC)}",
            f"DTEND:{_ics_time(sh.endUTC)}",
            f"SUMMARY:{_escape('Shift: ' + name)}",
        ]
        if emp and emp.role:
            lines.append(f"DESCRIPTION:{_escape('Role: ' + emp.role)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "".join(_fold(line) + "\r\n" for line in lines)


def _ics_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")
    )


def _fold(line: str) -> str:
    """Fold lines longer than 75 octets, as RFC 5545 requires."""

    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts: list[str] = []
    current = b""
    limit = 75
    for ch in line:
        b = ch.encode("utf-8")
        if len(current) + len(b) > limit:
            parts.append(current.decode("utf-8"))
            current = b""
            limit = 74  # continuation lines start with a space
        current += b
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)
