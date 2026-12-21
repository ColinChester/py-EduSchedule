# EduSchedule

A command-line tool that builds staff schedules from people's availability.
You add employees with a weekly hour limit, record when each person can't work,
and EduSchedule fills your opening hours so every hour is covered by exactly one
person, nobody goes over their weekly hours, and the work is shared evenly.

```text
$ eduschedule generate --start 2026-01-05 --end 2026-01-09 --open 09:00 --close 17:00
                   Saved shifts
┏━━━━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━┳━━━━━━━━━━┳━━━━━━━┓
┃ Day            ┃ Start ┃ End   ┃ Employee ┃ Role  ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━╇━━━━━━━━━━╇━━━━━━━┩
│ Mon 2026-01-05 │ 09:00 │ 17:00 │ Cara     │ tutor │
│ Tue 2026-01-06 │ 09:00 │ 15:00 │ Cara     │ tutor │
│ Tue 2026-01-06 │ 15:00 │ 17:00 │ Bob      │ tutor │
│ Wed 2026-01-07 │ 09:00 │ 17:00 │ Bob      │ tutor │
│ Thu 2026-01-08 │ 09:00 │ 12:00 │ Bob      │ tutor │
│ Thu 2026-01-08 │ 12:00 │ 17:00 │ Alice    │ tutor │
│ Fri 2026-01-09 │ 09:00 │ 17:00 │ Alice    │ tutor │
└────────────────┴───────┴───────┴──────────┴───────┘
                Hours per week
┏━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━┓
┃ Employee ┃ Week     ┃ Hours ┃ Weekly limit ┃
┡━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━┩
│ Alice    │ 2026-W02 │ 13    │ 16           │
│ Bob      │ 2026-W02 │ 13    │ 16           │
│ Cara     │ 2026-W02 │ 14    │ 16           │
└──────────┴──────────┴───────┴──────────────┘
Saved 7 shift(s).
```

