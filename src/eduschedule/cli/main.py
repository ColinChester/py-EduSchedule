import csv
import os
import subprocess
import sys
from pathlib import Path
from sqlalchemy import select
import typer
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from eduschedule.adapters.sql.engine import session_scope
from eduschedule.adapters.sql.mappers import localToUTC
from eduschedule.adapters.sql.repositories.employees import EmployeeRepo
from eduschedule.adapters.sql.models.employee import Employee
from eduschedule.adapters.sql.repositories.unavailabilities import UnavailabilityRepo
from eduschedule.adapters.sql.repositories.schedules import ScheduleRepo
from eduschedule.domain.scheduler import SOLVERS, SchedulingError, coverage_slots, plan_schedule, subtract_intervals, week_key
from eduschedule import export as exporters

app = typer.Typer(help="EduSchedule CLI")

@app.command("db-init", help="Create or upgrade the database (uses DATABASE_URL, default ./eduschedule.db).")
def dbInit():
    # Find alembic.ini in the current folder or in the project checkout, so the
    # command works from any folder after `pip install -e .`.
    candidates = [Path.cwd() / "alembic.ini", Path(__file__).resolve().parents[3] / "alembic.ini"]
    ini = next((c for c in candidates if c.is_file()), None)
    if ini is None:
        _fail("Could not find alembic.ini. Run this from the project folder.")
    result = subprocess.run([sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"])
    if result.returncode != 0:
        typer.echo(
            "Alembic failed. Run 'alembic current/heads' to verify if DB schema is updated.",
            err=True,
        )
        sys.exit(result.returncode)
    typer.echo("Database migrated to head.")


@app.command(
    "add-employee",
    help="Enter first and last names as one argument with no spaces. Role and max_hours default to None and 20 respectively.",
)
def addEmployee(
    name: str = typer.Option(..., help="Full name, e.g. JohnDoe"),
    email: str = typer.Option(..., help="Email"),
    role: str | None = typer.Option(None, "--role", "-r", help="Role"),
    maxHours: int = typer.Option(20, "--max-hours", "-m", min=0, help="Max working hours/week"),
):
    if role is None or not role.strip():
        typer.secho("No role specified, will default to None.", fg="yellow")
        role = None

    with session_scope() as s:
        emp = EmployeeRepo(s).create(name=name, email=email, roleName=role, maxHours=maxHours)
        if emp.role is None:
            typer.echo(f"Created employee {emp.name}, ID: {emp.id}, email: {emp.email}, role: None")
        else:
            typer.echo(f"Created employee {emp.name}, ID: {emp.id}, email: {emp.email}, role: {emp.role}")

@app.command("add-unavailability")
def addUnavailability(
    employeeId: int = typer.Option(..., "--employee-id", "--employeeid", help="Employee ID (as it appears in the database)"),
    startTime: str = typer.Option(..., "--start-time", "--starttime", help="Unavailability start time, e.g. '2025-08-27 09:00'"),
    endTime: str = typer.Option(..., "--end-time", "--endtime", help="Unavailability end time"),
    timeZone: str = typer.Option("America/New_York", "--time-zone", "-z", help="Local timezone"),
    note: str | None = typer.Option(None, "--note", "-n", help="Note regarding unavailability (time off, sick, etc.)"),
    allowOverlap: bool = typer.Option(False, "--allow-overlap", "-o", help="prevents overlapping with existing availabilities (True/False)")
):
    with session_scope() as s:
        emp = s.scalar(select(Employee).where(Employee.id == employeeId))
        if not emp:
            _fail(f"Employee not found at employee ID: {employeeId}")
        
        startUTC = localToUTC(_parseLocalTime(startTime), timeZone)
        endUTC = localToUTC(_parseLocalTime(endTime), timeZone)
        
        unv = UnavailabilityRepo(s).create(employeeId=emp.id, startTime=startUTC, endTime=endUTC, note=note, checkOverlap=not allowOverlap)
        typer.echo(f'Created unavailability [{startTime} -> {endTime} tz: {timeZone}] (id: {unv.id}) for employee {emp.name} (id: {emp.id})')

@app.command("list-employees")
def listEmployees():
    with session_scope() as s:
        emps = EmployeeRepo(s).list()
        for e in emps:
            typer.echo(
                f"{e.id}\t{e.name}\t{e.email}\trole: {e.role}\tmax hours: {e.maxHours}"
            )

@app.command("list-unavailabilities")
def listUnavailabilities(
    employeeId: int = typer.Option(..., "--employee-id", help="Employee ID (as it appears in the database)"),
    timeZone: str = typer.Option("America/New_York", "--time-zone", "-z", help="Local timezone"),
    startTime: str | None = typer.Option(None, "--start-time", "-st", help="Start of search range"),
    endTime: str | None = typer.Option(None, "--end-time", "-et", help="End of search range"),
):
    with session_scope() as s:
        emp = s.scalar(select(Employee).where(Employee.id == employeeId))
        if not emp:
            _fail(f"Employee not found at employee id: {employeeId}")
        if startTime and endTime:
            startUTC = localToUTC(_parseLocalTime(startTime), timeZone)
            endUTC = localToUTC(_parseLocalTime(endTime), timeZone)
            unvs = UnavailabilityRepo(s).listUnavailabilitiesBetween(employeeId, startUTC, endUTC)
        elif startTime or endTime:
            _fail("Specify both start and end times")
        else:
            unvs = UnavailabilityRepo(s).viewUnavailabilities(employeeId)
        if not unvs:
            typer.echo("No unavailabilities found")
            return
        tz = ZoneInfo(timeZone)
        for i in unvs:
            startLocal = i.startUTC.astimezone(tz).strftime("%Y-%m-%d %H:%M")
            endLocal = i.endUTC.astimezone(tz).strftime("%Y-%m-%d %H:%M")
            typer.echo(f'{i.id}\t{startLocal} -> {endLocal}\tnote: {i.note}')

@app.command("parse-roles")
def parseRoles(
    csv_path: Path = typer.Argument(..., exists=True, readable=True, resolve_path=True)
):
    """Parse a CSV file mapping roles to employee names."""
    with csv_path.open(newline="") as f:
        reader = csv.reader(f)
        roles: dict[str, list[str]] = {}
        for row in reader:
            if not row:
                continue
            role, *names = row
            role = role.strip()
            if role.lower() == "role":
                continue
            cleaned = [n.strip() for n in names if n.strip()]
            roles.setdefault(role, []).extend(cleaned)
        for role, names in roles.items():
            typer.echo(f"{role}: {', '.join(names)}")



@app.command("import-employees", help="Import employees from a CSV file")
def importEmployees(
    csv_file: Path = typer.Argument(
        ..., exists=True, file_okay=True, dir_okay=False, readable=True, resolve_path=True, help="CSV file path"
    )
):
    """Read employees from *csv_file* and add them to the database."""
    with csv_file.open(newline="") as fh, session_scope() as s:
        reader = csv.DictReader(fh)
        repo = EmployeeRepo(s)
        added = 0
        for row in reader:
            name = row.get("name")
            email = row.get("email")
            if not name or not email:
                continue
            role = row.get("role") or None
            max_hours_raw = row.get("max_hours") or row.get("maxHours")
            try:
                max_hours = int(max_hours_raw) if max_hours_raw else 20
            except ValueError:
                max_hours = 20
            repo.create(name=name, email=email, roleName=role, maxHours=max_hours)
            added += 1
    typer.echo(f"Imported {added} employees from {csv_file}")

@app.command("diagnostic")
def statsForNerds():
    from eduschedule.config import DATABASE_URL

    typer.echo(
        f'Package importable, Database URL: {os.getenv("DATABASE_URL", DATABASE_URL)}'
    )

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


@app.command("generate", help="Generate shifts that cover opening hours from START to END (both dates included).")
def generate(
    start: str = typer.Option(..., "--start", help="First day, e.g. 2026-01-05"),
    end: str = typer.Option(..., "--end", help="Last day, e.g. 2026-01-09"),
    openAt: str = typer.Option("09:00", "--open", help="Daily opening time (local)"),
    closeAt: str = typer.Option("17:00", "--close", help="Daily closing time (local)"),
    days: str = typer.Option("mon-fri", "--days", help="Days to cover: a range (mon-fri) or a list (mon,wed,sat)"),
    slotMinutes: int = typer.Option(60, "--slot-minutes", min=15, help="Shortest unit of work in minutes"),
    timeZone: str = typer.Option("America/New_York", "--time-zone", "-z", help="Local timezone"),
    solver: str = typer.Option("auto", "--solver", help="auto, greedy or cpsat (cpsat needs eduschedule[solver])"),
    role: str | None = typer.Option(None, "--role", "-r", help="Only schedule employees with this role"),
    replace: bool = typer.Option(False, "--replace", help="Delete saved shifts in the window first"),
    dryRun: bool = typer.Option(False, "--dry-run", help="Show the schedule without saving it"),
    timeLimit: float = typer.Option(10.0, "--time-limit", min=1, help="Seconds the cpsat solver may search"),
):
    if solver not in SOLVERS:
        _fail(f"--solver must be one of: {', '.join(SOLVERS)}")
    firstDay, lastDay = _parseDate(start), _parseDate(end)
    try:
        slots = coverage_slots(
            firstDay,
            lastDay,
            open_time=_parseClock(openAt),
            close_time=_parseClock(closeAt),
            weekdays=_parseDays(days),
            tz=timeZone,
            slot_duration=timedelta(minutes=slotMinutes),
        )
    except ValueError as exc:
        _fail(str(exc))
    if not slots:
        _fail("No opening hours fall in that window. Check --start, --end and --days.")

    windowStart, windowEnd = slots[0].start, slots[-1].end
    with session_scope() as s:
        schedRepo = ScheduleRepo(s)
        if replace:
            # Only clear shifts that touch the hours being scheduled, so shifts on
            # other days or outside opening hours are kept.
            removed = schedRepo.deleteOverlapping(_mergeSlots(slots))
            if removed:
                typer.echo(f"Removed {removed} saved shift(s) in the opening hours being scheduled.")

        employees = EmployeeRepo(s).listWithDetails()
        if role:
            employees = [e for e in employees if e.role == role]
        if not employees:
            _fail("No active employees to schedule" + (f" with role '{role}'." if role else "."))

        saved = schedRepo.between(windowStart, windowEnd)
        # Plan only the time no saved shift already covers, including the
        # uncovered part of a slot that a saved shift covers only partly.
        open_slots = subtract_intervals(slots, [(sh.startUTC, sh.endUTC) for sh in saved])
        coveredHours = (sum(sl.seconds for sl in slots) - sum(sl.seconds for sl in open_slots)) / 3600
        if coveredHours:
            typer.echo(f"{coveredHours:g} hour(s) already have a saved shift and were skipped. Use --replace to redo them.")
        if not open_slots:
            typer.echo("Nothing left to schedule.")
            return

        try:
            plan = plan_schedule(open_slots, employees, solver=solver, week_tz=timeZone, time_limit_seconds=timeLimit)
        except SchedulingError as exc:
            if dryRun:
                s.rollback()
            _fail(str(exc))

        byId = {e.id: e for e in employees}
        _printShifts(plan, byId, timeZone, title="Planned shifts" if dryRun else "Saved shifts")

        if dryRun:
            s.rollback()
            typer.echo("Dry run: nothing was saved.")
            return
        for sh in plan:
            schedRepo.create(employeeId=sh.employeeId, startTime=sh.startUTC, endTime=sh.endUTC)
    typer.echo(f"Saved {len(plan)} shift(s).")


@app.command("view", help="Show saved shifts from START to END (both dates included).")
def view(
    start: str = typer.Option(..., "--start", help="First day, e.g. 2026-01-05"),
    end: str = typer.Option(..., "--end", help="Last day, e.g. 2026-01-11"),
    employeeId: int | None = typer.Option(None, "--employee-id", help="Only this employee"),
    timeZone: str = typer.Option("America/New_York", "--time-zone", "-z", help="Local timezone"),
):
    rangeStart, rangeEnd = _dayRange(start, end, timeZone)
    with session_scope() as s:
        shifts = ScheduleRepo(s).between(rangeStart, rangeEnd, employeeId)
        byId = {e.id: e for e in EmployeeRepo(s).list()}
    if not shifts:
        typer.echo("No shifts saved in that range.")
        return
    _printShifts(shifts, byId, timeZone, title="Saved shifts")


@app.command("export", help="Export saved shifts from START to END (both dates included) as CSV or iCalendar.")
def exportShifts(
    start: str = typer.Option(..., "--start", help="First day, e.g. 2026-01-05"),
    end: str = typer.Option(..., "--end", help="Last day, e.g. 2026-01-11"),
    output: Path = typer.Option(..., "--output", "-o", dir_okay=False, help="File to write, e.g. week.csv or week.ics"),
    fmt: str | None = typer.Option(None, "--format", "-f", help="csv or ics (defaults to the file extension)"),
    employeeId: int | None = typer.Option(None, "--employee-id", help="Only this employee"),
    timeZone: str = typer.Option("America/New_York", "--time-zone", "-z", help="Local timezone for CSV times"),
):
    fmt = (fmt or output.suffix.lstrip(".")).lower()
    if fmt not in ("csv", "ics"):
        _fail("Choose --format csv or ics, or give the output file a .csv or .ics extension.")
    rangeStart, rangeEnd = _dayRange(start, end, timeZone)
    with session_scope() as s:
        shifts = ScheduleRepo(s).between(rangeStart, rangeEnd, employeeId)
        byId = {e.id: e for e in EmployeeRepo(s).list()}
    if fmt == "csv":
        output.write_text(exporters.to_csv(shifts, byId, timeZone), encoding="utf-8")
    else:
        output.write_bytes(exporters.to_ics(shifts, byId).encode("utf-8"))
    typer.echo(f"Wrote {len(shifts)} shift(s) to {output}")


def _mergeSlots(slots) -> list[tuple[datetime, datetime]]:
    windows: list[tuple[datetime, datetime]] = []
    for sl in slots:
        if windows and windows[-1][1] == sl.start:
            windows[-1] = (windows[-1][0], sl.end)
        else:
            windows.append((sl.start, sl.end))
    return windows


def _printShifts(shifts, employeesById, timeZone: str, *, title: str) -> None:
    from rich.console import Console
    from rich.table import Table

    tz = ZoneInfo(timeZone)
    table = Table(title=title)
    for col in ("Day", "Start", "End", "Employee", "Role"):
        table.add_column(col)
    hours: dict[tuple[int, tuple[int, int]], float] = {}
    for sh in shifts:
        emp = employeesById.get(sh.employeeId)
        startLocal, endLocal = sh.startUTC.astimezone(tz), sh.endUTC.astimezone(tz)
        table.add_row(
            startLocal.strftime("%a %Y-%m-%d"),
            startLocal.strftime("%H:%M"),
            endLocal.strftime("%H:%M"),
            emp.name if emp else str(sh.employeeId),
            (emp.role or "-") if emp else "-",
        )
        key = (sh.employeeId, week_key(sh.startUTC, timeZone))
        hours[key] = hours.get(key, 0.0) + (sh.endUTC - sh.startUTC).total_seconds() / 3600

    totals = Table(title="Hours per week")
    for col in ("Employee", "Week", "Hours", "Weekly limit"):
        totals.add_column(col)
    for (empId, (year, week)), h in sorted(hours.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        emp = employeesById.get(empId)
        totals.add_row(emp.name if emp else str(empId), f"{year}-W{week:02d}", f"{h:g}", str(emp.maxHours) if emp else "-")

    console = Console(width=100)
    console.print(table)
    console.print(totals)


def _parseDate(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        _fail(f"'{value}' is not a date. Use YYYY-MM-DD.")


def _parseClock(value: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError:
        _fail(f"'{value}' is not a time. Use HH:MM, e.g. 09:00.")


def _parseDays(value: str) -> list[int]:
    value = value.strip().lower()
    try:
        if "-" in value and "," not in value:
            first, last = (WEEKDAYS[p.strip()[:3]] for p in value.split("-", 1))
            if last < first:
                return list(range(first, 7)) + list(range(0, last + 1))
            return list(range(first, last + 1))
        return sorted({WEEKDAYS[p.strip()[:3]] for p in value.split(",") if p.strip()})
    except KeyError:
        _fail(f"'{value}' is not a list of days. Use mon-fri or mon,wed,fri.")


def _dayRange(start: str, end: str, timeZone: str) -> tuple[datetime, datetime]:
    """UTC bounds of local days START through END, both included."""
    firstDay, lastDay = _parseDate(start), _parseDate(end)
    if lastDay < firstDay:
        _fail("--end must be on or after --start")
    tz = ZoneInfo(timeZone)
    lo = datetime.combine(firstDay, time(0), tzinfo=tz).astimezone(timezone.utc)
    hi = datetime.combine(lastDay + timedelta(days=1), time(0), tzinfo=tz).astimezone(timezone.utc)
    return lo, hi


def _parseLocalTime(time: str) -> datetime: # Format: YYYY-MM-DD HH:MM or YYYY-MM-DDTHH:MM
    time = time.replace("T", " ")
    dt = datetime.fromisoformat(time)
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        typer.secho('Parsed time without timezone, interpreting as local time', fg="yellow")
    return dt

def _fail(msg: str, code: int = 1):
    typer.secho(msg, fg='red', err=True)
    raise typer.Exit(code)

if __name__ == "__main__":
    app()
