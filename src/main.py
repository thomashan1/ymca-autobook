"""Orchestrate one booking run.

Usage:
    python -m src.main --class <key>            # book the configured class
    python -m src.main --class <key> --dry-run  # do everything except the join
    python -m src.main --class <key> --book-now  # skip the wait (test in an open window)
    python -m src.main --list [name]            # print upcoming occurrences (debug filters)

Credentials & SMTP come from environment variables (see README): EGYM_USERNAME,
EGYM_PASSWORD, SMTP_*, NOTIFY_EMAIL.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import yaml

from . import fisikal
from . import full_log
from . import away
from . import private_store
from . import branches
from . import swaps
from .http_context import HttpContext
from .login import login
from .notify import notify
from .schedule import open_instant, wait_until

# classes.yml lives in the PRIVATE repo (moved out of this public one on
# 2026-10-14) and is read from there whenever PRIVATE_REPO_TOKEN is set, as in
# every workflow. This local path is only for runs on a laptop without the token;
# the file is git-ignored here.
CONFIG_PATH = os.path.join(os.path.dirname(__file__), os.pardir, "classes.yml")
CONFIG_REMOTE = "classes.yml"
MAX_RETRY_ATTEMPTS = 3        # max booking attempts (avoids hammering the server)
RETRY_SLEEP_SECONDS = 5.0     # seconds between retries
LIST_WINDOW_DAYS = 16         # how far ahead to look for occurrences
# If the next unbooked instance opens more than this far out, this week is
# already booked (or it isn't this class's run) -> exit instead of waiting.
# Sized to proceed on an in-season cron but skip an off-season DST-shifted one.
# Cron is fixed UTC, so each trigger emits a PDT and a PST line and both fire all
# year: the in-season twin arrives gen_workflow.FIRE_LEAD_MINS early (max 45), the
# out-of-season twin a further 60 min early (min 75). Anything in (45, 75] separates
# them; 60 sits in the middle. Raising FIRE_LEAD_MINS to 60+ would break that, so
# the two constants have to move together.
OPEN_GUARD = timedelta(minutes=60)
# The Mac app is the primary booker and GitHub the backup (since 2026-10-14).
# At the opening second the Mac books first (its reply lands ~0.7-1.1 s after
# the open); this run waits this long past the open, then re-reads the class
# and books only if nobody has it yet. 5 s leaves the Mac room for a few
# retries and still beats the fastest fill (BODYPUMP, ~34 s). 0 restores the
# old race at the open instant (e.g. if the Mac is retired).
BACKUP_GRACE_SECONDS = float(os.environ.get("BOOK_BACKUP_GRACE_S", "5"))


def load_config() -> dict:
    token = os.environ.get("PRIVATE_REPO_TOKEN")
    if token:
        # Fail closed: without the class list there is nothing safe to book. One
        # retry covers a blip in GitHub's API right at a booking window.
        for attempt in range(2):
            try:
                text, _ = private_store.get_file(token, CONFIG_REMOTE)
                break
            except Exception as exc:
                if attempt:
                    raise SystemExit(f"Couldn't read {CONFIG_REMOTE} from the private repo: {exc!r}")
                time.sleep(3)
        if text is None:
            raise SystemExit(f"No {CONFIG_REMOTE} in the private repo ({private_store.REPO}).")
        return yaml.safe_load(text)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            return yaml.safe_load(f)
    raise SystemExit("No classes: set PRIVATE_REPO_TOKEN to read classes.yml from the private repo, "
                     "or put a local copy next to the code.")


def get_class(cfg: dict, key: str) -> dict:
    for c in cfg.get("classes", []):
        if c["key"] == key:
            return c
    raise SystemExit(f"No class with key '{key}' in classes.yml")


def _open_dt(occ: dict) -> datetime:
    return open_instant(
        occ["occurs_at"],
        occ.get("restrict_to_book_in_advance_time_in_hours"),
        occ.get("restrict_to_book_in_advance_time_in_minutes"),
    )


def _fmt(dt: datetime, tz: str) -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%a %Y-%m-%d %H:%M %Z")


def _local_date(occ: dict, tz: str):
    """The occurrence's own calendar date in the schedule's timezone."""
    return datetime.fromisoformat(
        occ["occurs_at"].replace("Z", "+00:00")).astimezone(ZoneInfo(tz)).date()


_EXCLUDE_KEYWORDS = {
    "dance", "salsa", "zumba", "hip hop", "cha cha", "cumbia", "jazzercise", "bollyx",  # dance
    "swim", "aqua", "lap ", "pool",                                                       # water
    "senior fitness", "craft club", "gym ventures",                                       # clubs/seniors
    "pickleball",                                                                          # group games
}

_DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri"]


BROWSE_START_MIN = 8 * 60 + 30   # 8:30
BROWSE_END_MIN = 15 * 60         # 15:00


def collect_schedule(context, csrf, cfg,
                     start_min: int = BROWSE_START_MIN,
                     end_min: int = BROWSE_END_MIN) -> list[dict]:
    """Fetch Mon-Fri occurrences in [start_min, end_min) (local), both branches,
    no fee/dance/swim/senior/pickleball, deduped. Sorted by day then start time.

    Each row: day (Mon..Fri), start/end ("HH:MM"), start_min (int, for sorting),
    name, location, joined (bool).
    """
    zone = ZoneInfo(cfg["timezone"])
    now = datetime.now(timezone.utc)
    occs = fisikal.list_each_branch(
        context, csrf,
        now - timedelta(hours=1),
        now + timedelta(days=LIST_WINDOW_DAYS),
        location_ids=cfg.get("list_location_ids") or branches.ALL,
    )

    seen: set = set()
    rows: list[dict] = []

    for o in occs:
        title = (o.get("service_title") or "").strip()
        title_l = title.lower()
        if title_l.startswith("$"):
            continue
        if any(kw in title_l for kw in _EXCLUDE_KEYWORDS):
            continue

        occurs = datetime.fromisoformat(o["occurs_at"].replace("Z", "+00:00")).astimezone(zone)
        dow = occurs.weekday()
        if dow >= 5:
            continue
        occ_start_min = occurs.hour * 60 + occurs.minute
        if occ_start_min < start_min or occ_start_min >= end_min:
            continue

        location = (o.get("location_name") or "").replace("Silicon Valley YMCA - ", "")
        key = (title_l, dow, occurs.hour, occurs.minute, location)
        if key in seen:
            continue
        seen.add(key)

        # Whole-hour classes report hours=1, minutes=0, so minutes-alone reads 0.
        duration = (int(o.get("duration_in_hours") or 0) * 60
                    + int(o.get("duration_in_minutes") or 0)) or 60
        occ_end_min = occ_start_min + duration

        rows.append({
            "day": _DAY_NAMES[dow],
            "start": f"{occ_start_min // 60:02d}:{occ_start_min % 60:02d}",
            "end": f"{occ_end_min // 60:02d}:{occ_end_min % 60:02d}",
            "start_min": occ_start_min,
            "dow": dow,
            "name": title,
            "location": location,
            "joined": bool(o.get("is_joined")),
        })

    rows.sort(key=lambda r: (r["dow"], r["start_min"]))
    return rows


def run_browse(context, csrf, cfg) -> None:
    """Print Mon-Fri classes 8:30–15:00 (local), grouped by day, no fee/dance/swim."""
    rows = collect_schedule(context, csrf, cfg)

    by_day: dict[int, list[dict]] = {d: [] for d in range(5)}
    for r in rows:
        by_day[r["dow"]].append(r)

    total = 0
    for dow in range(5):
        day_rows = by_day[dow]
        if not day_rows:
            continue
        print(f"\n── {_DAY_NAMES[dow]} ──────────────────────────────────────────────────────────")
        print(f"  {'TIME':<13}  {'CLASS':<34}  {'WHERE':<26}  JOINED")
        for r in day_rows:
            t = f"{r['start']}–{r['end']}"
            joined = "✓" if r["joined"] else ""
            print(f"  {t:<13}  {r['name']:<34}  {r['location']:<26}  {joined}")
            total += 1
    print(f"\n{total} unique classes (Mon–Fri, 8:30–15:00, no fee/dance/swim).")


def run_list(context, csrf, cfg, name_filter: str | None) -> None:
    tz = cfg["timezone"]
    now = datetime.now(timezone.utc)
    occs = fisikal.list_occurrences(context, csrf, now - timedelta(hours=2),
                                    now + timedelta(days=LIST_WINDOW_DAYS),
                                    location_ids=cfg.get("list_location_ids"))
    print(f"{len(occs)} occurrences in the next ~{LIST_WINDOW_DAYS} days\n")
    rows = sorted(occs, key=lambda o: o["occurs_at"])
    for o in rows:
        title = o.get("service_title", "")
        if name_filter and name_filter.lower() not in title.lower():
            continue
        try:
            opens = _fmt(_open_dt(o), tz)
        except Exception:
            opens = "?"
        occurs = datetime.fromisoformat(o["occurs_at"].replace("Z", "+00:00"))
        print(f"  id={o['id']:>7} lock={o.get('lock_version'):>3} "
              f"{_fmt(occurs, tz)}  "
              f"opens={opens}  joined={o.get('is_joined')} full={o.get('full_group')}  "
              f"{title} / {o.get('sub_location_name')} / {o.get('trainer_name')}")


def _matches(context, csrf, cfg, klass) -> list[dict]:
    """All upcoming occurrences matching a classes.yml-shaped entry."""
    now = datetime.now(timezone.utc)
    occs = fisikal.list_occurrences(
        context, csrf, now - timedelta(hours=2), now + timedelta(days=LIST_WINDOW_DAYS),
        location_ids=klass.get("location_ids"),
    )
    return fisikal.find_matches(
        occs, klass["name"], klass["weekday"], klass["start"], cfg["timezone"],
        sub_location=klass.get("sub_location"), trainer=klass.get("trainer"),
    )


def pick_target(context, csrf, cfg, klass, on_date=None) -> dict | None:
    """Find the next not-yet-booked occurrence of the configured class.

    `on_date` (a local date) pins the search to one specific day instead of
    "whichever instance comes next" — what a one-off swap needs, since its
    replacement class is only wanted on that single date.
    """
    now = datetime.now(timezone.utc)
    for o in _matches(context, csrf, cfg, klass):
        occurs = datetime.fromisoformat(o["occurs_at"].replace("Z", "+00:00"))
        if occurs <= now or o.get("is_joined"):
            continue
        if on_date is not None and _local_date(o, cfg["timezone"]) != on_date:
            continue
        return o
    return None


def booked_on(context, csrf, cfg, klass, on_date) -> dict | None:
    """The already-booked occurrence of `klass` on `on_date`, if any.

    Swaps need this from both ends: to confirm a replacement is genuinely
    secured before giving up the original, and to find the original again if it
    was booked as a fallback and now needs releasing.
    """
    for o in _matches(context, csrf, cfg, klass):
        if o.get("is_joined") and _local_date(o, cfg["timezone"]) == on_date:
            return o
    return None


def refresh_occurrence(context, csrf, klass, target_id, target_occurs_at) -> dict | None:
    """Re-list a narrow window to read the target occurrence's current state."""
    occurs = datetime.fromisoformat(target_occurs_at.replace("Z", "+00:00"))
    occs = fisikal.list_occurrences(
        context, csrf, occurs - timedelta(days=1), occurs + timedelta(days=1),
        location_ids=klass.get("location_ids"),
    )
    for o in occs:
        if o["id"] == target_id:
            return o
    return None


