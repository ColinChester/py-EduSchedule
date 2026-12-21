from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from eduschedule.cli.main import app
from eduschedule.domain.employee import Employee
from eduschedule.domain.schedule import Schedule
from eduschedule.domain.unavailability import Unavailability
from eduschedule.domain.scheduler import (
    SchedulingError,
    Slot,
    build_slots,
    coverage_slots,
    cpsat_available,
    plan_schedule,
    subtract_intervals,
)
from eduschedule.export import to_csv, to_ics

needs_cpsat = pytest.mark.skipif(not cpsat_available(), reason="ortools not installed")
HOUR = timedelta(hours=1)


def _emp(emp_id: int, **kwargs) -> Employee:
    base = dict(name=f"E{emp_id}", email=f"e{emp_id}@example.com", role="staff", maxHours=40)
    base.update(kwargs)
    return Employee(id=emp_id, **base)


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _cover(plan: list[Schedule]) -> list[tuple[int, datetime, datetime]]:
    return [(s.employeeId, s.startUTC, s.endUTC) for s in plan]


# --- weekly hour limits ----------------------------------------------------- #


@pytest.mark.parametrize("solver", ["greedy", pytest.param("cpsat", marks=needs_cpsat)])
def test_max_hours_resets_each_week(solver):
    # Sunday 11 Jan and Monday 12 Jan 2026 are in different ISO weeks.
    sunday = build_slots(_utc(2026, 1, 11, 9), _utc(2026, 1, 11, 11))
    monday = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 11))
    plan = plan_schedule(sunday + monday, [_emp(1, maxHours=2)], solver=solver)
    assert sum((s.endUTC - s.startUTC for s in plan), timedelta()) == 4 * HOUR


@pytest.mark.parametrize("solver", ["greedy", pytest.param("cpsat", marks=needs_cpsat)])
def test_max_hours_is_enforced_within_a_week(solver):
    slots = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 11)) + build_slots(
        _utc(2026, 1, 13, 9), _utc(2026, 1, 13, 11)
    )
    with pytest.raises(SchedulingError):
        plan_schedule(slots, [_emp(1, maxHours=3)], solver=solver)


@pytest.mark.parametrize("solver", ["greedy", pytest.param("cpsat", marks=needs_cpsat)])
def test_saved_shifts_in_the_same_week_count_toward_the_limit(solver):
    saved = Schedule(id=1, employeeId=1, startUTC=_utc(2026, 1, 12, 9), endUTC=_utc(2026, 1, 12, 12))
    slots = build_slots(_utc(2026, 1, 14, 9), _utc(2026, 1, 14, 11))
    employees = [_emp(1, maxHours=4, schedules=[saved]), _emp(2, maxHours=4)]
    plan = plan_schedule(slots, employees, solver=solver)
    hours_for_1 = sum(((s.endUTC - s.startUTC) for s in plan if s.employeeId == 1), timedelta())
    assert hours_for_1 <= HOUR


def test_week_boundaries_follow_the_local_time_zone():
    # 01:00 UTC Monday is still Sunday evening in New York, so both slots land
    # in the same New York week and the 1-hour limit blocks the second one.
    slots = [Slot(_utc(2026, 1, 11, 20), _utc(2026, 1, 11, 21)), Slot(_utc(2026, 1, 12, 1), _utc(2026, 1, 12, 2))]
    with pytest.raises(SchedulingError):
        plan_schedule(slots, [_emp(1, maxHours=1)], solver="greedy", week_tz="America/New_York")
    plan = plan_schedule(slots, [_emp(1, maxHours=1)], solver="greedy", week_tz="UTC")
    assert len(plan) == 2


@pytest.mark.parametrize("solver", ["greedy", pytest.param("cpsat", marks=needs_cpsat)])
def test_saved_shift_crossing_midnight_sunday_counts_in_both_weeks(solver):
    # Sunday 23:00 to Monday 01:00 UTC: one hour in each ISO week.
    saved = Schedule(id=1, employeeId=1, startUTC=_utc(2026, 1, 11, 23), endUTC=_utc(2026, 1, 12, 1))
    monday = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 11))
    with pytest.raises(SchedulingError):
        plan_schedule(monday, [_emp(1, maxHours=2, schedules=[saved])], solver=solver)
    plan = plan_schedule(monday[:1], [_emp(1, maxHours=2, schedules=[saved])], solver=solver)
    assert len(plan) == 1


@needs_cpsat
def test_cpsat_rounds_partial_minutes_against_the_limit():
    # Two slots of 30m30s use 61 minutes, more than a 1-hour limit.
    slots = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 10, 1), timedelta(minutes=30, seconds=30))
    with pytest.raises(SchedulingError):
        plan_schedule(slots, [_emp(1, maxHours=1)], solver="cpsat")


