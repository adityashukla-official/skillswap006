#!/usr/bin/env python3
"""
SkillSwap - Peer Skill Exchange & Time-Credit Platform
=======================================================
Built by : Aditya Shukla
Roll No. : 2601030006

Pure Python (standard library only): WSGI app + SQLite for persistence.

Run locally :  python app.py            ->  http://localhost:8000
Deploy      :  gunicorn app:application (see README.md)

Design rule (from the brief): every business rule lives in ONE place - the
"SERVICES" section below (book / cancel / complete / rate / create offer).
The wallet balance is never stored: it is always computed as
    STARTING_CREDITS + SUM(ledger entries)
so the wallet and the ledger can never disagree.
"""
import csv
import html
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http import cookies
from urllib.parse import parse_qs, quote, unquote, urlencode

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
STUDENT_NAME = "Aditya Shukla"
ROLL_NO = "2601030006"

STARTING_CREDITS = 10          # every new member
MAX_ACTIVE_BOOKINGS = 3        # per learner
FULL_REFUND_WINDOW = 2 * 3600  # seconds: >= 2h before start -> full refund
MIN_COST, MAX_COST = 1, 5
DURATIONS = (30, 60)
LEVELS = ("Beginner", "Intermediate", "Advanced")
CATEGORIES = ("Programming", "Languages", "Music", "Design", "Academics", "Productivity")
SLOT_HORIZON_DAYS = 7

TZ_MINUTES = int(os.environ.get("SKILLSWAP_TZ_MINUTES", "330"))     # default IST
TZ = timezone(timedelta(minutes=TZ_MINUTES))
TZ_LABEL = os.environ.get("SKILLSWAP_TZ_LABEL", "IST")


def _default_db_path():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.environ.get("SKILLSWAP_DB") or os.path.join(here, "skillswap.db")
    folder = os.path.dirname(path) or "."
    if not os.access(folder, os.W_OK):          # read-only hosts -> temp dir
        path = os.path.join("/tmp", "skillswap.db")
    return path


DB_PATH = _default_db_path()

_clock_shift = 0   # only ever changed by the automated tests


def now():
    """Real current time (epoch seconds)."""
    return int(time.time()) + _clock_shift


class RuleError(Exception):
    """A business rule rejected the action; message is shown to the user."""


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------
def to_dt(ts):
    return datetime.fromtimestamp(ts, TZ)


def fmt_dt(ts, year=False):
    d = to_dt(ts)
    hour = d.strftime("%I").lstrip("0") or "12"
    base = f"{d:%a %d %b}" + (f" {d:%Y}" if year else "")
    return f"{base}, {hour}:{d:%M} {d:%p}"


def fmt_input(ts):
    return to_dt(ts).strftime("%Y-%m-%dT%H:%M")


def parse_input_dt(text):
    """Parse a <input type=datetime-local> value as local (IST) time."""
    text = (text or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=TZ).timestamp())
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS members(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    bio TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS offers(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mentor_id INTEGER NOT NULL REFERENCES members(id),
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    level TEXT NOT NULL CHECK(level IN ('Beginner','Intermediate','Advanced')),
    duration INTEGER NOT NULL CHECK(duration IN (30,60)),
    cost INTEGER NOT NULL CHECK(cost BETWEEN 1 AND 5),
    rating_sum INTEGER NOT NULL DEFAULT 0,
    rating_count INTEGER NOT NULL DEFAULT 0,
    template TEXT,
    created_ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS slots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER NOT NULL REFERENCES offers(id),
    start_ts INTEGER NOT NULL,
    UNIQUE(offer_id, start_ts)
);
CREATE TABLE IF NOT EXISTS bookings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    slot_id INTEGER NOT NULL REFERENCES slots(id),
    offer_id INTEGER NOT NULL REFERENCES offers(id),
    learner_id INTEGER NOT NULL REFERENCES members(id),
    cost INTEGER NOT NULL,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('Booked','Completed','Cancelled')),
    rating INTEGER CHECK(rating BETWEEN 1 AND 5),
    refund INTEGER,
    created_ts INTEGER NOT NULL,
    cancelled_ts INTEGER,
    completed_ts INTEGER
);
-- one learner per slot: a slot can have only ONE non-cancelled booking
CREATE UNIQUE INDEX IF NOT EXISTS one_live_booking_per_slot
    ON bookings(slot_id) WHERE status <> 'Cancelled';