(Alice was unavailable Monday morning, so she isn't scheduled then.)

## Quick start

Requires Python 3.10 or newer.

```bash
git clone https://github.com/ColinChester/py-EduSchedule.git
cd py-EduSchedule
python -m venv .venv && source .venv/bin/activate
pip install -e ".[solver]"        # drop [solver] to skip OR-Tools

eduschedule db-init                # creates ./eduschedule.db
eduschedule add-employee --name Alice --email alice@example.com --role tutor --max-hours 16
eduschedule add-employee --name Bob   --email bob@example.com   --role tutor --max-hours 16
eduschedule add-employee --name Cara  --email cara@example.com  --role tutor --max-hours 16
eduschedule add-unavailability --employee-id 1 --start-time "2026-01-05 09:00" --end-time "2026-01-05 13:00"

eduschedule generate --start 2026-01-05 --end 2026-01-09 --dry-run   # preview
eduschedule generate --start 2026-01-05 --end 2026-01-09             # save
eduschedule view     --start 2026-01-05 --end 2026-01-09
eduschedule export   --start 2026-01-05 --end 2026-01-11 -o week.ics  # or week.csv
```

Set `DATABASE_URL` to use another database file, for example
`DATABASE_URL=sqlite:///./spring.db`.

## Commands

| Command | What it does |
|---|---|
| `db-init` | Create the database or upgrade it to the latest schema (Alembic migrations). |
| `add-employee` | Add a person with an email, optional role and weekly hour limit (default 20). |
| `import-employees FILE.csv` | Add people from a CSV with `name,email,role,max_hours` columns. |
| `add-unavailability` | Record a time someone can't work. Overlaps are refused unless you pass `--allow-overlap`. |
| `list-employees`, `list-unavailabilities` | Show what's stored. |
| `generate` | Build and save shifts for opening hours between two dates. |
| `view` | Show saved shifts and hours per week. |
| `export` | Write saved shifts to CSV or an `.ics` calendar file that Apple, Google and Outlook calendars can import. |

Useful `generate` options:

- `--open 09:00 --close 17:00` and `--days mon-fri` (or `mon,wed,sat`) set the hours to cover.
- `--slot-minutes 30` sets the smallest unit of work (default 60).
- `--role tutor` schedules only people with that role.
- `--solver auto|greedy|cpsat` picks the solver (see below).
- `--dry-run` shows the plan without saving; `--replace` clears saved shifts in the window first.
- `-z America/Chicago` sets the local time zone (default `America/New_York`).

Run `eduschedule COMMAND --help` for every option.

## How scheduling works

Opening hours are cut into slots (one hour by default). Every slot must go to
exactly one person who:

- is active,
- has no unavailability or saved shift at that time, and
- has hours left in that week. `max_hours` is a weekly limit over ISO weeks
  (Monday to Sunday) in your local time zone, and shifts already saved that week
  count toward it.

Back-to-back slots given to the same person are merged into one shift.

There are two solvers:

- **CP-SAT** (default when OR-Tools is installed). The whole window is modelled
  as a constraint problem for Google OR-Tools' CP-SAT solver. It minimises, in
  order: the busiest person's hours, the gap between the busiest and quietest
  person, and the number of separate shifts, so people get fair hours in
  unbroken blocks. If no schedule can meet every rule, it says so instead of
  guessing.
- **Greedy** (fallback, no extra dependencies). It walks through the slots in
  order and gives each one to the least-loaded person who is free. It's fast,
  but it can get stuck and report failure when a valid schedule exists. The
  tests include such a case, which CP-SAT solves.

## Project layout

```text
src/eduschedule/
  domain/        plain dataclasses and the scheduler; no database code
  adapters/sql/  SQLAlchemy models, repositories, and domain <-> ORM mappers
  cli/main.py    Typer commands
  export.py      CSV and iCalendar output
alembic/         database migrations
tests/           pytest suite (unit, repository, migration and CLI tests)
```

The scheduler only sees domain objects, so it can be tested without a database
and reused behind another front end. Times are stored in UTC and converted at
the edges, which keeps daylight-saving changes from shifting anyone's hours.

## From the Java prototype to this rewrite

**[EduSchedule](https://github.com/ColinChester/EduSchedule) (Java, May 2025).**
The first version was a Maven project with hand-written JDBC classes for a
SQLite database and a CP-SAT model in `ScheduleBuilder.java`. It proved the idea
but was hard to grow: it scheduled a single day (always Monday) in whole hours,
stored availability as weekday time ranges rather than real dates, and had no
command-line interface, so `Main.java` hard-coded the sample employees. Its
solver also carries a note that it was generated by ChatGPT.

**py-EduSchedule (Python, from August 2025).** The rewrite started from the data
model instead of the algorithm:

- real, time-zone-aware dates stored in UTC instead of "Monday 09:00",
- a layered design that keeps the scheduler free of database code,
- SQLAlchemy with Alembic migrations instead of hand-written SQL,
- a Typer CLI and CSV import so the tool can be used without editing code,
- a pytest suite that runs migrations against a temporary database.

It first shipped a simple greedy scheduler. The current version adds the
`generate`, `view` and `export` commands, weekly hour limits, opening hours
across many days, and a CP-SAT solver written for the new data model.

## How this was built

I designed the Python architecture and data model and wrote the original
rewrite. The `generate`, `view` and `export` commands, the weekly hour limits and
the CP-SAT solver in the latest version were written with help from Claude
Code, then reviewed and tested by me. The Java prototype's solver was generated
by ChatGPT, as its source notes.

## Running the tests

```bash
pip install -e ".[dev,solver]"
pytest
```

Tests that need OR-Tools are skipped if it isn't installed.

## Ideas for later

- A small web API (FastAPI is already listed as an optional dependency).
- Several people per slot and role-based coverage, such as "two tutors and one lead".
- Preferred hours as soft constraints alongside hard unavailability.

## License

MIT. See [LICENSE](LICENSE).