def refresh_lock_version(context, csrf, klass, target_id, target_occurs_at) -> int | None:
    """The target occurrence's current lock_version, for retrying a lock conflict."""
    fresh = refresh_occurrence(context, csrf, klass, target_id, target_occurs_at)
    return fresh.get("lock_version") if fresh else None


def find_occurrence(context, csrf, occurrence_id: int, horizon_days: int = 40) -> dict | None:
    """Locate a specific occurrence by id, searching every branch (one at a
    time, stopping at the one that has it)."""
    now = datetime.now(timezone.utc)
    for lid in branches.ALL:
        occs = fisikal.list_occurrences(
            context, csrf, now - timedelta(hours=2), now + timedelta(days=horizon_days),
            location_ids=[lid],
        )
        for o in occs:
            if o["id"] == occurrence_id:
                return o
    return None


def book_by_id(context, csrf, occurrence_id: int, book_now: bool = False) -> tuple[bool, str]:
    """Book a specific occurrence by id, independent of classes.yml.

    For one-off exceptions — e.g. a configured class is full/unavailable this
    week and you want to fall back to a specific alternate occurrence instead.
    Uses the same retry/lock-refresh logic as the scheduled path.

    Waits for the booking window like book() does, so a one-off can be put on a
    cron that fires *before* the open instant and sits through GitHub's queue
    delay — landing a cron on the exact minute isn't reliable enough for a class
    that fills fast.
    """
    target = find_occurrence(context, csrf, occurrence_id)
    if not target:
        return False, f"Occurrence id={occurrence_id} not found in the next 40 days."
    title = (target.get("service_title") or "?").strip()
    label = f"{title} at {target['occurs_at']} (id={occurrence_id})"
    if target.get("is_joined"):
        return True, f"{label}\nAlready booked — nothing to do."

    open_dt = _open_dt(target)
    if not book_now:
        now = datetime.now(timezone.utc)
        if open_dt - now > OPEN_GUARD:
            return False, (f"{label}\nBooking doesn't open until {open_dt.isoformat()} — "
                           f"too far out to wait. Run this closer to the open time.")
        if open_dt > now:
            print(f"Waiting until {open_dt.isoformat()} ...")
            wait_until(open_dt)
            # Re-read after the wait: picks up a fresh lock_version, and catches
            # the case where a backstop run booked it while this one waited.
            fresh = find_occurrence(context, csrf, occurrence_id)
            if fresh is not None:
                if fresh.get("is_joined"):
                    return True, f"{label}\nAlready booked while waiting — nothing to do."
                target = fresh

    lock = target.get("lock_version")
    last = "no attempt"
    for attempt in range(1, MAX_RETRY_ATTEMPTS + 1):
        resp = fisikal.join(context, csrf, occurrence_id, lock)
        ok, msg, errors = fisikal.parse_join_result(resp)
        last = f"attempt {attempt}: {msg}"
        print(f"  {last}")
        if ok:
            return True, f"{label}\n{last}"
        types = {e.get("type") for e in errors}
        # Same race as in book(): a retry trigger can arrive to find the booking
        # already made. Ours = done, someone else's = a genuine miss.
        if types & fisikal.RACE_ERROR_TYPES:
            fresh = find_occurrence(context, csrf, occurrence_id)
            if fresh and fresh.get("is_joined"):
                return True, f"{label}\nAlready booked (occurrence {occurrence_id})."
        if types & fisikal.TERMINAL_ERROR_TYPES:
            return False, f"{label}\n{last} (terminal)"
        if types & fisikal.LOCK_CONFLICT_TYPES:
            fresh = find_occurrence(context, csrf, occurrence_id)
            if fresh is not None:
                lock = fresh.get("lock_version")
        if attempt < MAX_RETRY_ATTEMPTS:
            time.sleep(RETRY_SLEEP_SECONDS)

    return False, f"{label}\nGave up after {MAX_RETRY_ATTEMPTS} attempts. Last: {last}"