def test_subtract_intervals_keeps_uncovered_parts_of_a_slot():
    slots = [Slot(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 11))]
    left = subtract_intervals(slots, [(_utc(2026, 1, 12, 9, 30), _utc(2026, 1, 12, 10))])
    assert left == [Slot(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 9, 30)), Slot(_utc(2026, 1, 12, 10), _utc(2026, 1, 12, 11))]


# --- the CP-SAT solver ---------------------------------------------------- #


@needs_cpsat
def test_cpsat_finds_a_schedule_the_greedy_solver_misses():
    # 09-10 either employee can work; 10-11 only employee 1 is free, and
    # employee 1 may work one hour. Greedy gives 09-10 to employee 1 and runs out.
    unavailable = Unavailability(
        id=1, employeeId=2, startUTC=_utc(2026, 1, 12, 10), endUTC=_utc(2026, 1, 12, 11)
    )
    employees = [_emp(1, maxHours=1), _emp(2, maxHours=1, unavailabilities=[unavailable])]
    slots = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 11))

    with pytest.raises(SchedulingError):
        plan_schedule(slots, employees, solver="greedy")
    plan = plan_schedule(slots, employees, solver="cpsat")
    assert _cover(plan) == [
        (2, _utc(2026, 1, 12, 9), _utc(2026, 1, 12, 10)),
        (1, _utc(2026, 1, 12, 10), _utc(2026, 1, 12, 11)),
    ]


@needs_cpsat
def test_cpsat_balances_hours_in_unbroken_shifts():
    slots = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 17))
    plan = plan_schedule(slots, [_emp(1), _emp(2)], solver="cpsat")
    # Two 4-hour shifts rather than eight alternating 1-hour shifts.
    assert len(plan) == 2
    assert all(s.endUTC - s.startUTC == 4 * HOUR for s in plan)


@needs_cpsat
def test_cpsat_reports_when_no_schedule_exists():
    slots = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 17))
    with pytest.raises(SchedulingError, match="No schedule"):
        plan_schedule(slots, [_emp(1, maxHours=3), _emp(2, maxHours=3)], solver="cpsat")


def test_inactive_employees_are_never_scheduled():
    slots = build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 11))
    plan = plan_schedule(slots, [_emp(1, active=False), _emp(2)], solver="auto")
    assert {s.employeeId for s in plan} == {2}


def test_unknown_solver_is_rejected():
    with pytest.raises(ValueError):
        plan_schedule(build_slots(_utc(2026, 1, 12, 9), _utc(2026, 1, 12, 10)), [_emp(1)], solver="magic")


# --- coverage slots ------------------------------------------------------- #


def test_coverage_slots_cover_opening_hours_on_chosen_days():
    slots = coverage_slots(
        date(2026, 1, 9), date(2026, 1, 12), open_time=time(9), close_time=time(12), weekdays=range(5), tz="UTC"
    )
    # Friday 9th and Monday 12th only, three one-hour slots each.
    assert len(slots) == 6
    assert {s.start.date() for s in slots} == {date(2026, 1, 9), date(2026, 1, 12)}


def test_coverage_slots_handle_daylight_saving():
    # US clocks spring forward on 8 March 2026; 09:00 New York is 14:00 UTC
    # before and 13:00 UTC after.
    slots = coverage_slots(
        date(2026, 3, 6), date(2026, 3, 9), open_time=time(9), close_time=time(10),
        weekdays=range(7), tz="America/New_York",
    )
    starts = {s.start.date(): s.start.hour for s in slots}
    assert starts[date(2026, 3, 6)] == 14
    assert starts[date(2026, 3, 9)] == 13


# --- export --------------------------------------------------------------- #


def test_csv_and_ics_export():
    emp = _emp(7, name="Dana, Jr.", role="tutor")
    shift = Schedule(id=1, employeeId=7, startUTC=_utc(2026, 1, 12, 14), endUTC=_utc(2026, 1, 12, 18))

    csv_text = to_csv([shift], {7: emp}, "America/New_York")
    assert csv_text.splitlines()[1] == '7,"Dana, Jr.",e7@example.com,tutor,2026-01-12 09:00,2026-01-12 13:00,4'

    ics = to_ics([shift], {7: emp}, now=_utc(2026, 1, 1))
    assert ics.startswith("BEGIN:VCALENDAR\r\n") and ics.endswith("END:VCALENDAR\r\n")
    assert "DTSTART:20260112T140000Z\r\n" in ics
    assert "SUMMARY:Shift: Dana\\, Jr.\r\n" in ics
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))


# --- CLI ------------------------------------------------------------------ #