CREATE TABLE IF NOT EXISTS ledger(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL REFERENCES members(id),
    booking_id INTEGER REFERENCES bookings(id),
    kind TEXT NOT NULL CHECK(kind IN ('booking','refund','earning')),
    amount INTEGER NOT NULL,
    note TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def connect():
    con = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


@contextmanager
def tx(con):
    """One atomic transaction (all-or-nothing)."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


# --------------------------------------------------------------------------
# SERVICES - every rule of the platform lives here
# --------------------------------------------------------------------------
def balance_of(con, member_id):
    """Balance == starting credits + sum of ledger entries. Always."""
    s = con.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE member_id=?",
                    (member_id,)).fetchone()[0]
    return STARTING_CREDITS + s


def post_ledger(con, member_id, booking_id, kind, amount, note, ts=None):
    con.execute("INSERT INTO ledger(member_id,booking_id,kind,amount,note,ts) VALUES(?,?,?,?,?,?)",
                (member_id, booking_id, kind, amount, note, ts if ts is not None else now()))


def new_code(con):
    while True:
        code = "SS-" + uuid.uuid4().hex[:8].upper()
        if not con.execute("SELECT 1 FROM bookings WHERE code=?", (code,)).fetchone():
            return code


def refund_for(cost, start_ts, at=None):
    """2-hour rule. Returns (refund, is_full)."""
    at = now() if at is None else at
    if start_ts - at >= FULL_REFUND_WINDOW:
        return cost, True
    return cost // 2, False          # 50 %, rounded DOWN


def book_slot(con, learner_id, slot_id):
    """Book a slot. Raises RuleError with a clear message when blocked."""
    with tx(con):
        learner = con.execute("SELECT * FROM members WHERE id=?", (learner_id,)).fetchone()
        if learner is None:
            raise RuleError("Choose a member before booking.")
        row = con.execute(
            """SELECT s.id AS slot_id, s.start_ts, o.id AS offer_id, o.title, o.duration,
                      o.cost, o.mentor_id, m.name AS mentor_name
               FROM slots s JOIN offers o ON o.id=s.offer_id JOIN members m ON m.id=o.mentor_id
               WHERE s.id=?""", (slot_id,)).fetchone()
        if row is None:
            raise RuleError("That time slot does not exist.")
        t = now()

        # block 5: own offer
        if row["mentor_id"] == learner_id:
            raise RuleError("You cannot book your own offer.")
        # block 2a: slot in the past
        if row["start_ts"] <= t:
            raise RuleError(f"Slot unavailable: {fmt_dt(row['start_ts'])} has already started or is in the past.")
        # block 2b: slot already taken
        if con.execute("SELECT 1 FROM bookings WHERE slot_id=? AND status<>'Cancelled'",
                       (slot_id,)).fetchone():
            raise RuleError("Slot unavailable: this slot has already been booked by another learner.")
        # block 3: booking limit
        active = con.execute("SELECT COUNT(*) FROM bookings WHERE learner_id=? AND status='Booked'",
                             (learner_id,)).fetchone()[0]
        if active >= MAX_ACTIVE_BOOKINGS:
            raise RuleError(f"Booking limit reached: you already have {MAX_ACTIVE_BOOKINGS} active bookings. "
                            "Cancel one or wait for one to be completed.")
        # block 4: overlapping session
        new_end = row["start_ts"] + row["duration"] * 60
        clash = con.execute(
            """SELECT b.start_ts, o.title FROM bookings b JOIN offers o ON o.id=b.offer_id
               WHERE b.learner_id=? AND b.status='Booked' AND ?<b.end_ts AND ?>b.start_ts
               ORDER BY b.start_ts LIMIT 1""", (learner_id, row["start_ts"], new_end)).fetchone()
        if clash:
            raise RuleError(f"Time clash: you already have '{clash['title']}' at "
                            f"{fmt_dt(clash['start_ts'])}, which overlaps this slot.")
        # block 1: credits
        bal = balance_of(con, learner_id)
        if bal < row["cost"]:
            raise RuleError(f"Not enough credits: this session costs {row['cost']} credits "
                            f"but your balance is {bal}.")

        code = new_code(con)
        cur = con.execute(
            """INSERT INTO bookings(code,slot_id,offer_id,learner_id,cost,start_ts,end_ts,status,created_ts)
               VALUES(?,?,?,?,?,?,?, 'Booked', ?)""",
            (code, slot_id, row["offer_id"], learner_id, row["cost"], row["start_ts"], new_end, t))
        post_ledger(con, learner_id, cur.lastrowid, "booking", -row["cost"],
                    f"Booked {row['title']}", t)
        return code


def cancel_booking(con, learner_id, booking_id):
    """Cancel a Booked session. Returns (refund, cost, is_full)."""
    with tx(con):
        b = con.execute("SELECT b.*, o.title FROM bookings b JOIN offers o ON o.id=b.offer_id WHERE b.id=?",
                        (booking_id,)).fetchone()
        if b is None:
            raise RuleError("Session not found.")
        if b["learner_id"] != learner_id:
            raise RuleError("You can only cancel your own sessions.")
        if b["status"] != "Booked":
            raise RuleError(f"Not allowed: only Booked sessions can be cancelled. "
                            f"{b['code']} is already {b['status']}.")
        t = now()
        refund, full = refund_for(b["cost"], b["start_ts"], t)
        con.execute("UPDATE bookings SET status='Cancelled', refund=?, cancelled_ts=? WHERE id=?",
                    (refund, t, booking_id))      # frees the slot (unique index only covers live bookings)
        post_ledger(con, learner_id, booking_id, "refund", refund,
                    ("Full refund" if full else "50% refund (rounded down)") + f" for {b['title']}", t)
        return refund, b["cost"], full


def complete_booking(con, mentor_id, booking_id):
    """Mentor marks a Booked session Completed (only after its start time)."""
    with tx(con):
        b = con.execute(
            """SELECT b.*, o.title, o.mentor_id FROM bookings b
               JOIN offers o ON o.id=b.offer_id WHERE b.id=?""", (booking_id,)).fetchone()
        if b is None:
            raise RuleError("Session not found.")
        if b["mentor_id"] != mentor_id:
            raise RuleError("Only the mentor of this offer can complete the session.")
        if b["status"] == "Cancelled":
            raise RuleError(f"Not allowed: {b['code']} was cancelled, so it cannot be marked Completed.")
        if b["status"] == "Completed":
            raise RuleError(f"{b['code']} is already Completed.")
        t = now()
        if t < b["start_ts"]:
            raise RuleError(f"Not allowed yet: {b['code']} starts at {fmt_dt(b['start_ts'])}. "
                            "A session can be completed only after its start time.")
        con.execute("UPDATE bookings SET status='Completed', completed_ts=? WHERE id=?", (t, booking_id))
        post_ledger(con, mentor_id, booking_id, "earning", b["cost"],
                    f"Taught {b['title']}", t)
        return b["cost"], b["code"]


def rate_booking(con, learner_id, booking_id, rating_text):
    """Learner leaves ONE rating (1-5) on a Completed session."""
    with tx(con):
        b = con.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
        if b is None:
            raise RuleError("Session not found.")
        if b["learner_id"] != learner_id:
            raise RuleError("You can only rate your own sessions.")
        if b["status"] != "Completed":
            raise RuleError(f"You can rate a session only after it is Completed ({b['code']} is {b['status']}).")
        if b["rating"] is not None:
            raise RuleError(f"{b['code']} has already been rated ({b['rating']}/5). Only one rating is allowed.")
        try:
            rating = int(str(rating_text).strip())
        except ValueError:
            raise RuleError("Rating must be a whole number from 1 to 5.")
        if not 1 <= rating <= 5:
            raise RuleError("Rating must be a whole number from 1 to 5.")
        con.execute("UPDATE bookings SET rating=? WHERE id=?", (rating, booking_id))
        con.execute("UPDATE offers SET rating_sum=rating_sum+?, rating_count=rating_count+1 WHERE id=?",
                    (rating, b["offer_id"]))
        return rating


def validate_slots(con, mentor_id, duration, raw_slots, existing_for_offer=None):
    """Returns (errors, [start_ts...]). raw_slots = list of (label_no, text); blanks ignored."""
    errors, stamps = [], []
    t = now()
    horizon = t + SLOT_HORIZON_DAYS * 86400
    filled = [(n, txt) for n, txt in raw_slots if (txt or "").strip()]
    if not filled:
        errors.append("Add at least one time slot.")
        return errors, stamps
    mine = con.execute(
        """SELECT s.start_ts, o.duration, o.title FROM slots s JOIN offers o ON o.id=s.offer_id
           WHERE o.mentor_id=? AND s.start_ts > ?""", (mentor_id, t - 86400)).fetchall()
    chosen = []   # (n, start, end)
    for n, txt in filled:
        ts = parse_input_dt(txt)
        if ts is None:
            errors.append(f"Time slot {n}: enter a valid date and time.")
            continue
        if ts <= t:
            errors.append(f"Time slot {n}: must be in the future.")
            continue
        if ts > horizon:
            errors.append(f"Time slot {n}: must be within the next {SLOT_HORIZON_DAYS} days.")
            continue
        end = ts + duration * 60
        bad = False
        for m, s2, e2 in chosen:
            if ts < e2 and end > s2:
                errors.append(f"Time slot {n} overlaps time slot {m}.")
                bad = True
                break
        if bad:
            continue
        for r in mine:
            if ts < r["start_ts"] + r["duration"] * 60 and end > r["start_ts"]:
                errors.append(f"Time slot {n} clashes with your other offer '{r['title']}' "
                              f"at {fmt_dt(r['start_ts'])}.")
                bad = True
                break
        if bad:
            continue
        chosen.append((n, ts, end))
        stamps.append(ts)
    return errors, stamps


def create_offer(con, mentor_id, data):
    """Returns (offer_id, errors). Nothing is saved when errors is non-empty."""
    errors = []
    title = " ".join((data.get("title") or "").split())
    if not title:
        errors.append("Title is required.")
    elif not 3 <= len(title) <= 60:
        errors.append("Title must be between 3 and 60 characters.")
    category = (data.get("category") or "").strip()
    if category not in CATEGORIES:
        errors.append("Choose a category from the list.")
    level = (data.get("level") or "").strip()
    if level not in LEVELS:
        errors.append("Choose a level: Beginner, Intermediate or Advanced.")
    try:
        duration = int((data.get("duration") or "").strip())
    except ValueError:
        duration = 0
    if duration not in DURATIONS:
        errors.append("Duration must be 30 or 60 minutes.")
    cost_txt = (data.get("cost") or "").strip()
    cost = int(cost_txt) if re.fullmatch(r"[0-9]+", cost_txt) else 0
    if not MIN_COST <= cost <= MAX_COST:
        errors.append(f"Credit cost must be a whole number from {MIN_COST} to {MAX_COST}.")
    raw = [(i, data.get(f"slot{i}", "")) for i in range(1, 6)]
    with tx(con):
        if con.execute("SELECT 1 FROM members WHERE id=?", (mentor_id,)).fetchone() is None:
            errors.append("Choose a member first.")
        slot_errors, stamps = validate_slots(con, mentor_id, duration if duration in DURATIONS else 60, raw)
        errors += slot_errors
        if errors:
            return None, errors
        cur = con.execute(
            """INSERT INTO offers(mentor_id,title,category,level,duration,cost,created_ts)
               VALUES(?,?,?,?,?,?,?)""", (mentor_id, title, category, level, duration, cost, now()))
        for ts in stamps:
            con.execute("INSERT INTO slots(offer_id,start_ts) VALUES(?,?)", (cur.lastrowid, ts))
        return cur.lastrowid, []


def add_slot(con, mentor_id, offer_id, text):
    with tx(con):
        offer = con.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()
        if offer is None or offer["mentor_id"] != mentor_id:
            raise RuleError("You can only add slots to your own offers.")
        if not (text or "").strip():
            raise RuleError("Choose a date and time for the new slot.")
        errors, stamps = validate_slots(con, mentor_id, offer["duration"], [(1, text)])
        if errors:
            raise RuleError(errors[0].replace("Time slot 1: ", "New slot: ").replace("Time slot 1", "New slot"))
        if con.execute("SELECT 1 FROM slots WHERE offer_id=? AND start_ts=?", (offer_id, stamps[0])).fetchone():
            raise RuleError("That slot already exists on this offer.")
        con.execute("INSERT INTO slots(offer_id,start_ts) VALUES(?,?)", (offer_id, stamps[0]))


def add_member(con, name):
    name = " ".join((name or "").split())
    if not 2 <= len(name) <= 40:
        raise RuleError("Member name must be 2 to 40 characters.")
    with tx(con):
        if con.execute("SELECT 1 FROM members WHERE name=?", (name,)).fetchone():
            raise RuleError(f"A member named '{name}' already exists.")
        cur = con.execute("INSERT INTO members(name,bio) VALUES(?,?)", (name, "New member"))
        return cur.lastrowid        # balance = STARTING_CREDITS + (empty ledger)


# --------------------------------------------------------------------------
# Queries used by the pages
# --------------------------------------------------------------------------
OPEN_SLOTS_SQL = """(SELECT COUNT(*) FROM slots s WHERE s.offer_id=o.id AND s.start_ts>?
        AND NOT EXISTS(SELECT 1 FROM bookings b WHERE b.slot_id=s.id AND b.status<>'Cancelled'))"""


def list_offers(con):
    rows = con.execute(
        f"""SELECT o.*, m.name AS mentor_name, {OPEN_SLOTS_SQL} AS open_slots
            FROM offers o JOIN members m ON m.id=o.mentor_id ORDER BY o.id""", (now(),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["avg"] = (r["rating_sum"] / r["rating_count"]) if r["rating_count"] else 0.0
        out.append(d)
    return out


def get_offer(con, offer_id):
    for o in list_offers(con):
        if o["id"] == offer_id:
            return o
    return None


def audit(con):
    """System-wide proof that no credit is created or lost."""
    members = con.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    issued = members * STARTING_CREDITS
    ledger_sum = con.execute("SELECT COALESCE(SUM(amount),0) FROM ledger").fetchone()[0]
    in_wallets = issued + ledger_sum
    held = con.execute("SELECT COALESCE(SUM(cost),0) FROM bookings WHERE status='Booked'").fetchone()[0]
    forfeited = con.execute("SELECT COALESCE(SUM(cost-refund),0) FROM bookings WHERE status='Cancelled'").fetchone()[0]
    return dict(members=members, issued=issued, in_wallets=in_wallets, held=held,
                forfeited=forfeited, ok=(in_wallets + held + forfeited == issued))


# --------------------------------------------------------------------------
# Demo data
# --------------------------------------------------------------------------
DEMO_MEMBERS = [
    ("Aarav Mehta", "Backend developer who loves teaching Python and SQL."),
    ("Priya Nair", "Polyglot and language-exchange regular."),
    ("Rohan Iyer", "Session guitarist and piano tutor."),
    ("Sara Khan", "UI designer, Figma power user."),
    ("Kabir Singh", "Maths olympiad alumnus and DSA coach."),
    ("Meera Das", "Productivity nerd: spreadsheets, notes, public speaking."),
]

# (mentor#, title, category, level, minutes, cost, rating_sum, rating_count, weekly template)
# template = list of [weekday (Mon=0), "HH:MM"]; None -> slots are created separately
DEMO_OFFERS = [
    (1, "Python for Absolute Beginners", "Programming", "Beginner", 60, 3, 46, 10, [[0, "17:00"], [2, "17:00"], [4, "10:00"]]),
    (1, "Git & GitHub in 30 Minutes", "Programming", "Beginner", 30, 1, 44, 10, [[1, "19:00"], [3, "19:00"], [5, "10:00"]]),
    (2, "Conversational Hindi Practice", "Languages", "Beginner", 60, 2, 48, 10, [[0, "18:00"], [3, "17:00"], [6, "11:00"]]),
    (2, "Spanish Basics: Greetings & Travel", "Languages", "Beginner", 30, 1, 21, 5, [[1, "18:00"], [4, "18:00"], [5, "12:00"]]),
    (3, "Guitar Chords for Beginners", "Music", "Beginner", 60, 3, 47, 10, [[0, "19:00"], [2, "10:00"], [5, "16:00"]]),
    (3, "Fingerstyle Guitar Techniques", "Music", "Advanced", 60, 5, 49, 10, [[2, "18:00"], [6, "17:00"]]),
    (4, "UI Design with Figma", "Design", "Intermediate", 60, 4, 45, 10, [[1, "17:00"], [3, "10:00"], [5, "11:00"]]),
    (4, "Logo Design Fundamentals", "Design", "Beginner", 30, 2, 20, 5, [[0, "10:00"], [4, "19:00"]]),
    (5, "Calculus Problem Clinic", "Academics", "Intermediate", 60, 4, 43, 10, [[1, "10:00"], [3, "18:00"], [6, "16:00"]]),
    (5, "Data Structures: Trees & Graphs", "Programming", "Advanced", 60, 5, 23, 5, [[2, "19:00"], [5, "17:00"]]),
    (5, "Statistics Crash Course", "Academics", "Intermediate", 30, 3, 21, 5, [[0, "12:00"], [4, "17:00"]]),
    (6, "Excel Shortcuts & Formulas", "Productivity", "Beginner", 30, 1, 41, 10, [[1, "11:00"], [3, "12:00"], [6, "10:00"]]),
    (6, "Effective Study & Note-Taking", "Productivity", "Beginner", 30, 2, 22, 5, [[2, "11:00"], [5, "18:00"]]),
    (6, "Presentation Skills Workshop", "Productivity", "Intermediate", 60, 3, 45, 10, [[3, "16:00"], [6, "18:00"]]),
    (1, "SQL Queries Masterclass", "Programming", "Intermediate", 60, 4, 47, 10, [[1, "16:00"], [4, "17:00"]]),
    (2, "French for Beginners", "Languages", "Beginner", 60, 2, 0, 0, [[2, "16:00"], [6, "12:00"]]),
    # fully booked demo offers (single slot, already taken)
    (3, "Piano Sight-Reading", "Music", "Intermediate", 60, 4, 24, 5, None),
    (2, "Mock Interview Practice", "Productivity", "Advanced", 60, 5, 24, 5, None),
]


def _slot(con, offer_id, start_ts):
    cur = con.execute("INSERT OR IGNORE INTO slots(offer_id,start_ts) VALUES(?,?)", (offer_id, start_ts))
    if cur.rowcount:
        return cur.lastrowid
    return con.execute("SELECT id FROM slots WHERE offer_id=? AND start_ts=?", (offer_id, start_ts)).fetchone()[0]


def _seed_session(con, offer_id, learner_id, start_ts, status, booked_ts, done_ts=None, rating=None):
    """Insert a historical/demo booking together with its ledger entries."""
    o = con.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()
    slot_id = _slot(con, offer_id, start_ts)
    cur = con.execute(
        """INSERT INTO bookings(code,slot_id,offer_id,learner_id,cost,start_ts,end_ts,status,rating,
                                created_ts,completed_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (new_code(con), slot_id, offer_id, learner_id, o["cost"], start_ts, start_ts + o["duration"] * 60,
         status, rating, booked_ts, done_ts))
    bid = cur.lastrowid
    post_ledger(con, learner_id, bid, "booking", -o["cost"], f"Booked {o['title']}", booked_ts)
    if status == "Completed":
        post_ledger(con, o["mentor_id"], bid, "earning", o["cost"], f"Taught {o['title']}", done_ts)
        if rating:
            con.execute("UPDATE offers SET rating_sum=rating_sum+?, rating_count=rating_count+1 WHERE id=?",
                        (rating, offer_id))
    return bid


def _ensure_slots_inner(con):
    """Rolling weekly timetable for demo offers: always slots over the next 7 days."""
    t = now()
    horizon = t + SLOT_HORIZON_DAYS * 86400
    today = to_dt(t).date()
    for o in con.execute("SELECT id, template FROM offers WHERE template IS NOT NULL").fetchall():
        pattern = json.loads(o["template"])
        for d in range(0, SLOT_HORIZON_DAYS + 2):
            day = today + timedelta(days=d)
            for wd, hhmm in pattern:
                if day.weekday() != wd:
                    continue
                hh, mm = (int(x) for x in hhmm.split(":"))
                ts = int(datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ).timestamp())
                if t < ts <= horizon:
                    con.execute("INSERT OR IGNORE INTO slots(offer_id,start_ts) VALUES(?,?)", (o["id"], ts))


_last_refresh = 0


def ensure_slots(con, force=False):
    global _last_refresh
    if not force and time.time() - _last_refresh < 300:
        return
    _last_refresh = time.time()
    with tx(con):
        _ensure_slots_inner(con)


def seed(con):
    """Fill an empty database with demo members, offers, slots and history."""
    t = now()
    day = 86400
    with tx(con):
        ids = []
        for name, bio in DEMO_MEMBERS:
            ids.append(con.execute("INSERT INTO members(name,bio) VALUES(?,?)", (name, bio)).lastrowid)
        offer_ids = []
        for mentor, title, cat, lvl, dur, cost, rs, rc, tpl in DEMO_OFFERS:
            cur = con.execute(
                """INSERT INTO offers(mentor_id,title,category,level,duration,cost,rating_sum,rating_count,
                                      template,created_ts) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (ids[mentor - 1], title, cat, lvl, dur, cost, rs, rc,
                 json.dumps(tpl) if tpl else None, t))
            offer_ids.append(cur.lastrowid)
        O = {title: oid for (mentor, title, *_), oid in zip(DEMO_OFFERS, offer_ids)}
        aarav, priya, rohan, sara, kabir, meera = ids

        _ensure_slots_inner(con)

        # quick-test slots (so refunds / clashes can be tried at any time of day)
        near = (t // 60) * 60
        _slot(con, O["Python for Absolute Beginners"], near + 3600)           # starts in 1 h  -> 50% refund
        _slot(con, O["Python for Absolute Beginners"], near + 5 * 3600)       # starts in 5 h  -> full refund
        _slot(con, O["Conversational Hindi Practice"], near + 5 * 3600 + 900)  # overlaps the 5 h slot above
        _slot(con, O["Guitar Chords for Beginners"], near + 2 * 3600 + 1800)  # starts in 2.5 h

        # fully booked offers
        _seed_session(con, O["Piano Sight-Reading"], meera, near + 2 * day, "Booked", t - 3600)
        _seed_session(con, O["Mock Interview Practice"], kabir, near + 3 * day, "Booked", t - 1800)

        # sessions that already started -> a mentor can complete them right away
        _seed_session(con, O["Python for Absolute Beginners"], priya, near - 3 * 3600, "Booked", t - 2 * day)
        _seed_session(con, O["Git & GitHub in 30 Minutes"], sara, near - 90 * 60, "Booked", t - day)

        # history: one completed + unrated, one completed + rated
        _seed_session(con, O["Conversational Hindi Practice"], sara, near - 2 * day, "Completed",
                      t - 3 * day, done_ts=t - 2 * day + 4000)
        _seed_session(con, O["Calculus Problem Clinic"], rohan, near - 4 * day, "Completed",
                      t - 5 * day, done_ts=t - 4 * day + 4000, rating=5)
        con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('seeded',?)", (str(t),))


def init_db():
    con = connect()
    try:
        con.executescript(SCHEMA)
        if con.execute("SELECT value FROM meta WHERE key='seeded'").fetchone() is None:
            seed(con)
        ensure_slots(con, force=True)
    finally:
        con.close()


def reset_demo(con):
    with tx(con):
        for table in ("ledger", "bookings", "slots", "offers", "members", "meta"):
            con.execute(f"DELETE FROM {table}")
        con.execute("DELETE FROM sqlite_sequence")
    seed(con)
    ensure_slots(con, force=True)


# --------------------------------------------------------------------------
# HTML helpers
# --------------------------------------------------------------------------
def e(x):
    return html.escape(str(x), quote=True)


STYLE = """
:root{--bg:#f1f3fa;--surface:#fff;--ink:#161d36;--muted:#586080;--line:#dbe0ef;--brand:#3140d4;--brand-ink:#fff;
--brand-soft:#e6e9ff;--coin:#f6b500;--coin-ink:#3a2a00;--ok:#14733f;--okbg:#e2f5ea;--err:#b42318;--errbg:#fdebe9;
--warn:#8a5600;--warnbg:#fff2d3;--info:#264fa8;--infobg:#e5eeff;--shadow:0 1px 2px rgba(22,29,54,.06),0 8px 24px rgba(22,29,54,.07)}
@media (prefers-color-scheme:dark){:root{--bg:#0d1122;--surface:#161b33;--ink:#e8ebfa;--muted:#a1a9cc;--line:#2a3157;
--brand:#8f9bff;--brand-ink:#0d1122;--brand-soft:#232a52;--coin:#ffc933;--coin-ink:#2e2100;--ok:#74e0a3;--okbg:#10301f;
--err:#ff9d93;--errbg:#3a1613;--warn:#ffd27a;--warnbg:#382a09;--info:#9cbcff;--infobg:#17264d;--shadow:none}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 "DM Sans",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
h1,h2,h3{font-family:"Bricolage Grotesque","DM Sans",system-ui,sans-serif;line-height:1.15;margin:0 0 .5em;letter-spacing:-.01em}
h1{font-size:clamp(2rem,5vw,3.4rem);font-weight:800}h2{font-size:1.5rem;font-weight:700}h3{font-size:1.1rem;font-weight:700}
a{color:var(--brand)}p{margin:0 0 1em}
.wrap{max-width:1120px;margin:0 auto;padding:0 18px}
.top{background:var(--surface);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
.bar{display:flex;flex-wrap:wrap;align-items:center;gap:10px 18px;padding-top:10px;padding-bottom:10px}
.brand{font-family:"Bricolage Grotesque",sans-serif;font-weight:800;font-size:1.35rem;text-decoration:none;color:var(--ink);display:flex;align-items:center;gap:8px}
.mark{display:inline-grid;place-items:center;width:30px;height:30px;border-radius:50%;background:var(--coin);color:var(--coin-ink);font-size:1rem}
.idtag{font-size:.85rem;color:var(--muted);background:var(--brand-soft);padding:3px 10px;border-radius:999px}
.idtag b{color:var(--ink)}
.switch{margin-left:auto;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.switch label{font-size:.85rem;color:var(--muted)}
nav.main{border-top:1px solid var(--line)}
nav.main .wrap{display:flex;gap:4px;overflow-x:auto;padding-top:6px;padding-bottom:6px}
nav.main a{white-space:nowrap;text-decoration:none;color:var(--ink);padding:8px 14px;border-radius:999px;font-weight:600;font-size:.95rem}
nav.main a:hover{background:var(--brand-soft)}
nav.main a.on{background:var(--brand);color:var(--brand-ink)}
nav.main .bal{margin-left:auto}
main{padding:26px 0 50px}
.coin{display:inline-flex;align-items:center;gap:6px;background:var(--coin);color:var(--coin-ink);font-weight:700;border-radius:999px;padding:2px 11px;font-size:.9rem;white-space:nowrap}
.coin::before{content:"";width:.7em;height:.7em;border-radius:50%;border:2px solid var(--coin-ink);opacity:.55}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:18px;box-shadow:var(--shadow)}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(290px,1fr))}
.row{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.spread{justify-content:space-between}
.muted{color:var(--muted)}.small{font-size:.88rem}
.badge{display:inline-block;font-size:.78rem;font-weight:600;padding:2px 9px;border-radius:6px;background:var(--brand-soft);color:var(--ink)}
.badge.Beginner{background:var(--okbg);color:var(--ok)}.badge.Intermediate{background:var(--infobg);color:var(--info)}
.badge.Advanced{background:var(--warnbg);color:var(--warn)}
.badge.Booked{background:var(--infobg);color:var(--info)}.badge.Completed{background:var(--okbg);color:var(--ok)}
.badge.Cancelled{background:var(--errbg);color:var(--err)}.badge.full{background:var(--errbg);color:var(--err)}
.badge.open{background:var(--okbg);color:var(--ok)}.badge.mine{background:var(--coin);color:var(--coin-ink)}
.badge.past,.badge.taken{background:var(--line);color:var(--muted)}
.btn,button{font:inherit;font-weight:700;cursor:pointer;border:2px solid var(--brand);background:var(--brand);color:var(--brand-ink);
padding:8px 16px;border-radius:999px;text-decoration:none;display:inline-block;line-height:1.2}
.btn:hover,button:hover{filter:brightness(1.08)}
.btn.ghost,button.ghost{background:transparent;color:var(--brand)}
.btn.quiet,button.quiet{background:transparent;color:var(--muted);border-color:var(--line)}
.btn.disabled{background:var(--line);border-color:var(--line);color:var(--muted);cursor:not-allowed;filter:none}
.btn.small,button.small{padding:5px 12px;font-size:.88rem}
:focus-visible{outline:3px solid var(--coin);outline-offset:2px}
input,select{font:inherit;color:var(--ink);background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:8px 10px;min-width:0}
label{font-weight:600;font-size:.92rem;display:block;margin-bottom:4px}
.field{margin-bottom:12px}.form-grid{display:grid;gap:12px 16px;grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}
.form-grid input,.form-grid select{width:100%}
.filters{display:grid;gap:12px;grid-template-columns:2fr 1fr 1fr 1.3fr auto;align-items:end}
.filters input,.filters select{width:100%}
.flash{border-radius:10px;padding:12px 16px;margin-bottom:18px;font-weight:600;border:1px solid transparent}
.flash.ok{background:var(--okbg);color:var(--ok);border-color:var(--ok)}
.flash.err{background:var(--errbg);color:var(--err);border-color:var(--err)}
.flash.info{background:var(--infobg);color:var(--info);border-color:var(--info)}
.errors{background:var(--errbg);color:var(--err);border:1px solid var(--err);border-radius:10px;padding:10px 16px;margin-bottom:14px}
.errors ul{margin:4px 0 0;padding-left:20px}
.empty{text-align:center;padding:34px 18px;color:var(--muted);border:2px dashed var(--line);border-radius:12px;background:var(--surface)}
.empty b{display:block;color:var(--ink);font-size:1.1rem;margin-bottom:4px}
table{border-collapse:collapse;width:100%}
th{text-align:left;font-size:.85rem;color:var(--muted);font-weight:600;padding:8px 10px;border-bottom:2px solid var(--line)}
td{padding:10px;border-bottom:1px solid var(--line);vertical-align:middle}
.tablewrap{overflow-x:auto}
.amt{font-weight:700;font-variant-numeric:tabular-nums}.amt.pos{color:var(--ok)}.amt.neg{color:var(--err)}
.hero{display:grid;gap:28px;grid-template-columns:1.5fr 1fr;align-items:center;padding:14px 0 30px}
.rollcard{background:var(--ink);color:var(--bg);border-radius:16px;padding:22px 24px;box-shadow:var(--shadow)}
.rollcard .lab{font-size:.85rem;opacity:.7}.rollcard .name{font-family:"Bricolage Grotesque",sans-serif;font-size:1.5rem;font-weight:700;margin:2px 0 14px}
.rollcard .roll{font-family:"Bricolage Grotesque",sans-serif;font-size:clamp(1.6rem,4.4vw,2.3rem);font-weight:800;letter-spacing:.04em;color:var(--coin)}
.big{font-family:"Bricolage Grotesque",sans-serif;font-size:3.2rem;font-weight:800;line-height:1}
.steps{counter-reset:s;list-style:none;padding:0;margin:0;display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}
.steps li{counter-increment:s;background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:16px 16px 16px 58px;position:relative}
.steps li::before{content:counter(s);position:absolute;left:14px;top:14px;width:32px;height:32px;border-radius:50%;background:var(--brand);color:var(--brand-ink);display:grid;place-items:center;font-weight:800}
.stats{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}
.stat{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:12px 16px}.stat b{font-size:1.6rem;display:block;font-family:"Bricolage Grotesque",sans-serif}
.section{margin-top:34px}
.sub{color:var(--muted);margin-top:-4px}
.offer h3{margin-bottom:4px}
.offer .meta{display:flex;flex-wrap:wrap;gap:6px 8px;margin:8px 0 12px;align-items:center}
.stars{color:var(--coin);font-weight:700}
.kv{display:grid;grid-template-columns:auto 1fr;gap:4px 14px}.kv dt{color:var(--muted)}.kv dd{margin:0;font-weight:600}
.ok-text{color:var(--ok);font-weight:700}.err-text{color:var(--err);font-weight:700}
footer{border-top:1px solid var(--line);padding:22px 0 34px;color:var(--muted);font-size:.9rem}
footer .wrap{display:flex;flex-wrap:wrap;gap:14px 28px;align-items:center;justify-content:space-between}
footer form{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.inline{display:inline}
@media (max-width:820px){.hero{grid-template-columns:1fr}.filters{grid-template-columns:1fr 1fr}.filters .wide{grid-column:1/-1}}
@media (max-width:720px){
.rt thead{display:none}.rt,.rt tbody,.rt tr,.rt td{display:block;width:100%}
.rt tr{border:1px solid var(--line);border-radius:12px;margin:0 0 12px;padding:6px 12px;background:var(--surface)}
.rt td{display:flex;justify-content:space-between;align-items:center;gap:14px;border:0;padding:6px 0;text-align:right}
.rt td::before{content:attr(data-label);font-weight:600;color:var(--muted);text-align:left;flex:0 0 38%}
.switch{margin-left:0;width:100%}.switch select{flex:1}
}
@media (max-width:520px){.filters{grid-template-columns:1fr}}
@media (prefers-reduced-motion:no-preference){.flash{animation:pop .25s ease-out}@keyframes pop{from{transform:translateY(-4px);opacity:0}to{transform:none;opacity:1}}}
"""

FONTS = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
         '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:wght@600;700;800'
         '&family=DM+Sans:wght@400;500;700&display=swap">')

NAV = [("/", "Home"), ("/marketplace", "Marketplace"), ("/wallet", "Wallet"),
       ("/sessions", "My Sessions"), ("/mentor", "Mentor Desk")]


def coin(n):
    return f'<span class="coin">{e(n)} credit{"s" if n != 1 else ""}</span>'


def stars(o):
    if not o["rating_count"]:
        return '<span class="muted">New - no ratings yet</span>'
    return f'<span class="stars" title="{o["avg"]:.2f} out of 5">&#9733; {o["avg"]:.1f}</span> <span class="muted small">({o["rating_count"]})</span>'


def level_badge(level):
    return f'<span class="badge {e(level)}">{e(level)}</span>'


def status_badge(status):
    return f'<span class="badge {e(status)}">{e(status)}</span>'


def hidden(**kw):
    return "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in kw.items())


def empty(title, text, action=""):
    return f'<div class="empty"><b>{e(title)}</b>{text}{action}</div>'


def page(ctx, title, body, active=""):
    member = ctx["member"]
    opts = "".join(
        f'<option value="{m["id"]}"{" selected" if m["id"] == member["id"] else ""}>{e(m["name"])} ({ctx["balances"][m["id"]]} cr)</option>'
        for m in ctx["members"])
    nav = "".join(f'<a href="{href}"{" class=on aria-current=page" if href == active else ""}>{label}</a>'
                  for href, label in NAV)
    flash = ""
    if ctx.get("flash"):
        f = ctx["flash"]
        flash = f'<div class="flash {e(f["k"])}" role="status">{e(f["t"])}</div>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)} - SkillSwap | {STUDENT_NAME} ({ROLL_NO})</title>
<meta name="description" content="SkillSwap: peer skill exchange paid in time credits. {STUDENT_NAME}, Roll No. {ROLL_NO}.">
{FONTS}
<style>{STYLE}</style></head><body>
<header class="top">
 <div class="wrap bar">
  <a class="brand" href="/"><span class="mark" aria-hidden="true">&#8644;</span>SkillSwap</a>
  <span class="idtag">{STUDENT_NAME}, Roll No. <b>{ROLL_NO}</b></span>
  <form class="switch" method="post" action="/switch">
   {hidden(next=ctx["here"])}
   <label for="member">Acting as</label>
   <select id="member" name="member_id">{opts}</select>
   <button class="small" type="submit">Switch member</button>
  </form>
 </div>
 <nav class="main" aria-label="Main"><div class="wrap">{nav}
  <span class="bal">{coin(ctx["balances"][member["id"]])}</span></div></nav>
</header>
<main><div class="wrap">{flash}{body}</div></main>
<footer><div class="wrap">
 <div>SkillSwap by <b>{STUDENT_NAME}</b>, Roll No. <b>{ROLL_NO}</b>. Teach one hour. Learn one hour. Keep every credit honest.<br>
 <span class="small">All times are shown in {e(TZ_LABEL)}. Sample data only: members and offers are fictional.</span></div>
 <form method="post" action="/members/new">
   <label for="newname" class="small" style="margin:0">Add a member ({STARTING_CREDITS} credits)</label>
   <input id="newname" name="name" placeholder="Name" autocomplete="off">
   <button class="small ghost" type="submit">Add</button>
 </form>
 <form method="post" action="/reset">
   <button class="small quiet" type="submit">Reset demo data</button>
 </form>
</div></footer>
</body></html>"""


# --------------------------------------------------------------------------
# Page views
# --------------------------------------------------------------------------
def offer_card(o, me):
    fully = o["open_slots"] == 0
    mine = o["mentor_id"] == me
    slots = ('<span class="badge full">Fully Booked</span>' if fully else
             f'<span class="badge open">{o["open_slots"]} open slot{"s" if o["open_slots"] != 1 else ""}</span>')
    if fully:
        action = '<span class="btn disabled" aria-disabled="true">Fully Booked</span>'
    else:
        action = f'<a class="btn" href="/offer/{o["id"]}">View slots &amp; book</a>'
    return f"""<article class="card offer">
 <div class="row spread"><span class="badge">{e(o["category"])}</span>{coin(o["cost"])}</div>
 <h3 style="margin-top:10px"><a href="/offer/{o["id"]}" style="color:inherit;text-decoration:none">{e(o["title"])}</a></h3>
 <div class="muted">with {e(o["mentor_name"])}{' <span class="badge mine">Your offer</span>' if mine else ''}</div>
 <div class="meta">{level_badge(o["level"])}<span class="badge">{o["duration"]} min</span>{stars(o)}</div>
 <div class="row spread">{slots}{action}</div></article>"""


def view_home(ctx, con):
    me = ctx["member"]["id"]
    offers = list_offers(con)
    done = con.execute("SELECT COUNT(*) FROM bookings WHERE status='Completed'").fetchone()[0]
    lead = con.execute(
        """SELECT m.name, COUNT(*) c FROM bookings b JOIN offers o ON o.id=b.offer_id
           JOIN members m ON m.id=o.mentor_id WHERE b.status='Completed'
           GROUP BY m.id ORDER BY c DESC, m.name LIMIT 5""").fetchall()
    top = sorted([o for o in offers if o["open_slots"] and o["rating_count"]], key=lambda o: (-o["avg"], o["cost"]))[:3]
    cards = "".join(
        f"""<form class="card" method="post" action="/switch">{hidden(next="/marketplace", member_id=m["id"])}
        <h3>{e(m["name"])}</h3><p class="muted small">{e(m["bio"])}</p>
        <div class="row spread">{coin(ctx["balances"][m["id"]])}
        {'<span class="badge open">Active</span>' if m["id"] == me else ''}
        <button class="small {'ghost' if m['id'] == me else ''}" type="submit">Use this member</button></div></form>"""
        for m in ctx["members"])
    leader = ("".join(f'<tr><td>{e(r["name"])}</td><td><b>{r["c"]}</b> completed</td></tr>' for r in lead)
              or '<tr><td class="muted">No completed sessions yet.</td></tr>')
    return f"""
<section class="hero" aria-label="Landing">
 <div>
  <h1>Teach an hour.<br>Learn an hour.</h1>
  <p style="font-size:1.15rem;max-width:34em">SkillSwap is a peer exchange where students pay each other in <b>time credits</b>, not money.
  Every new member starts with {STARTING_CREDITS} credits. Teach to earn more, spend them to learn something new.</p>
  <div class="row"><a class="btn" href="/marketplace">Browse the marketplace</a>
  <a class="btn ghost" href="/wallet">Open my wallet</a></div>
 </div>
 <aside class="rollcard" aria-label="Submission details">
  <div class="lab">Submitted by</div><div class="name">{STUDENT_NAME}</div>
  <div class="lab">Roll number</div><div class="roll">{ROLL_NO}</div>
 </aside>
</section>
<div class="stats">
 <div class="stat"><b>{len(offers)}</b><span class="muted">skill offers</span></div>
 <div class="stat"><b>{len(ctx["members"])}</b><span class="muted">members</span></div>
 <div class="stat"><b>{done}</b><span class="muted">sessions completed</span></div>
 <div class="stat"><b>{ctx["balances"][me]}</b><span class="muted">credits for {e(ctx["member"]["name"])}</span></div>
</div>
<section class="section"><h2>Step 1: pick a member</h2>
 <p class="sub">There is no sign-in. Switch between demo members to test both sides of a session.</p>
 <div class="grid">{cards}</div></section>
<section class="section"><h2>How a session works</h2>
 <ol class="steps">
  <li><b>Browse</b><br><span class="muted">Search, filter and sort offers; pick one with open slots.</span></li>
  <li><b>Book</b><br><span class="muted">Credits leave your wallet at once and you get a booking ID.</span></li>
  <li><b>Manage</b><br><span class="muted">Cancel while Booked: full refund 2 h or more before, otherwise 50% (rounded down).</span></li>
  <li><b>Teach and review</b><br><span class="muted">The mentor completes the session after it starts, earns the credits, and you rate it once.</span></li>
 </ol></section>
<div class="grid section" style="grid-template-columns:repeat(auto-fit,minmax(320px,1fr))">
 <section><h2>Top-rated with open slots</h2>
  <div class="grid" style="grid-template-columns:1fr">{"".join(offer_card(o, me) for o in top) or empty("Nothing yet", "No rated offers have open slots.")}</div></section>
 <section><h2>Top mentors</h2><div class="card"><table><tbody>{leader}</tbody></table></div>
  <p class="muted small" style="margin-top:12px">Tip: the demo includes slots that start in about 1 hour and 5 hours,
  so you can try the 50% and full refund rules right away. <i>Reset demo data</i> (page footer) recreates them.</p></section>
</div>"""


def view_marketplace(ctx, con, q):
    me = ctx["member"]["id"]
    search = q.get("q", [""])[0].strip()
    category = q.get("category", [""])[0]
    level = q.get("level", [""])[0]
    sort = q.get("sort", ["featured"])[0]
    offers = list_offers(con)
    total = len(offers)
    res = offers
    if search:
        s = search.lower()
        res = [o for o in res if s in o["title"].lower() or s in o["mentor_name"].lower()]
    if category:
        res = [o for o in res if o["category"] == category]
    if level:
        res = [o for o in res if o["level"] == level]
    keys = {"cost_asc": lambda o: (o["cost"], -o["avg"], o["id"]),
            "cost_desc": lambda o: (-o["cost"], -o["avg"], o["id"]),
            "rating_desc": lambda o: (-o["avg"], o["cost"], o["id"]),
            "rating_asc": lambda o: (o["avg"], o["cost"], o["id"])}
    if sort in keys:
        res = sorted(res, key=keys[sort])
    else:
        sort = "featured"

    def opt(value, label, cur):
        return f'<option value="{e(value)}"{" selected" if value == cur else ""}>{e(label)}</option>'

    cat_opts = opt("", "All categories", category) + "".join(opt(c, c, category) for c in CATEGORIES)
    lvl_opts = opt("", "All levels", level) + "".join(opt(l, l, level) for l in LEVELS)
    sort_opts = "".join(opt(v, l, sort) for v, l in [
        ("featured", "Featured"), ("cost_asc", "Credit cost: low to high"), ("cost_desc", "Credit cost: high to low"),
        ("rating_desc", "Rating: high to low"), ("rating_asc", "Rating: low to high")])
    filtering = bool(search or category or level or sort != "featured")

    rec = ""
    if not filtering:
        cats = [r[0] for r in con.execute(
            """SELECT o.category FROM bookings b JOIN offers o ON o.id=b.offer_id WHERE b.learner_id=?
               GROUP BY o.category ORDER BY COUNT(*) DESC""", (me,)).fetchall()]
        booked = {r[0] for r in con.execute("SELECT offer_id FROM bookings WHERE learner_id=? AND status='Booked'", (me,))}
        picks = sorted([o for o in offers if o["category"] in cats and o["open_slots"] and o["mentor_id"] != me
                        and o["id"] not in booked], key=lambda o: (-o["avg"], o["cost"]))[:3]
        if picks:
            rec = (f'<section class="section" style="margin-top:0;margin-bottom:26px"><h2>Recommended for you</h2>'
                   f'<p class="sub">Because you have booked {e(", ".join(cats[:2]))} before.</p>'
                   f'<div class="grid">{"".join(offer_card(o, me) for o in picks)}</div></section>')

    if res:
        body_cards = f'<div class="grid">{"".join(offer_card(o, me) for o in res)}</div>'
    else:
        body_cards = empty("No offers match your search",
                           "Try a different word or clear a filter.<br><br>",
                           '<a class="btn ghost" href="/marketplace">Clear all filters</a>')
    return f"""
<h1 style="font-size:2.2rem">Skill marketplace</h1>
<p class="sub">Spend credits to learn. {total} offers from {len(ctx["members"])} members.</p>
{rec}
<form class="card filters" method="get" action="/marketplace" role="search">
 <div class="wide"><label for="q">Search title or mentor</label><input id="q" name="q" value="{e(search)}" placeholder="e.g. guitar or Priya"></div>
 <div><label for="category">Category</label><select id="category" name="category">{cat_opts}</select></div>
 <div><label for="level">Level</label><select id="level" name="level">{lvl_opts}</select></div>
 <div><label for="sort">Sort by</label><select id="sort" name="sort">{sort_opts}</select></div>
 <div><button type="submit">Apply</button></div>
</form>
<p class="muted" style="margin:14px 0" aria-live="polite">Showing <b>{len(res)}</b> of {total} offers.
 {'<a href="/marketplace">Clear filters</a>' if filtering else ''}</p>
{body_cards}"""


def view_offer(ctx, con, offer_id):
    o = get_offer(con, offer_id)
    if o is None:
        return None
    me = ctx["member"]["id"]
    t = now()
    slots = con.execute(
        """SELECT s.id, s.start_ts, b.learner_id, b.status AS bstatus
           FROM slots s LEFT JOIN bookings b ON b.slot_id=s.id AND b.status<>'Cancelled'
           WHERE s.offer_id=? AND s.start_ts > ? ORDER BY s.start_ts""", (offer_id, t - 86400)).fetchall()
    active = con.execute("SELECT COUNT(*) FROM bookings WHERE learner_id=? AND status='Booked'", (me,)).fetchone()[0]
    fully = o["open_slots"] == 0
    rows = ""
    for s in slots:
        if s["start_ts"] <= t:
            state, label = "past", "Past"
        elif s["learner_id"] is not None:
            state, label = "taken", "Booked by you" if s["learner_id"] == me else "Taken"
        else:
            state, label = "open", "Open"
        if fully:
            action = '<span class="muted small">Not available</span>'
        else:
            cls = "" if state == "open" else "ghost quiet"
            action = (f'<form class="inline" method="post" action="/book">{hidden(slot_id=s["id"], back=f"/offer/{offer_id}")}'
                      f'<button class="small {cls}" type="submit">Book this slot</button></form>')
        rows += (f'<tr><td data-label="When"><b>{e(fmt_dt(s["start_ts"]))}</b></td>'
                 f'<td data-label="Length">{o["duration"]} min</td>'
                 f'<td data-label="Status"><span class="badge {state}">{label}</span></td>'
                 f'<td data-label="">{action}</td></tr>')
    table = (f'<div class="tablewrap"><table class="rt"><thead><tr><th>When</th><th>Length</th><th>Status</th><th></th></tr></thead>'
             f'<tbody>{rows}</tbody></table></div>') if rows else empty("No time slots", "This offer has no slots in the next 7 days.")
    notes = ""
    if o["mentor_id"] == me:
        notes += '<div class="flash info">This is your own offer. You cannot book it, but you can manage it in the Mentor Desk.</div>'
    if fully:
        notes += '<div class="flash err">Fully Booked: every slot is taken or has already started.</div>'
    return f"""
<p><a href="/marketplace">&larr; Back to marketplace</a></p>
<div class="card">
 <div class="row spread"><span class="badge">{e(o["category"])}</span>{coin(o["cost"])}</div>
 <h1 style="font-size:2rem;margin-top:10px">{e(o["title"])}</h1>
 <dl class="kv">
  <dt>Mentor</dt><dd>{e(o["mentor_name"])}</dd><dt>Level</dt><dd>{level_badge(o["level"])}</dd>
  <dt>Duration</dt><dd>{o["duration"]} minutes</dd><dt>Rating</dt><dd>{stars(o)}</dd>
  <dt>Open slots</dt><dd>{'<span class="badge full">Fully Booked</span>' if fully else o["open_slots"]}</dd>
 </dl>
</div>
<section class="section"><h2>Time slots</h2>
 <p class="sub">You have {ctx["balances"][me]} credits and {active} of {MAX_ACTIVE_BOOKINGS} active bookings.
 Each slot takes one learner.</p>{notes}{table}</section>"""


def view_confirmation(ctx, con, code):
    b = con.execute(
        """SELECT b.*, o.title, o.duration, m.name AS mentor_name FROM bookings b
           JOIN offers o ON o.id=b.offer_id JOIN members m ON m.id=o.mentor_id WHERE b.code=?""", (code,)).fetchone()
    if b is None or b["learner_id"] != ctx["member"]["id"]:
        return None
    return f"""
<div class="card" style="max-width:640px;margin:0 auto">
 <div class="ok-text">Booking confirmed</div>
 <h1 style="font-size:2rem;margin:.2em 0">Booking ID <span style="color:var(--brand)">{e(b["code"])}</span></h1>
 <dl class="kv">
  <dt>Skill</dt><dd>{e(b["title"])}</dd><dt>Mentor</dt><dd>{e(b["mentor_name"])}</dd>
  <dt>When</dt><dd>{e(fmt_dt(b["start_ts"], True))} ({b["duration"]} min)</dd>
  <dt>Credits charged</dt><dd>{coin(b["cost"])}</dd>
  <dt>Status</dt><dd>{status_badge(b["status"])}</dd>
  <dt>New balance</dt><dd>{coin(ctx["balances"][ctx["member"]["id"]])}</dd>
 </dl>
 <p class="muted small" style="margin-top:14px">Cancel 2 hours or more before the start for a full refund; later gets 50% (rounded down).</p>
 <div class="row"><a class="btn" href="/sessions">Go to My Sessions</a><a class="btn ghost" href="/wallet">View ledger</a>
 <a class="btn ghost" href="/marketplace">Keep browsing</a></div>
</div>"""


def ledger_rows(con, member_id):
    rows = con.execute(
        """SELECT l.*, b.code, o.title FROM ledger l LEFT JOIN bookings b ON b.id=l.booking_id
           LEFT JOIN offers o ON o.id=b.offer_id WHERE l.member_id=? ORDER BY l.id""", (member_id,)).fetchall()
    run, out = STARTING_CREDITS, []
    for r in rows:
        run += r["amount"]
        d = dict(r)
        d["after"] = run
        out.append(d)
    return out


def view_wallet(ctx, con):
    me = ctx["member"]
    rows = ledger_rows(con, me["id"])
    bal = balance_of(con, me["id"])
    total = sum(r["amount"] for r in rows)
    names = {"booking": "Booking", "refund": "Refund", "earning": "Earning"}
    trs = ""
    for r in reversed(rows):
        cls = "pos" if r["amount"] > 0 else ("neg" if r["amount"] < 0 else "")
        sess = f'{e(r["code"])}<br><span class="muted small">{e(r["title"])}</span>' if r["code"] else "-"
        trs += (f'<tr><td data-label="Date">{e(fmt_dt(r["ts"], True))}</td><td data-label="Type"><b>{names[r["kind"]]}</b></td>'
                f'<td data-label="Session">{sess}</td><td data-label="Details">{e(r["note"])}</td>'
                f'<td data-label="Amount"><span class="amt {cls}">{r["amount"]:+d}</span></td>'
                f'<td data-label="Balance after"><span class="amt">{r["after"]}</span></td></tr>')
    table = (f'<div class="tablewrap"><table class="rt"><thead><tr><th>Date</th><th>Type</th><th>Session</th><th>Details</th>'
             f'<th>Amount</th><th>Balance after</th></tr></thead><tbody>{trs}</tbody></table></div>') if rows else empty(
        "No transactions yet", "Book a session or teach one to see entries here.<br><br>",
        '<a class="btn" href="/marketplace">Find a session</a>')
    a = audit(con)
    return f"""
<h1 style="font-size:2.2rem">{e(me["name"])}'s wallet</h1>
<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(280px,1fr))">
 <div class="card"><div class="muted">Current balance</div><div class="big">{bal}</div><div class="muted">credits</div></div>
 <div class="card"><div class="muted">Balance check</div>
  <p style="margin:.4em 0 0"><b>{STARTING_CREDITS}</b> starting + <b>{total:+d}</b> from {len(rows)} ledger entr{"y" if len(rows) == 1 else "ies"}
  = <b>{STARTING_CREDITS + total}</b></p>
  <p class="{'ok-text' if STARTING_CREDITS + total == bal else 'err-text'}" style="margin:.4em 0 0">
  {'&#10003; Matches the balance shown' if STARTING_CREDITS + total == bal else 'Mismatch'}</p></div>
 <div class="card"><div class="muted">Credits across SkillSwap</div>
  <p class="small" style="margin:.4em 0 0">{a["issued"]} issued = {a["in_wallets"]} in wallets + {a["held"]} held for booked sessions
  + {a["forfeited"]} kept from late cancellations.</p>
  <p class="{'ok-text' if a['ok'] else 'err-text'}" style="margin:.4em 0 0">{'&#10003; Every credit is accounted for' if a['ok'] else 'Audit mismatch'}</p></div>
</div>
<section class="section"><div class="row spread"><h2>Ledger</h2>
 <a class="btn small ghost" href="/wallet.csv">Export CSV</a></div>{table}</section>"""


def wallet_csv(con, member):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "type", "booking_id", "session", "details", "amount", "balance_after"])
    for r in ledger_rows(con, member["id"]):
        w.writerow([to_dt(r["ts"]).strftime("%Y-%m-%d %H:%M"), r["kind"], r["code"] or "", r["title"] or "",
                    r["note"], r["amount"], r["after"]])
    return buf.getvalue()


def view_sessions(ctx, con):
    me = ctx["member"]["id"]
    rows = con.execute(
        """SELECT b.*, o.title, m.name AS mentor_name FROM bookings b JOIN offers o ON o.id=b.offer_id
           JOIN members m ON m.id=o.mentor_id WHERE b.learner_id=?""", (me,)).fetchall()
    order = {"Booked": 0, "Completed": 1, "Cancelled": 2}
    rows = sorted(rows, key=lambda r: (order[r["status"]], r["start_ts"] if r["status"] == "Booked" else -r["start_ts"]))
    active = sum(1 for r in rows if r["status"] == "Booked")
    t = now()
    trs = ""
    for r in rows:
        back = hidden(booking_id=r["id"], back="/sessions")
        if r["status"] == "Booked":
            refund, full = refund_for(r["cost"], r["start_ts"], t)
            hint = (f'<span class="muted small">Cancel now: {"full" if full else "50%"} refund of {refund} credit{"s" if refund != 1 else ""}</span>')
            act = f'{hint}<br><form class="inline" method="post" action="/cancel">{back}<button class="small ghost" type="submit">Cancel session</button></form>'
        elif r["status"] == "Completed":
            if r["rating"] is None:
                act = (f'<form class="row inline" method="post" action="/rate">{back}'
                       f'<label for="r{r["id"]}" class="small" style="margin:0">Rate</label>'
                       f'<select id="r{r["id"]}" name="rating">' + "".join(f'<option value="{i}">{i} star{"s" if i > 1 else ""}</option>' for i in range(5, 0, -1)) +
                       '</select><button class="small" type="submit">Submit rating</button></form>')
            else:
                act = f'<span class="stars">{"&#9733;" * r["rating"]}{"&#9734;" * (5 - r["rating"])}</span> <span class="muted small">Rated {r["rating"]}/5 (one rating only)</span>'
            act += f'<br><form class="inline" method="post" action="/cancel">{back}<button class="small quiet" type="submit">Cancel</button></form>'
        else:
            act = (f'<span class="muted small">Refunded {r["refund"]} of {r["cost"]} credits</span><br>'
                   f'<form class="inline" method="post" action="/cancel">{back}<button class="small quiet" type="submit">Cancel</button></form>')
        trs += (f'<tr><td data-label="Booking ID"><b>{e(r["code"])}</b></td><td data-label="Skill">{e(r["title"])}</td>'
                f'<td data-label="Mentor">{e(r["mentor_name"])}</td><td data-label="Time">{e(fmt_dt(r["start_ts"]))}</td>'
                f'<td data-label="Credits">{coin(r["cost"])}</td><td data-label="Status">{status_badge(r["status"])}</td>'
                f'<td data-label="Actions">{act}</td></tr>')
    table = (f'<div class="tablewrap"><table class="rt"><thead><tr><th>Booking ID</th><th>Skill</th><th>Mentor</th><th>Time</th>'
             f'<th>Credits</th><th>Status</th><th>Actions</th></tr></thead><tbody>{trs}</tbody></table></div>') if rows else empty(
        "You have no sessions yet", "Book your first session from the marketplace.<br><br>",
        '<a class="btn" href="/marketplace">Browse offers</a>')
    return f"""
<h1 style="font-size:2.2rem">My sessions</h1>
<p class="sub">{e(ctx["member"]["name"])} has {active} of {MAX_ACTIVE_BOOKINGS} active bookings.
Cancel 2 hours or more before the start for a full refund, otherwise 50% (rounded down).</p>{table}"""


def view_mentor(ctx, con, errors=None, values=None):
    me = ctx["member"]
    values = values or {}
    t = now()
    offers = [o for o in list_offers(con) if o["mentor_id"] == me["id"]]
    bookings = con.execute(
        """SELECT b.*, o.title, l.name AS learner_name FROM bookings b JOIN offers o ON o.id=b.offer_id
           JOIN members l ON l.id=b.learner_id WHERE o.mentor_id=? ORDER BY b.start_ts, b.id""", (me["id"],)).fetchall()
    earned = con.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE member_id=? AND kind='earning'", (me["id"],)).fetchone()[0]

    def v(k, d=""):
        return e(values.get(k, d))

    def opts(items, key, default=""):
        cur = values.get(key, default)
        return "".join(f'<option value="{e(i)}"{" selected" if str(i) == str(cur) else ""}>{e(i)}</option>' for i in items)

    err = ""
    if errors:
        err = '<div class="errors" role="alert"><b>The offer was not created.</b><ul>' + "".join(f"<li>{e(x)}</li>" for x in errors) + "</ul></div>"
    lo, hi = fmt_input(t), fmt_input(t + SLOT_HORIZON_DAYS * 86400)
    slot_inputs = "".join(
        f'<div class="field"><label for="slot{i}">Time slot {i}{" (required)" if i == 1 else " (optional)"}</label>'
        f'<input id="slot{i}" name="slot{i}" type="datetime-local" min="{lo}" max="{hi}" value="{v(f"slot{i}")}"></div>'
        for i in range(1, 6))
    form = f"""<form class="card" method="post" action="/mentor/offer" novalidate>
 <h2>Create an offer</h2>{err}
 <div class="form-grid">
  <div><label for="title">Title</label><input id="title" name="title" value="{v("title")}" placeholder="e.g. Intro to Linux commands"></div>
  <div><label for="category">Category</label><select id="category" name="category"><option value="">Choose...</option>{opts(CATEGORIES, "category")}</select></div>
  <div><label for="level">Level</label><select id="level" name="level"><option value="">Choose...</option>{opts(LEVELS, "level")}</select></div>
  <div><label for="duration">Duration (minutes)</label><select id="duration" name="duration">{opts(DURATIONS, "duration", 60)}</select></div>
  <div><label for="cost">Credit cost ({MIN_COST} to {MAX_COST})</label><input id="cost" name="cost" type="number" min="{MIN_COST}" max="{MAX_COST}" value="{v("cost", 2)}"></div>
 </div>
 <h3 style="margin-top:14px">Time slots (next {SLOT_HORIZON_DAYS} days, {e(TZ_LABEL)})</h3>
 <div class="form-grid">{slot_inputs}</div>
 <button type="submit">Create offer</button></form>"""

    my_offers = ""
    for o in offers:
        sl = con.execute(
            """SELECT s.start_ts, b.status FROM slots s LEFT JOIN bookings b ON b.slot_id=s.id AND b.status<>'Cancelled'
               WHERE s.offer_id=? AND s.start_ts>? ORDER BY s.start_ts""", (o["id"], t - 86400)).fetchall()
        chips = " ".join(
            f'<span class="badge {"past" if s["start_ts"] <= t else ("taken" if s["status"] else "open")}">{e(fmt_dt(s["start_ts"]))}'
            f'{" (booked)" if s["status"] else ""}</span>' for s in sl) or '<span class="muted small">No slots</span>'
        my_offers += f"""<div class="card"><div class="row spread"><h3 style="margin:0">{e(o["title"])}</h3>{coin(o["cost"])}</div>
 <div class="meta row" style="margin:8px 0">{level_badge(o["level"])}<span class="badge">{e(o["category"])}</span><span class="badge">{o["duration"]} min</span>{stars(o)}
 {'<span class="badge full">Fully Booked</span>' if o["open_slots"] == 0 else f'<span class="badge open">{o["open_slots"]} open</span>'}</div>
 <div style="margin-bottom:10px">{chips}</div>
 <form class="row" method="post" action="/mentor/slot">{hidden(offer_id=o["id"])}
  <label for="ns{o["id"]}" class="small" style="margin:0">Add a slot</label>
  <input id="ns{o["id"]}" name="slot" type="datetime-local" min="{lo}" max="{hi}">
  <button class="small ghost" type="submit">Add slot</button></form></div>"""
    my_offers = my_offers or empty("You have no offers yet", "Use the form above to create your first one.")

    trs = ""
    for b in bookings:
        done = ('<span class="muted small">Completed</span>' if b["status"] == "Completed" else "")
        wait = ('<br><span class="muted small">not started yet</span>'
                if b["status"] == "Booked" and b["start_ts"] > t else "")
        btn_cls = "small" if b["status"] == "Booked" else "small quiet"
        btn = (f'<form class="inline" method="post" action="/mentor/complete">{hidden(booking_id=b["id"], back="/mentor")}'
               f'<button class="{btn_cls}" type="submit">Mark completed</button></form>') if b["status"] != "Completed" else done
        trs += (f'<tr><td data-label="Booking ID"><b>{e(b["code"])}</b></td><td data-label="Starts">{e(fmt_dt(b["start_ts"]))}</td>'
                f'<td data-label="Skill">{e(b["title"])}</td><td data-label="Learner">{e(b["learner_name"])}</td>'
                f'<td data-label="Credits">{coin(b["cost"])}</td><td data-label="Status">{status_badge(b["status"])}{wait}</td>'
                f'<td data-label="Action">{btn}</td></tr>')
    btable = (f'<div class="tablewrap"><table class="rt"><thead><tr><th>Booking ID</th><th>Starts</th><th>Skill</th><th>Learner</th>'
              f'<th>Credits</th><th>Status</th><th>Action</th></tr></thead><tbody>{trs}</tbody></table></div>') if bookings else empty(
        "No bookings on your offers yet", "When a learner books one of your slots it appears here, sorted by start time.")
    return f"""
<div class="row spread"><h1 style="font-size:2.2rem;margin:0">Mentor desk</h1>
 <div>Earned so far: {coin(earned)}</div></div>
<p class="sub">Acting as {e(me["name"])}. Credits reach your wallet when you mark a session Completed after it starts.</p>
<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(340px,1fr));align-items:start">
 <div>{form}</div>
 <div><h2>My offers</h2><div class="grid" style="grid-template-columns:1fr">{my_offers}</div></div>
</div>
<section class="section"><h2>Bookings on my offers</h2>
<p class="sub">Sorted by start time.</p>{btable}</section>"""


# --------------------------------------------------------------------------
# WSGI plumbing
# --------------------------------------------------------------------------
class Resp:
    def __init__(self, status="200 OK", body="", ctype="text/html; charset=utf-8", headers=None):
        self.status, self.ctype = status, ctype
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = list(headers or [])

    def cookie(self, name, value, max_age=31536000):
        self.headers.append(("Set-Cookie", f"{name}={value}; Path=/; Max-Age={max_age}; SameSite=Lax"))


def redirect(location, flash=None, member_id=None):
    r = Resp("303 See Other", "", headers=[("Location", location)])
    if flash:
        r.cookie("flash", quote(json.dumps({"k": flash[0], "t": flash[1]}), safe=""), 60)
    if member_id is not None:
        r.cookie("member", str(member_id))
    return r


def safe_next(path, default="/"):
    return path if path and path.startswith("/") and not path.startswith("//") else default


def get_cookies(environ):
    jar = cookies.SimpleCookie()
    try:
        jar.load(environ.get("HTTP_COOKIE", ""))
    except cookies.CookieError:
        pass
    return {k: m.value for k, m in jar.items()}


_lock = threading.Lock()
_inited = False


def handle(environ):
    global _inited
    if not _inited:
        with _lock:
            if not _inited:
                init_db()
                _inited = True
    method = environ["REQUEST_METHOD"]
    path = environ.get("PATH_INFO", "/") or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    q = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
    form = {}
    if method == "POST":
        try:
            n = min(int(environ.get("CONTENT_LENGTH") or 0), 65536)
        except ValueError:
            n = 0
        raw = environ["wsgi.input"].read(n).decode("utf-8", "replace") if n else ""
        form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
    if path == "/healthz":
        return Resp(body="ok", ctype="text/plain")

    con = connect()
    try:
        ensure_slots(con)
        jar = get_cookies(environ)
        members = con.execute("SELECT * FROM members ORDER BY id").fetchall()
        if not members:
            reset_demo(con)
            members = con.execute("SELECT * FROM members ORDER BY id").fetchall()
        member = next((m for m in members if str(m["id"]) == jar.get("member")), members[0])
        balances = {m["id"]: balance_of(con, m["id"]) for m in members}
        flash = None
        if jar.get("flash"):
            try:
                flash = json.loads(unquote(jar["flash"]))
            except ValueError:
                flash = None
        here = path + ("?" + environ["QUERY_STRING"] if environ.get("QUERY_STRING") else "")
        ctx = dict(member=member, members=members, balances=balances, flash=flash, here=here)
        mid = member["id"]

        def out(resp):
            if flash:
                resp.headers.append(("Set-Cookie", "flash=; Path=/; Max-Age=0"))
            if "member" not in jar or str(member["id"]) != jar.get("member"):
                resp.cookie("member", str(member["id"]))
            return resp

        def render(title, body, active, status="200 OK"):
            return out(Resp(status, page(ctx, title, body, active)))

        def not_found():
            return render("Not found", empty("Page not found", "That page does not exist.<br><br>",
                                             '<a class="btn" href="/">Go home</a>'), "", "404 Not Found")

        if method == "GET":
            if path == "/":
                return render("Home", view_home(ctx, con), "/")
            if path == "/marketplace":
                return render("Marketplace", view_marketplace(ctx, con, q), "/marketplace")
            m = re.fullmatch(r"/offer/(\d+)", path)
            if m:
                body = view_offer(ctx, con, int(m.group(1)))
                return render("Offer", body, "/marketplace") if body else not_found()
            m = re.fullmatch(r"/confirmation/(SS-[0-9A-F]{8})", path)
            if m:
                body = view_confirmation(ctx, con, m.group(1))
                return render("Booking confirmed", body, "/sessions") if body else not_found()
            if path == "/wallet":
                return render("Wallet", view_wallet(ctx, con), "/wallet")
            if path == "/wallet.csv":
                r = Resp(body=wallet_csv(con, member), ctype="text/csv; charset=utf-8",
                         headers=[("Content-Disposition", f'attachment; filename="ledger-{member["id"]}.csv"')])
                return out(r)
            if path == "/sessions":
                return render("My Sessions", view_sessions(ctx, con), "/sessions")
            if path == "/mentor":
                return render("Mentor Desk", view_mentor(ctx, con), "/mentor")
            return not_found()

        if method == "POST":
            back = safe_next(form.get("back"), "/")
            try:
                if path == "/switch":
                    new = con.execute("SELECT id, name FROM members WHERE id=?", (form.get("member_id", ""),)).fetchone()
                    if not new:
                        raise RuleError("That member does not exist.")
                    return redirect(safe_next(form.get("next"), "/"), ("info", f"Now acting as {new['name']}."), new["id"])
                if path == "/book":
                    code = book_slot(con, mid, int(form.get("slot_id", "0") or 0))
                    return redirect(f"/confirmation/{code}", ("ok", f"Session booked. Your booking ID is {code}."))
                if path == "/cancel":
                    refund, cost, full = cancel_booking(con, mid, int(form.get("booking_id", "0") or 0))
                    msg = (f"Session cancelled. Full refund: {refund} credit{'s' if refund != 1 else ''} returned and the slot is open again."
                           if full else
                           f"Session cancelled less than 2 hours before the start: 50% refund, {refund} of {cost} credits "
                           f"returned (rounded down). The slot is open again.")
                    return redirect(back, ("ok", msg))
                if path == "/rate":
                    r = rate_booking(con, mid, int(form.get("booking_id", "0") or 0), form.get("rating", ""))
                    return redirect(back, ("ok", f"Thanks! You rated the session {r}/5 and the offer's average was updated."))
                if path == "/mentor/offer":
                    oid, errors = create_offer(con, mid, form)
                    if errors:
                        return render("Mentor Desk", view_mentor(ctx, con, errors, form), "/mentor", "400 Bad Request")
                    return redirect("/mentor", ("ok", "Offer created and published to the marketplace."))
                if path == "/mentor/slot":
                    add_slot(con, mid, int(form.get("offer_id", "0") or 0), form.get("slot", ""))
                    return redirect("/mentor", ("ok", "Time slot added."))
                if path == "/mentor/complete":
                    amount, code = complete_booking(con, mid, int(form.get("booking_id", "0") or 0))
                    return redirect(back, ("ok", f"{code} marked Completed. {amount} credit{'s' if amount != 1 else ''} added to your wallet."))
                if path == "/members/new":
                    new_id = add_member(con, form.get("name", ""))
                    return redirect("/", ("ok", f"Member added with {STARTING_CREDITS} credits. You are now acting as them."), new_id)
                if path == "/reset":
                    reset_demo(con)
                    return redirect("/", ("ok", "Demo data restored to the starting state."), 1)
            except RuleError as ex:
                return redirect(back if path not in ("/switch", "/members/new", "/reset") else "/", ("err", str(ex)))
            except ValueError:
                return redirect(back, ("err", "That request was not valid. Please try again."))
            return not_found()
        return Resp("405 Method Not Allowed", "Method not allowed", "text/plain")
    finally:
        con.close()


def application(environ, start_response):
    try:
        r = handle(environ)
    except Exception:                                   # pragma: no cover
        traceback.print_exc()
        r = Resp("500 Internal Server Error",
                 "<h1>Something went wrong</h1><p>Please go back and try again.</p><p><a href='/'>Home</a></p>")
    headers = [("Content-Type", r.ctype), ("Content-Length", str(len(r.body))),
               ("Cache-Control", "no-store")] + r.headers
    start_response(r.status, headers)
    return [r.body]


app = application      # Vercel (and some other hosts) look for a WSGI object named "app"


def main():
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

    class Threaded(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    class Quiet(WSGIRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    port = int(os.environ.get("PORT", "8000"))
    init_db()
    print(f"SkillSwap ({STUDENT_NAME}, Roll No. {ROLL_NO}) running on http://localhost:{port}  db={DB_PATH}")
    make_server("0.0.0.0", port, application, server_class=Threaded, handler_class=Quiet).serve_forever()


if __name__ == "__main__":
    main()