def _class_dates(cfg, klass, now=None, days=LIST_WINDOW_DAYS) -> list:
    """Local dates in the next `days` days the class would fall on, not yet started."""
    zone = ZoneInfo(cfg["timezone"])
    now = (now or datetime.now(timezone.utc)).astimezone(zone)
    dow = fisikal._WEEKDAYS[klass["weekday"].lower()[:3]]
    h, m = (int(x) for x in klass["start"].split(":"))
    out = []
    for i in range(days + 1):
        d = (now + timedelta(days=i)).date()
        if d.weekday() != dow:
            continue
        if datetime(d.year, d.month, d.day, h, m, tzinfo=zone) <= now:
            continue
        out.append(d)
    return out


def _all_upcoming_dates_off(cfg, klass, away_ranges, skip_dates, now=None) -> bool:
    """True when every upcoming date of the class is an away day (not excepted) or skipped."""
    dates = _class_dates(cfg, klass, now=now)
    if not dates:
        return False

    def off(d) -> bool:
        if skip_dates and d in skip_dates:
            return True
        for rng in away_ranges or []:
            if rng.start <= d <= rng.end and klass["key"] not in rng.except_keys:
                return True
        return False

    return all(off(d) for d in dates)


def book(context, csrf, cfg, klass, dry_run: bool, book_now: bool,
         away_ranges: list | None = None, on_date=None,
         skip_dates: set | None = None) -> tuple[bool, str]:
    tz = cfg["timezone"]
    label = f"{klass['name']} {klass['weekday']} {klass['start']}"

    target = pick_target(context, csrf, cfg, klass, on_date=on_date)
    if not target:
        # The YMCA lists no class on days it's closed (12/25, 1/1). When every
        # date this class could fall on is an away day or skipped anyway,
        # nothing was missed — don't send a failure alert for it.
        if on_date is None and _all_upcoming_dates_off(cfg, klass, away_ranges, skip_dates):
            return True, (f"No '{label}' listed on its upcoming dates, but they're all "
                          f"away days or skipped — nothing to book.")
        return False, f"No upcoming bookable occurrence found for {label}."

    # Dropped for a one-off swap (src/swaps.py): a skip-only swap, or one whose
    # replacement run_due.py has confirmed booked — never one still waiting on
    # its replacement, so this branch can't leave a day empty.
    if skip_dates and _local_date(target, tz) in skip_dates:
        occ_local = _local_date(target, tz)
        return True, (f"Swapped out: skipping '{label}' on {occ_local} — "
                      f"swaps.yml skips it that day.")

    # Skip if the class we'd book falls on an away-date. We match on the
    # occurrence's own (local) date, not "today" — booking opens ~7 days ahead,
    # so the run booking a class on an away day fires the week before.
    if away_ranges:
        occ_local = _local_date(target, tz)
        for rng in away_ranges:
            if rng.start <= occ_local <= rng.end:
                # An `except` entry keeps this specific class bookable while away.
                if klass["key"] in rng.except_keys:
                    print(f"Away {rng.start}..{rng.end}, but '{klass['key']}' is "
                          f"an exception — booking {occ_local}.")
                    break
                return True, (f"Away {rng.start}..{rng.end}: skipping '{label}' on "
                              f"{occ_local} (away).")

    open_dt = _open_dt(target)
    plan = (f"{label}\n  occurrence id={target['id']} at "
            f"{_fmt(datetime.fromisoformat(target['occurs_at'].replace('Z','+00:00')), tz)}\n"
            f"  opens for booking: {_fmt(open_dt, tz)}\n"
            f"  current lock_version={target.get('lock_version')} "
            f"full={target.get('full_group')}")
    print(plan)

    if dry_run:
        return True, "DRY RUN — identified target, did not book.\n" + plan

    # A full class is not a failure to retry — it's a door that's shut. The API
    # returns a bare HTTP 422 with no parseable error type, so TERMINAL_ERROR_TYPES
    # never matched and every cron fire burned 3 attempts and emailed. The
    # occurrence already tells us `full_group`, so check that instead and don't
    # knock. Report the first time (red run -> push -> email), stay quiet after.
    occ_date = datetime.fromisoformat(
        target["occurs_at"].replace("Z", "+00:00")).astimezone(ZoneInfo(tz))
    if target.get("full_group"):
        newly = full_log.record(target["id"], {
            "class_key": klass["key"], "name": klass["name"],
            "date": occ_date.strftime("%Y-%m-%d"), "start": klass["start"],
            "location": (target.get("location_name") or "").replace("Silicon Valley YMCA - ", ""),
        })
        if newly:
            return False, (f"FULL (new): '{label}' on {occ_date:%Y-%m-%d} filled up "
                           f"before it could be booked (occurrence {target['id']}). "
                           f"Not retrying while it stays full.")
        return True, (f"Full: '{label}' on {occ_date:%Y-%m-%d} is still full — "
                      f"already reported, skipping.")
    # Not full (any more): if we'd flagged it, a spot freed up — resume normally.
    full_log.clear(target["id"])

    if not book_now:
        now = datetime.now(timezone.utc)
        if open_dt - now > OPEN_GUARD:
            # This week's instance is already booked; the next one opens far out.
            # Don't sit waiting for days — exit cleanly.
            return True, (f"Nothing to book now — next '{label}' opens "
                          f"{_fmt(open_dt, tz)} (this week likely already booked).")
        print(f"Waiting until {_fmt(open_dt, tz)} ...")
        wait_until(open_dt)
        if BACKUP_GRACE_SECONDS > 0:
            wait_until(open_dt + timedelta(seconds=BACKUP_GRACE_SECONDS))
            fresh = refresh_occurrence(context, csrf, klass, target["id"], target["occurs_at"])
            if fresh and fresh.get("is_joined"):
                return True, (f"Already booked: '{label}' on {occ_date:%Y-%m-%d} — the "
                              f"primary booker (the Mac) got it; GitHub stood by "
                              f"{BACKUP_GRACE_SECONDS:g} s as backup (occurrence {target['id']}).")
            print(f"Not booked {BACKUP_GRACE_SECONDS:g} s after the open — booking as backup.")
            if fresh and fresh.get("lock_version") is not None:
                target["lock_version"] = fresh["lock_version"]

    # Retry loop: fire at the open instant; keep trying through "too early"
    # (advance_time_restriction) and refresh lock_version only on lock conflicts.
    lock = target.get("lock_version")
    last = "no attempt"
    for attempt in range(1, MAX_RETRY_ATTEMPTS + 1):
        sent = datetime.now(timezone.utc)
        resp = fisikal.join(context, csrf, target["id"], lock)
        replied = datetime.now(timezone.utc)
        ok, msg, errors = fisikal.parse_join_result(resp)
        last = f"attempt {attempt}: {msg}"
        # Classes like BODYPUMP fill in ~37 s and stay empty for the first half
        # second, so the race is decided in milliseconds — log them.
        ms = lambda t: (t - open_dt).total_seconds() * 1000
        print(f"  {last}  [sent {ms(sent):+.0f} ms, reply {ms(replied):+.0f} ms vs open]")
        if ok:
            return True, f"{label}\n{last}\nopened {_fmt(open_dt, tz)}"
        types = {e.get("type") for e in errors}
        # Lost the race to one of this class's own redundant triggers? That's a
        # success wearing a failure's clothes — but only if the booking on the
        # occurrence is actually ours, so confirm rather than assume.
        if types & fisikal.RACE_ERROR_TYPES:
            fresh = refresh_occurrence(context, csrf, klass, target["id"], target["occurs_at"])
            if fresh and fresh.get("is_joined"):
                return True, (f"Already booked: '{label}' on {occ_date:%Y-%m-%d} — "
                              f"another trigger for this class got there first "
                              f"(occurrence {target['id']}).")
        if types & fisikal.TERMINAL_ERROR_TYPES:
            return False, f"{label}\n{last} (terminal)"
        if types & fisikal.LOCK_CONFLICT_TYPES:
            fresh = refresh_lock_version(context, csrf, klass, target["id"], target["occurs_at"])
            if fresh is not None:
                lock = fresh
        if attempt < MAX_RETRY_ATTEMPTS:
            time.sleep(RETRY_SLEEP_SECONDS)

    return False, f"{label}\nGave up after {MAX_RETRY_ATTEMPTS} attempts. Last: {last}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--class", dest="klass", help="class key from classes.yml")
    ap.add_argument("--browse", action="store_true",
                    help="show all Mon-Fri 9:30–15:00 classes (both branches, no dance/fee)")
    ap.add_argument("--list", nargs="?", const="", help="list upcoming occurrences (optional name filter)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--book-now", action="store_true", help="skip the wait; book immediately")
    ap.add_argument("--cancel-id", type=int, help="cancel a booking by occurrence id")
    ap.add_argument("--cancel-class", help="cancel the next booked occurrence of this class key")
    ap.add_argument("--on", help="with --cancel-class: target this class date (YYYY-MM-DD, local)")
    ap.add_argument("--cancel-away", action="store_true",
                    help="cancel every booked occurrence that now falls in an away range")
    ap.add_argument("--book-id", type=int,
                    help="book a specific occurrence by id, independent of classes.yml "
                         "(one-off exception, e.g. a configured class is full this week)")
    args = ap.parse_args(argv)

    cfg = load_config()
    username = os.environ.get("EGYM_USERNAME")
    password = os.environ.get("EGYM_PASSWORD")
    if not username or not password:
        raise SystemExit("Set EGYM_USERNAME and EGYM_PASSWORD environment variables.")

    with HttpContext() as context:
        try:
            _, csrf = login(context, username, password)
            print("Logged in; csrf acquired.")

            if args.browse:
                run_browse(context, csrf, cfg)
                return 0

            if args.list is not None:
                run_list(context, csrf, cfg, args.list or None)
                return 0

            if args.cancel_id:
                resp = fisikal.cancel(context, csrf, args.cancel_id)
                print(f"cancel {args.cancel_id} -> HTTP {resp.status}: {resp.text()[:200]}")
                return 0 if resp.ok else 1

            if args.cancel_class:
                tz = cfg["timezone"]
                klass = get_class(cfg, args.cancel_class)
                label = f"{klass['name']} {klass['weekday']} {klass['start']}"
                now = datetime.now(timezone.utc)
                occs = fisikal.list_occurrences(
                    context, csrf, now - timedelta(hours=2),
                    now + timedelta(days=LIST_WINDOW_DAYS),
                    location_ids=klass.get("location_ids"),
                )
                matches = fisikal.find_matches(
                    occs, klass["name"], klass["weekday"], klass["start"], tz,
                    sub_location=klass.get("sub_location"), trainer=klass.get("trainer"),
                )
                target = None
                for o in matches:
                    occ = datetime.fromisoformat(o["occurs_at"].replace("Z", "+00:00"))
                    if occ <= now or not o.get("is_joined"):
                        continue
                    if args.on and occ.astimezone(ZoneInfo(tz)).date().isoformat() != args.on:
                        continue
                    target = o
                    break
                if not target:
                    where = f" on {args.on}" if args.on else ""
                    print(f"No upcoming booked occurrence to cancel for '{label}'{where}.")
                    return 0
                resp = fisikal.cancel(context, csrf, target["id"])
                when = _fmt(datetime.fromisoformat(target["occurs_at"].replace("Z", "+00:00")), tz)
                ok = resp.ok
                detail = f"{label}\ncancelled occ id={target['id']} at {when} -> HTTP {resp.status}"
                notify(ok, f"Cancel {label}", detail)
                print(("OK: " if ok else "FAILED: ") + detail)
                return 0 if ok else 1

            if args.cancel_away:
                # Reconcile: cancel any upcoming booked occurrence of a configured
                # class whose date now falls in an away range (respecting `except`).
                tz = cfg["timezone"]
                ranges = away.load_ranges()
                if not ranges:
                    print("No away ranges loaded; nothing to cancel.")
                    return 0
                print("Away ranges: " + ", ".join(
                    f"{r.start}..{r.end}" + (f" except {sorted(r.except_keys)}"
                                             if r.except_keys else "") for r in ranges))
                now = datetime.now(timezone.utc)
                cancelled, failed = [], []
                for klass in cfg.get("classes", []):
                    occs = fisikal.list_occurrences(
                        context, csrf, now - timedelta(hours=2),
                        now + timedelta(days=LIST_WINDOW_DAYS),
                        location_ids=klass.get("location_ids"),
                    )
                    matches = fisikal.find_matches(
                        occs, klass["name"], klass["weekday"], klass["start"], tz,
                        sub_location=klass.get("sub_location"), trainer=klass.get("trainer"),
                    )
                    for o in matches:
                        occ = datetime.fromisoformat(o["occurs_at"].replace("Z", "+00:00"))
                        if occ <= now or not o.get("is_joined"):
                            continue
                        occ_date = occ.astimezone(ZoneInfo(tz)).date()
                        rng = away.covering(ranges, occ_date)
                        if not rng or klass["key"] in rng.except_keys:
                            continue
                        resp = fisikal.cancel(context, csrf, o["id"])
                        line = f"{klass['key']} {occ_date} occ={o['id']} -> HTTP {resp.status}"
                        print(("  cancelled " if resp.ok else "  FAILED   ") + line)
                        (cancelled if resp.ok else failed).append(line)
                summary = (f"Cancelled {len(cancelled)} away-day booking(s)"
                           + (f", {len(failed)} FAILED" if failed else "") + ".")
                print(summary)
                if cancelled or failed:
                    notify(not failed, "Cancel away-day bookings",
                           summary + "\n" + "\n".join(cancelled + failed))
                return 0 if not failed else 1

            if args.book_id:
                ok, detail = book_by_id(context, csrf, args.book_id, book_now=args.book_now)
                print(detail)
                notify(ok, f"Book occurrence id={args.book_id}", detail, alert=True)
                if ok:
                    print(f"Booked! Cancel with: --cancel-id {args.book_id}")
                return 0 if ok else 1

            if not args.klass:
                raise SystemExit("Provide --class <key> (or --list).")

            klass = get_class(cfg, args.klass)
            away_ranges = away.load_ranges()
            # Skip-only swaps for this class (incl. the Mac app's Skips, which it
            # writes there), so the backup doesn't book what was skipped. A swap
            # with a replacement stays run_due.py's: the original is kept until
            # the replacement lands.
            skip_dates = {s.date for s in swaps.load_swaps()
                          if s.skip_key == klass["key"] and not s.book_name}
            success, detail = book(context, csrf, cfg, klass, args.dry_run, args.book_now,
                                    away_ranges=away_ranges, skip_dates=skip_dates)
            if not args.dry_run:
                # "Nothing to book now" is a no-op (already booked / window not open
                # yet, always success=True) — not a real attempt, so no alert either way.
                real_attempt = not detail.startswith("Nothing to book")
                notify(success, f"{klass['name']} {klass['weekday']} {klass['start']}", detail,
                       alert=real_attempt)
            print(("OK: " if success else "FAILED: ") + detail)
            return 0 if success else 1
        finally:
            context.close()


if __name__ == "__main__":
    sys.exit(main())