def test_cli_generate_view_and_export(cliEnv, tmp_path):
    runner = CliRunner()
    role = f"desk-{uuid4().hex[:6]}"  # keeps these employees apart from other tests' data
    for name in ("Ana", "Ben"):
        res = runner.invoke(
            app,
            ["add-employee", "--name", name, "--email", f"{name}-{role}@example.com", "--role", role, "--max-hours", "10"],
            env=cliEnv,
        )
        assert res.exit_code == 0, res.output

    window = ["--start", "2030-03-04", "--end", "2030-03-05", "--open", "10:00", "--close", "14:00", "-z", "UTC"]

    dry = runner.invoke(app, ["generate", *window, "--role", role, "--dry-run"], env=cliEnv)
    assert dry.exit_code == 0, dry.output
    assert "nothing was saved" in dry.output
    view = runner.invoke(app, ["view", "--start", "2030-03-04", "--end", "2030-03-05", "-z", "UTC"], env=cliEnv)
    assert "No shifts saved" in view.output

    res = runner.invoke(app, ["generate", *window, "--role", role, "--solver", "greedy"], env=cliEnv)
    assert res.exit_code == 0, res.output
    assert "Saved" in res.output

    again = runner.invoke(app, ["generate", *window, "--role", role], env=cliEnv)
    assert "already have a saved shift" in again.output

    view = runner.invoke(app, ["view", "--start", "2030-03-04", "--end", "2030-03-05", "-z", "UTC"], env=cliEnv)
    assert view.exit_code == 0, view.output
    assert "Ana" in view.output and "Ben" in view.output

    out = tmp_path / "week.csv"
    res = runner.invoke(app, ["export", "--start", "2030-03-04", "--end", "2030-03-05", "-z", "UTC", "-o", str(out)], env=cliEnv)
    assert res.exit_code == 0, res.output
    rows = out.read_text().splitlines()[1:]
    hours = sum(float(r.rsplit(",", 1)[1]) for r in rows)
    assert hours == 8  # two days of 10:00-14:00

    ics = tmp_path / "week.ics"
    res = runner.invoke(app, ["export", "--start", "2030-03-04", "--end", "2030-03-05", "-o", str(ics)], env=cliEnv)
    assert res.exit_code == 0, res.output
    assert ics.read_text().count("BEGIN:VEVENT") == len(rows)

    redo = runner.invoke(app, ["generate", *window, "--role", role, "--replace"], env=cliEnv)
    assert redo.exit_code == 0, redo.output
    assert "Removed" in redo.output


def test_cli_replace_keeps_shifts_outside_the_hours_being_scheduled(cliEnv):
    runner = CliRunner()
    role = f"lab-{uuid4().hex[:6]}"
    res = runner.invoke(
        app, ["add-employee", "--name", "Lee", "--email", f"lee-{role}@example.com", "--role", role, "--max-hours", "40"],
        env=cliEnv,
    )
    assert res.exit_code == 0, res.output
    # Saturday shift, then a weekday run over two weeks with --replace.
    sat = ["--start", "2031-03-08", "--end", "2031-03-08", "--days", "sat", "--open", "10:00", "--close", "12:00", "-z", "UTC"]
    assert runner.invoke(app, ["generate", *sat, "--role", role], env=cliEnv).exit_code == 0
    weekdays = ["--start", "2031-03-03", "--end", "2031-03-14", "--open", "10:00", "--close", "11:00", "-z", "UTC"]
    res = runner.invoke(app, ["generate", *weekdays, "--role", role, "--replace"], env=cliEnv)
    assert res.exit_code == 0, res.output
    view = runner.invoke(app, ["view", "--start", "2031-03-08", "--end", "2031-03-08", "-z", "UTC"], env=cliEnv)
    assert "Sat 2031-03-08" in view.output


def test_cli_generate_fills_the_uncovered_part_of_a_slot(cliEnv, tmp_path):
    runner = CliRunner()
    role = f"gap-{uuid4().hex[:6]}"
    res = runner.invoke(
        app, ["add-employee", "--name", "Mo", "--email", f"mo-{role}@example.com", "--role", role, "--max-hours", "40"],
        env=cliEnv,
    )
    assert res.exit_code == 0, res.output
    base = ["--start", "2032-03-01", "--end", "2032-03-01", "-z", "UTC", "--role", role, "--close", "11:00"]
    assert runner.invoke(app, ["generate", *base, "--open", "09:30"], env=cliEnv).exit_code == 0
    res = runner.invoke(app, ["generate", *base, "--open", "09:00"], env=cliEnv)
    assert res.exit_code == 0, res.output
    out = tmp_path / "day.csv"
    runner.invoke(app, ["export", "--start", "2032-03-01", "--end", "2032-03-01", "-z", "UTC", "-o", str(out)], env=cliEnv)
    hours = sum(float(r.rsplit(",", 1)[1]) for r in out.read_text().splitlines()[1:])
    assert hours == 2  # 09:00-09:30 added to the saved 09:30-11:00


def test_cli_generate_explains_bad_input(cliEnv):
    runner = CliRunner()
    res = runner.invoke(app, ["generate", "--start", "2030-13-01", "--end", "2030-03-05"], env=cliEnv)
    assert res.exit_code != 0 and "not a date" in res.output
    res = runner.invoke(app, ["generate", "--start", "2030-03-04", "--end", "2030-03-05", "--days", "funday"], env=cliEnv)
    assert res.exit_code != 0 and "not a list of days" in res.output
