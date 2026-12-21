"""Shift scheduling.

A schedule is built from *slots*: short, back-to-back windows of time that must
each be covered by exactly one employee.  Two solvers are available:

* ``greedy`` walks the slots in order and hands each one to the least-loaded
  employee who is free.  It is fast and has no extra dependencies, but it can
  paint itself into a corner and report failure when a valid schedule exists.
* ``cpsat`` models the whole problem for Google OR-Tools' CP-SAT solver.  It
  either finds a schedule that satisfies every limit (balancing hours and
  preferring longer, unbroken shifts) or proves that none exists.  It needs the
  optional ``ortools`` dependency (``pip install "eduschedule[solver]"``).

``solver="auto"`` uses CP-SAT when OR-Tools is installed and falls back to the
greedy solver otherwise.

Both solvers enforce the same hard rules:

* inactive employees are never scheduled
* unavailabilities and already-saved shifts are busy time
* ``Employee.maxHours`` is a limit *per week* (ISO weeks, Monday to Sunday, in
  the time zone passed as ``week_tz``), and hours already saved that week count
  toward it
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from .employee import Employee
from .schedule import Schedule

SOLVERS = ("auto", "greedy", "cpsat")


class SchedulingError(ValueError):
    """Raised when a schedule cannot be generated for the given constraints."""


@dataclass(frozen=True)
class Slot:
    """A window of time that one employee must cover."""

    start: datetime
    end: datetime

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())


WeekKey = tuple[int, int]


# --------------------------------------------------------------------------- #
# Building slots
# --------------------------------------------------------------------------- #


def build_slots(start: datetime, end: datetime, slot_duration: timedelta = timedelta(hours=1)) -> list[Slot]:
    """Split ``[start, end)`` into consecutive slots of ``slot_duration``.

    The last slot is shortened if the range does not divide evenly.
    """

    if not _is_timezone_aware(start) or not _is_timezone_aware(end):
        raise ValueError("start and end must be timezone-aware datetimes")
    if end <= start:
        raise ValueError("end must be after start")
    if slot_duration <= timedelta(0):
        raise ValueError("slot_duration must be positive")

    slots: list[Slot] = []
    current = start
    while current < end:
        nxt = min(current + slot_duration, end)
        slots.append(Slot(current, nxt))
        current = nxt
    return slots


def coverage_slots(
    first_day: date,
    last_day: date,
    *,
    open_time: time,
    close_time: time,
    weekdays: Iterable[int] = range(5),
    tz: str = "UTC",
    slot_duration: timedelta = timedelta(hours=1),
) -> list[Slot]:
    """Slots for opening hours on the chosen days, returned in UTC.

    ``weekdays`` uses Python's numbering (Monday is 0).  Opening and closing
    times are local to ``tz``, so daylight-saving changes are handled.
    """

    if last_day < first_day:
        raise ValueError("last_day must be on or after first_day")
    if close_time <= open_time:
        raise ValueError("close_time must be after open_time")

    zone = ZoneInfo(tz)
    days = set(weekdays)
    slots: list[Slot] = []
    day = first_day
    while day <= last_day:
        if day.weekday() in days:
            start = datetime.combine(day, open_time, tzinfo=zone).astimezone(timezone.utc)
            end = datetime.combine(day, close_time, tzinfo=zone).astimezone(timezone.utc)
            slots.extend(build_slots(start, end, slot_duration))
        day += timedelta(days=1)
    return slots


def week_key(dt: datetime, tz: str = "UTC") -> WeekKey:
    """ISO (year, week) of ``dt`` as seen in ``tz``."""

    iso = dt.astimezone(ZoneInfo(tz)).isocalendar()
    return (iso[0], iso[1])


# --------------------------------------------------------------------------- #
# Public entry points
# --------------------------------------------------------------------------- #


def generate_schedule(
    start: datetime,
    end: datetime,
    employees: Sequence[Employee],
    *,
    slot_duration: timedelta = timedelta(hours=1),
    solver: str = "greedy",
    week_tz: str = "UTC",
) -> list[Schedule]:
    """Generate shifts covering every moment of ``[start, end)``.

    Kept for callers that schedule one continuous range; :func:`plan_schedule`
    accepts any list of slots, such as opening hours over several days.
    """

    if not employees:
        raise ValueError("At least one employee is required to generate a schedule.")
    if not _is_timezone_aware(start) or not _is_timezone_aware(end):
        raise ValueError("start and end must be timezone-aware datetimes")
    if end <= start:
        raise ValueError("end must be after start")
    if slot_duration <= timedelta(0):
        raise ValueError("slot_duration must be positive")
    return plan_schedule(build_slots(start, end, slot_duration), employees, solver=solver, week_tz=week_tz)


def plan_schedule(
    slots: Sequence[Slot],
    employees: Sequence[Employee],
    *,
    solver: str = "auto",
    week_tz: str = "UTC",
    time_limit_seconds: float = 10.0,
) -> list[Schedule]:
    """Assign one employee to every slot and return merged shifts.

    Consecutive slots given to the same employee are merged into one
    :class:`Schedule` (with ``id`` set to ``None``), sorted by start time.
    """

    if not employees:
        raise ValueError("At least one employee is required to generate a schedule.")
    for emp in employees:
        if emp.id is None:
            raise ValueError("All employees must have an id before scheduling")
    if solver not in SOLVERS:
        raise ValueError(f"solver must be one of {', '.join(SOLVERS)}")
    if not slots:
        return []

    ordered = sorted(slots, key=lambda s: s.start)
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.start < prev.end:
            raise ValueError("slots must not overlap")

    problem = _Problem.build(ordered, employees, week_tz)
    problem.check_every_slot_has_someone()

    if solver == "auto":
        solver = "cpsat" if cpsat_available() else "greedy"
    if solver == "cpsat":
        assignment = _solve_cpsat(problem, time_limit_seconds)
    else:
        assignment = _solve_greedy(problem)
    return problem.to_schedules(assignment)


def cpsat_available() -> bool:
    try:
        import ortools.sat.python.cp_model  # noqa: F401
    except ImportError:
        return False
    return True


# --------------------------------------------------------------------------- #
# Problem setup shared by both solvers
# --------------------------------------------------------------------------- #


@dataclass
class _Problem:
    slots: list[Slot]
    employees: Sequence[Employee]
    week_of_slot: list[WeekKey]
    candidates: list[list[int]]  # employees (by index) who can work each slot
    capacity: dict[tuple[int, WeekKey], int]  # seconds left per employee per week
    existing: list[int]  # seconds already scheduled in the planning weeks

    @classmethod
    def build(cls, slots: list[Slot], employees: Sequence[Employee], week_tz: str) -> "_Problem":
        week_of_slot = [week_key(s.start, week_tz) for s in slots]
        weeks = set(week_of_slot)

        capacity: dict[tuple[int, WeekKey], int] = {}
        existing: list[int] = []
        for idx, emp in enumerate(employees):
            used: dict[WeekKey, int] = defaultdict(int)
            for sch in emp.schedules:
                for wk, secs in _seconds_per_week(sch.startUTC, sch.endUTC, week_tz).items():
                    used[wk] += secs
            for wk in weeks:
                capacity[(idx, wk)] = max(0, emp.maxHours * 3600 - used[wk])
            existing.append(sum(used[wk] for wk in weeks))

        busy = [_busy_intervals(emp) for emp in employees]
        candidates: list[list[int]] = []
        for slot, wk in zip(slots, week_of_slot):
            free = [
                idx
                for idx, emp in enumerate(employees)
                if emp.active
                and capacity[(idx, wk)] >= slot.seconds
                and not _overlaps(busy[idx], slot.start, slot.end)
            ]
            candidates.append(free)

        return cls(slots, employees, week_of_slot, candidates, capacity, existing)

    def check_every_slot_has_someone(self) -> None:
        for slot, free in zip(self.slots, self.candidates):
            if not free:
                raise SchedulingError(
                    "Unable to find an available employee for interval "
                    f"{slot.start.isoformat()} -> {slot.end.isoformat()}"
                )

    def to_schedules(self, assignment: list[int]) -> list[Schedule]:
        per_emp: dict[int, list[tuple[datetime, datetime]]] = defaultdict(list)
        for slot, idx in zip(self.slots, assignment):
            per_emp[idx].append((slot.start, slot.end))
        schedules = [
            Schedule(id=None, employeeId=self.employees[idx].id, startUTC=s, endUTC=e)
            for idx, intervals in per_emp.items()
            for s, e in _merge_intervals(intervals)
        ]
        schedules.sort(key=lambda s: (s.startUTC, s.employeeId))
        return schedules


# --------------------------------------------------------------------------- #
# Greedy solver
# --------------------------------------------------------------------------- #


def _solve_greedy(p: _Problem) -> list[int]:
    assigned_total = [0] * len(p.employees)
    assigned_week: dict[tuple[int, WeekKey], int] = defaultdict(int)
    assignment: list[int] = []

    for slot, wk, free in zip(p.slots, p.week_of_slot, p.candidates):
        fits = [i for i in free if p.capacity[(i, wk)] - assigned_week[(i, wk)] >= slot.seconds]
        if not fits:
            raise SchedulingError(
                "Unable to find an available employee for interval "
                f"{slot.start.isoformat()} -> {slot.end.isoformat()} "
                "(everyone free has reached their weekly hours)"
            )
        chosen = min(fits, key=lambda i: (p.existing[i] + assigned_total[i], assigned_total[i], i))
        assignment.append(chosen)
        assigned_total[chosen] += slot.seconds
        assigned_week[(chosen, wk)] += slot.seconds
    return assignment


# --------------------------------------------------------------------------- #
# CP-SAT solver
# --------------------------------------------------------------------------- #


def _solve_cpsat(p: _Problem, time_limit_seconds: float) -> list[int]:
    try:
        from ortools.sat.python import cp_model
    except ImportError as exc:  # pragma: no cover - exercised only without ortools
        raise SchedulingError(
            'The cpsat solver needs OR-Tools: pip install "eduschedule[solver]"'
        ) from exc

    model = cp_model.CpModel()
    n_slots = len(p.slots)
    # Whole minutes keep the model small. Round each slot up and the remaining
    # capacity down, so rounding can never let someone go over their limit.
    minutes = [max(1, -(-s.seconds // 60)) for s in p.slots]

    x: dict[tuple[int, int], cp_model.IntVar] = {}
    for s, free in enumerate(p.candidates):
        for e in free:
            x[(e, s)] = model.NewBoolVar(f"x_{e}_{s}")
        # Every slot is covered by exactly one employee.
        model.AddExactlyOne(x[(e, s)] for e in free)

    # Weekly hour limits.
    by_emp_week: dict[tuple[int, WeekKey], list[int]] = defaultdict(list)
    for s, wk in enumerate(p.week_of_slot):
        for e in p.candidates[s]:
            by_emp_week[(e, wk)].append(s)
    for (e, wk), slot_ids in by_emp_week.items():
        model.Add(sum(minutes[s] * x[(e, s)] for s in slot_ids) <= p.capacity[(e, wk)] // 60)

    # Load per employee in minutes, counting shifts already saved in these weeks.
    # Employees who are never free in this window are left out of balancing.
    horizon = sum(minutes) + max(p.existing, default=0) // 60
    loads = []
    for e in range(len(p.employees)):
        mine = [s for s in range(n_slots) if (e, s) in x]
        if not mine:
            continue
        load = model.NewIntVar(0, horizon, f"load_{e}")
        model.Add(load == p.existing[e] // 60 + sum(minutes[s] * x[(e, s)] for s in mine))
        loads.append(load)

    max_load = model.NewIntVar(0, horizon, "max_load")
    min_load = model.NewIntVar(0, horizon, "min_load")
    model.AddMaxEquality(max_load, loads)
    model.AddMinEquality(min_load, loads)

    # Count shift starts so the solver prefers unbroken blocks over a patchwork.
    starts = []
    for s, free in enumerate(p.candidates):
        prev = s - 1 if s > 0 and p.slots[s - 1].end == p.slots[s].start else None
        for e in free:
            st = model.NewBoolVar(f"start_{e}_{s}")
            if prev is not None and (e, prev) in x:
                model.Add(st >= x[(e, s)] - x[(e, prev)])
            else:
                model.Add(st >= x[(e, s)])
            starts.append(st)

    # Priorities, strictly in order: lowest maximum load, smallest gap between
    # the busiest and quietest employee, fewest separate shifts.
    w_spread = len(starts) + 1
    w_max = w_spread * (horizon + 1)
    model.Minimize(w_max * max_load + w_spread * (max_load - min_load) + sum(starts))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_seconds
    solver.parameters.num_search_workers = 8
    status = solver.Solve(model)

    if status == cp_model.INFEASIBLE:
        raise SchedulingError(
            "No schedule can cover every slot without breaking someone's weekly hours "
            "or availability. Add staff, raise weekly hours, or shorten the coverage window."
        )
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise SchedulingError(
            f"The solver found no schedule within {time_limit_seconds:g} seconds. "
            "Try a longer time limit or a smaller window."
        )

    return [next(e for e in free if solver.Value(x[(e, s)])) for s, free in enumerate(p.candidates)]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _is_timezone_aware(dt: datetime) -> bool:
    return dt.tzinfo is not None and dt.tzinfo.utcoffset(dt) is not None


def _seconds_per_week(start: datetime, end: datetime, tz: str) -> dict[WeekKey, int]:
    """Split ``[start, end)`` at local ISO-week boundaries (Monday 00:00 in ``tz``)."""

    zone = ZoneInfo(tz)
    out: dict[WeekKey, int] = defaultdict(int)
    current = start
    while current < end:
        local = current.astimezone(zone)
        monday = (local - timedelta(days=local.weekday())).date()
        next_week = datetime.combine(monday + timedelta(days=7), time(0), tzinfo=zone).astimezone(timezone.utc)
        piece_end = min(end, next_week)
        out[week_key(current, tz)] += int((piece_end - current).total_seconds())
        current = piece_end
    return out


def subtract_intervals(slots: Sequence[Slot], taken: Iterable[tuple[datetime, datetime]]) -> list[Slot]:
    """The parts of ``slots`` not covered by any ``taken`` interval."""

    taken = sorted(taken, key=lambda iv: iv[0])
    result: list[Slot] = []
    for slot in slots:
        pieces = [(slot.start, slot.end)]
        for t_start, t_end in taken:
            if t_start >= slot.end:
                break
            nxt = []
            for p_start, p_end in pieces:
                if t_end <= p_start or t_start >= p_end:
                    nxt.append((p_start, p_end))
                    continue
                if p_start < t_start:
                    nxt.append((p_start, t_start))
                if t_end < p_end:
                    nxt.append((t_end, p_end))
            pieces = nxt
        result.extend(Slot(a, b) for a, b in pieces if b > a)
    return result


def _busy_intervals(emp: Employee) -> list[tuple[datetime, datetime]]:
    intervals = [(u.startUTC, u.endUTC) for u in emp.unavailabilities if u.startUTC < u.endUTC]
    intervals += [(s.startUTC, s.endUTC) for s in emp.schedules if s.startUTC < s.endUTC]
    intervals.sort(key=lambda iv: iv[0])
    return intervals


def _overlaps(intervals: Iterable[tuple[datetime, datetime]], start: datetime, end: datetime) -> bool:
    return any(b_start < end and b_end > start for b_start, b_end in intervals)


def _merge_intervals(intervals: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals, key=lambda iv: iv[0]):
        if merged and start == merged[-1][1]:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged
