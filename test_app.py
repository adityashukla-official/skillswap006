"""Automated self-test for SkillSwap: python -m unittest -v test_app"""
import io
import os
import re
import tempfile
import unittest
from urllib.parse import urlencode

_tmp = tempfile.mkdtemp()
os.environ["SKILLSWAP_DB"] = os.path.join(_tmp, "test.db")
import app  # noqa: E402


def fresh():
    app.init_db()
    con = app.connect()
    app._clock_shift = 0
    app.reset_demo(con)
    return con


def mid(con, name):
    return con.execute("SELECT id FROM members WHERE name=?", (name,)).fetchone()[0]


def offer(con, title):
    return con.execute("SELECT * FROM offers WHERE title=?", (title,)).fetchone()


def future_slots(con, title):
    o = offer(con, title)
    return con.execute(
        """SELECT s.* FROM slots s WHERE s.offer_id=? AND s.start_ts>? AND NOT EXISTS
           (SELECT 1 FROM bookings b WHERE b.slot_id=s.id AND b.status<>'Cancelled') ORDER BY s.start_ts""",
        (o["id"], app.now())).fetchall()


def new_slot(con, title, start_ts):
    o = offer(con, title)
    cur = con.execute("INSERT OR IGNORE INTO slots(offer_id,start_ts) VALUES(?,?)", (o["id"], start_ts))
    return con.execute("SELECT id FROM slots WHERE offer_id=? AND start_ts=?", (o["id"], start_ts)).fetchone()[0]


def blocked(tc, fn, *a, text=""):
    with tc.assertRaises(app.RuleError) as cm:
        fn(*a)
    if text:
        tc.assertIn(text.lower(), str(cm.exception).lower())
    return str(cm.exception)


def reconcile(tc, con):
    for m in con.execute("SELECT id FROM members").fetchall():
        s = con.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE member_id=?", (m["id"],)).fetchone()[0]
        tc.assertEqual(app.balance_of(con, m["id"]), app.STARTING_CREDITS + s)
        tc.assertGreaterEqual(app.balance_of(con, m["id"]), 0)
    tc.assertTrue(app.audit(con)["ok"])


class Rules(unittest.TestCase):
    def setUp(self):
        self.con = fresh()
        c = self.con
        self.aarav, self.priya, self.rohan = mid(c, "Aarav Mehta"), mid(c, "Priya Nair"), mid(c, "Rohan Iyer")
        self.sara, self.kabir, self.meera = mid(c, "Sara Khan"), mid(c, "Kabir Singh"), mid(c, "Meera Das")
        self.t0 = app.now()

    def tearDown(self):
        reconcile(self, self.con)
        app._clock_shift = 0
        self.con.close()

    # ---- seed data ----------------------------------------------------
    def test_seed_has_12_plus_offers_with_valid_values(self):
        offers = app.list_offers(self.con)
        self.assertGreaterEqual(len(offers), 12)
        for o in offers:
            self.assertIn(o["level"], app.LEVELS)
            self.assertIn(o["duration"], (30, 60))
            self.assertTrue(1 <= o["cost"] <= 5)
        self.assertTrue(any(o["open_slots"] == 0 for o in offers))      # Fully Booked demo
        self.assertTrue(all(o["open_slots"] >= 1 for o in offers if o["title"] == "Python for Absolute Beginners"))
        for m in self.con.execute("SELECT id FROM members"):
            self.assertGreater(app.balance_of(self.con, m[0]), -1)
        # fresh member starts with exactly 10
        nid = app.add_member(self.con, "Test Newbie")
        self.assertEqual(app.balance_of(self.con, nid), 10)

    def test_every_offer_has_slots_in_next_7_days(self):
        for o in app.list_offers(self.con):
            if o["title"] in ("Piano Sight-Reading", "Mock Interview Practice"):
                continue
            self.assertGreaterEqual(o["open_slots"], 1, o["title"])

    # ---- booking -------------------------------------------------------
    def test_successful_booking_deducts_and_logs(self):
        s = future_slots(self.con, "Guitar Chords for Beginners")[0]
        before = app.balance_of(self.con, self.aarav)
        code = app.book_slot(self.con, self.aarav, s["id"])
        self.assertRegex(code, r"^SS-[0-9A-F]{8}$")
        self.assertEqual(app.balance_of(self.con, self.aarav), before - 3)
        row = self.con.execute("SELECT * FROM ledger WHERE member_id=? ORDER BY id DESC LIMIT 1", (self.aarav,)).fetchone()
        self.assertEqual((row["kind"], row["amount"]), ("booking", -3))
        # mentor NOT paid yet
        before_mentor = app.balance_of(self.con, self.rohan)
        self.assertEqual(before_mentor, app.balance_of(self.con, self.rohan))

    def test_unique_booking_ids(self):
        codes = {r[0] for r in self.con.execute("SELECT code FROM bookings")}
        self.assertEqual(len(codes), self.con.execute("SELECT COUNT(*) FROM bookings").fetchone()[0])

    def test_not_enough_credits(self):
        nid = app.add_member(self.con, "Poor Learner")
        fing = future_slots(self.con, "Fingerstyle Guitar Techniques")
        figma = future_slots(self.con, "UI Design with Figma")
        app.book_slot(self.con, nid, fing[0]["id"])                     # 5 -> balance 5
        # choose a figma slot that does not overlap the fingerstyle one
        ok = [s for s in figma if abs(s["start_ts"] - fing[0]["start_ts"]) >= 7200][0]
        app.book_slot(self.con, nid, ok["id"])                          # 4 -> balance 1
        self.assertEqual(app.balance_of(self.con, nid), 1)
        pres = [s for s in future_slots(self.con, "Calculus Problem Clinic")
                if all(abs(s["start_ts"] - x["start_ts"]) >= 7200 for x in (fing[0], ok))][0]
        msg = blocked(self, app.book_slot, self.con, nid, pres["id"], text="not enough credits")
        self.assertIn("1", msg)
        self.assertEqual(app.balance_of(self.con, nid), 1)              # nothing deducted

    def test_credits_exactly_4_cannot_buy_5(self):
        nid = app.add_member(self.con, "Four Credits")
        # spend 6: 3 + 3 -> 4 left
        a = future_slots(self.con, "Guitar Chords for Beginners")
        b = [s for s in future_slots(self.con, "Presentation Skills Workshop")
             if all(abs(s["start_ts"] - x["start_ts"]) >= 7200 for x in a[:1])]
        app.book_slot(self.con, nid, a[0]["id"])
        app.book_slot(self.con, nid, b[0]["id"])
        self.assertEqual(app.balance_of(self.con, nid), 4)
        f = [s for s in future_slots(self.con, "Fingerstyle Guitar Techniques")
             if all(abs(s["start_ts"] - x) >= 7200 for x in (a[0]["start_ts"], b[0]["start_ts"]))][0]
        blocked(self, app.book_slot, self.con, nid, f["id"], text="not enough credits")

    def test_own_offer_blocked(self):
        s = future_slots(self.con, "Python for Absolute Beginners")[0]
        blocked(self, app.book_slot, self.con, self.aarav, s["id"], text="own offer")

    def test_taken_slot_blocked(self):
        s = future_slots(self.con, "Guitar Chords for Beginners")[0]
        app.book_slot(self.con, self.aarav, s["id"])
        blocked(self, app.book_slot, self.con, self.priya, s["id"], text="slot unavailable")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM bookings WHERE slot_id=? AND status<>'Cancelled'", (s["id"],)).fetchone()[0], 1)

    def test_past_slot_blocked(self):
        o = offer(self.con, "Git & GitHub in 30 Minutes")
        past = self.con.execute("SELECT id FROM slots WHERE offer_id=? AND start_ts<?", (o["id"], app.now())).fetchone()
        sid = new_slot(self.con, "Git & GitHub in 30 Minutes", app.now() - 7200)
        blocked(self, app.book_slot, self.con, self.priya, sid, text="past")

    def test_booking_limit(self):
        nid = app.add_member(self.con, "Busy Learner")
        picks, used = [], []
        for title in ("Excel Shortcuts & Formulas", "Git & GitHub in 30 Minutes", "Spanish Basics: Greetings & Travel",
                      "Effective Study & Note-Taking", "Logo Design Fundamentals"):
            for s in future_slots(self.con, title):
                if all(abs(s["start_ts"] - u) >= 7200 for u in used):
                    picks.append(s["id"])
                    used.append(s["start_ts"])
                    break
        self.assertGreaterEqual(len(picks), 4)
        for sid in picks[:3]:
            app.book_slot(self.con, nid, sid)
        blocked(self, app.book_slot, self.con, nid, picks[3], text="booking limit reached")

    def test_overlap_blocked(self):
        base = ((app.now() // 3600) + 30) * 3600
        s1 = new_slot(self.con, "Python for Absolute Beginners", base)                       # 60 min
        s2 = new_slot(self.con, "Conversational Hindi Practice", base + 1800)                # overlaps half
        s3 = new_slot(self.con, "Conversational Hindi Practice", base + 3600)                # back-to-back: allowed
        app.book_slot(self.con, self.sara, s1)
        blocked(self, app.book_slot, self.con, self.sara, s2, text="time clash")
        app.book_slot(self.con, self.sara, s3)                                               # touching != overlapping

    def test_overlap_quick_demo_slots(self):
        py = [s for s in future_slots(self.con, "Python for Absolute Beginners")][:2]
        hindi = [s for s in future_slots(self.con, "Conversational Hindi Practice")]
        five_h = [s for s in py if s["start_ts"] - self.t0 > 4.5 * 3600][0]
        clash = [s for s in hindi if abs(s["start_ts"] - five_h["start_ts"]) == 900][0]
        app.book_slot(self.con, self.kabir, five_h["id"])
        blocked(self, app.book_slot, self.con, self.kabir, clash["id"], text="time clash")

    # ---- cancellation ---------------------------------------------------
    def _book_at(self, title, start, who):
        sid = new_slot(self.con, title, start)
        code = app.book_slot(self.con, who, sid)
        bid = self.con.execute("SELECT id FROM bookings WHERE code=?", (code,)).fetchone()[0]
        return sid, bid

    def test_cancel_5h_full_refund_and_slot_reopens(self):
        sid, bid = self._book_at("Python for Absolute Beginners", app.now() + 5 * 3600 + 60, self.sara)
        bal = app.balance_of(self.con, self.sara)
        refund, cost, full = app.cancel_booking(self.con, self.sara, bid)
        self.assertEqual((refund, cost, full), (3, 3, True))
        self.assertEqual(app.balance_of(self.con, self.sara), bal + 3)
        # slot reopens: somebody else can book it
        app.book_slot(self.con, self.kabir, sid)

    def test_cancel_1h_half_refund_rounded_down(self):
        sid, bid = self._book_at("Python for Absolute Beginners", app.now() + 3600 + 60, self.sara)
        bal = app.balance_of(self.con, self.sara)
        refund, cost, full = app.cancel_booking(self.con, self.sara, bid)
        self.assertEqual((refund, cost, full), (1, 3, False))
        self.assertEqual(app.balance_of(self.con, self.sara), bal + 1)
        self.assertEqual(self.con.execute("SELECT kind FROM ledger WHERE booking_id=? ORDER BY id DESC", (bid,)).fetchone()[0], "refund")

    def test_refund_rounding_table(self):
        t = 1_000_000
        self.assertEqual(app.refund_for(5, t + 3600, t), (2, False))
        self.assertEqual(app.refund_for(1, t + 3600, t), (0, False))
        self.assertEqual(app.refund_for(4, t + 3600, t), (2, False))
        self.assertEqual(app.refund_for(3, t + 7200, t), (3, True))       # exactly 2h = full
        self.assertEqual(app.refund_for(3, t + 7199, t), (1, False))

    def test_cancel_completed_or_cancelled_blocked(self):
        # seeded Completed session of Sara
        bid = self.con.execute("SELECT id FROM bookings WHERE learner_id=? AND status='Completed'", (self.sara,)).fetchone()[0]
        blocked(self, app.cancel_booking, self.con, self.sara, bid, text="only booked sessions")
        sid, bid2 = self._book_at("Python for Absolute Beginners", app.now() + 6 * 3600, self.sara)
        app.cancel_booking(self.con, self.sara, bid2)
        blocked(self, app.cancel_booking, self.con, self.sara, bid2, text="already cancelled")

    def test_cannot_cancel_someone_elses(self):
        sid, bid = self._book_at("Python for Absolute Beginners", app.now() + 6 * 3600, self.sara)
        blocked(self, app.cancel_booking, self.con, self.kabir, bid, text="your own")

    # ---- completion / mentor ---------------------------------------------
    def test_complete_before_start_blocked_after_start_pays_mentor(self):
        sid, bid = self._book_at("Python for Absolute Beginners", app.now() + 3 * 3600, self.sara)
        blocked(self, app.complete_booking, self.con, self.aarav, bid, text="after its start time")
        before = app.balance_of(self.con, self.aarav)
        self.assertEqual(before, app.balance_of(self.con, self.aarav))
        app._clock_shift = 3 * 3600 + 120                                   # time passes
        amount, _ = app.complete_booking(self.con, self.aarav, bid)
        self.assertEqual(amount, 3)
        self.assertEqual(app.balance_of(self.con, self.aarav), before + 3)
        led = self.con.execute("SELECT * FROM ledger WHERE member_id=? ORDER BY id DESC LIMIT 1", (self.aarav,)).fetchone()
        self.assertEqual((led["kind"], led["amount"], led["booking_id"]), ("earning", 3, bid))
        blocked(self, app.complete_booking, self.con, self.aarav, bid, text="already completed")

    def test_seeded_started_session_can_be_completed_by_mentor_only(self):
        bid = self.con.execute("SELECT id FROM bookings WHERE learner_id=? AND status='Booked' AND start_ts<?",
                               (self.priya, app.now())).fetchone()[0]
        blocked(self, app.complete_booking, self.con, self.kabir, bid, text="mentor")
        before = app.balance_of(self.con, self.aarav)
        app.complete_booking(self.con, self.aarav, bid)
        self.assertEqual(app.balance_of(self.con, self.aarav), before + 3)

    def test_cannot_complete_cancelled(self):
        sid, bid = self._book_at("Python for Absolute Beginners", app.now() + 6 * 3600, self.sara)
        app.cancel_booking(self.con, self.sara, bid)
        app._clock_shift = 7 * 3600
        blocked(self, app.complete_booking, self.con, self.aarav, bid, text="cancelled")
        # and mentor got nothing
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ledger WHERE booking_id=? AND kind='earning'", (bid,)).fetchone()[0], 0)

    def test_mentor_not_paid_on_booking(self):
        o = offer(self.con, "Guitar Chords for Beginners")
        before = app.balance_of(self.con, o["mentor_id"])
        app.book_slot(self.con, self.aarav, future_slots(self.con, "Guitar Chords for Beginners")[0]["id"])
        self.assertEqual(app.balance_of(self.con, o["mentor_id"]), before)

    # ---- rating --------------------------------------------------------
    def test_rating_once_and_average_updates(self):
        bid = self.con.execute("SELECT id FROM bookings WHERE learner_id=? AND status='Completed'", (self.sara,)).fetchone()[0]
        o = offer(self.con, "Conversational Hindi Practice")
        avg_before = o["rating_sum"] / o["rating_count"]
        app.rate_booking(self.con, self.sara, bid, "1")
        o2 = offer(self.con, "Conversational Hindi Practice")
        self.assertEqual(o2["rating_count"], o["rating_count"] + 1)
        self.assertNotEqual(o2["rating_sum"] / o2["rating_count"], avg_before)
        blocked(self, app.rate_booking, self.con, self.sara, bid, "5", text="already been rated")
        self.assertEqual(offer(self.con, "Conversational Hindi Practice")["rating_count"], o["rating_count"] + 1)

    def test_rating_validation(self):
        bid = self.con.execute("SELECT id FROM bookings WHERE learner_id=? AND status='Completed'", (self.sara,)).fetchone()[0]
        for bad in ("0", "6", "abc", "", "-1", "2.5"):
            blocked(self, app.rate_booking, self.con, self.sara, bid, bad, text="1 to 5")
        sid, bid2 = self._book_at("Python for Absolute Beginners", app.now() + 6 * 3600, self.sara)
        blocked(self, app.rate_booking, self.con, self.sara, bid2, "5", text="only after it is completed")

    # ---- create offers -------------------------------------------------
    def _form(self, **kw):
        base = dict(title="Intro to Linux", category="Programming", level="Beginner", duration="30", cost="2",
                    slot1=app.fmt_input(app.now() + 86400))
        base.update(kw)
        return base

    def test_create_offer_valid_and_visible(self):
        oid, errs = app.create_offer(self.con, self.meera, self._form())
        self.assertEqual(errs, [])
        o = app.get_offer(self.con, oid)
        self.assertEqual(o["open_slots"], 1)

    def test_create_offer_rejections(self):
        cases = [dict(slot1=""), dict(title=""), dict(title="  "), dict(title="ab"), dict(category=""), dict(category="Nope"),
                 dict(level=""), dict(duration="45"), dict(duration=""), dict(cost="0"), dict(cost="6"), dict(cost="x"),
                 dict(cost=""), dict(cost="-2"), dict(slot1="garbage"), dict(slot1=app.fmt_input(app.now() - 3600)),
                 dict(slot1=app.fmt_input(app.now() + 9 * 86400))]
        n = self.con.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
        for c in cases:
            oid, errs = app.create_offer(self.con, self.meera, self._form(**c))
            self.assertIsNone(oid, c)
            self.assertTrue(errs, c)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM offers").fetchone()[0], n)

    def test_overlapping_slots_in_one_offer_rejected(self):
        s1 = app.fmt_input(app.now() + 86400)
        s2 = app.fmt_input(app.now() + 86400 + 600)
        oid, errs = app.create_offer(self.con, self.meera, self._form(duration="60", slot1=s1, slot2=s2))
        self.assertIsNone(oid)

    def test_add_slot(self):
        o = offer(self.con, "Excel Shortcuts & Formulas")
        app.add_slot(self.con, self.meera, o["id"], app.fmt_input(app.now() + 3 * 86400 + 600))
        blocked(self, app.add_slot, self.con, self.kabir, o["id"], app.fmt_input(app.now() + 4 * 86400), text="own offers")
        blocked(self, app.add_slot, self.con, self.meera, o["id"], "", text="date and time")

    # ---- integrity ------------------------------------------------------
    def test_full_lifecycle_reconciles(self):
        self.sara = app.add_member(self.con, "Lifecycle Learner")
        _, b1 = self._book_at("Python for Absolute Beginners", app.now() + 6 * 3600, self.sara)
        _, b2 = self._book_at("Guitar Chords for Beginners", app.now() + 7 * 3600 + 3600 * 2, self.sara)
        _, b3 = self._book_at("Excel Shortcuts & Formulas", app.now() + 30 * 3600, self.sara)
        reconcile(self, self.con)
        app.cancel_booking(self.con, self.sara, b1)
        reconcile(self, self.con)
        app._clock_shift = 40 * 3600
        app.complete_booking(self.con, self.rohan, b2)
        app.complete_booking(self.con, self.meera, b3)
        app.rate_booking(self.con, self.sara, b2, "4")
        reconcile(self, self.con)

    def test_persistence_across_connections(self):
        s = future_slots(self.con, "Guitar Chords for Beginners")[0]
        code = app.book_slot(self.con, self.aarav, s["id"])
        self.con.close()
        con2 = app.connect()
        self.assertEqual(con2.execute("SELECT status FROM bookings WHERE code=?", (code,)).fetchone()[0], "Booked")
        self.assertEqual(app.balance_of(con2, self.aarav), 7)
        self.con = con2


# ---------------------------------------------------------------------------
# HTTP-level tests (through the real WSGI application)
# ---------------------------------------------------------------------------
class Client:
    def __init__(self):
        self.cookies = {}

    def req(self, method, path, form=None):
        qs = ""
        if "?" in path:
            path, qs = path.split("?", 1)
        body = urlencode(form or {}).encode()
        env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": qs, "CONTENT_LENGTH": str(len(body)),
               "wsgi.input": io.BytesIO(body), "HTTP_COOKIE": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        out = {}

        def sr(status, headers):
            out["status"], out["headers"] = status, headers

        data = b"".join(app.application(env, sr)).decode()
        for k, v in out["headers"]:
            if k == "Set-Cookie":
                name, val = v.split(";")[0].split("=", 1)
                if "Max-Age=0" in v:
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = val
        return out["status"], dict(out["headers"]), data

    def get(self, p):
        return self.req("GET", p)

    def post(self, p, form):
        return self.req("POST", p, form)

    def follow(self, r):
        st, h, _ = r
        assert st.startswith("303"), st
        return self.get(h["Location"])


class Http(unittest.TestCase):
    def setUp(self):
        self.con = fresh()
        self.c = Client()

    def tearDown(self):
        self.con.close()

    def test_landing_page_shows_roll_number_and_name(self):
        st, _, body = self.c.get("/")
        self.assertTrue(st.startswith("200"))
        self.assertIn("2601030006", body)
        self.assertIn("Aditya Shukla", body)

    def test_all_pages_ok_for_every_member(self):
        for m in self.con.execute("SELECT id FROM members").fetchall():
            self.c.follow(self.c.post("/switch", {"member_id": m["id"], "next": "/"}))
            for p in ("/", "/marketplace", "/wallet", "/wallet.csv", "/sessions", "/mentor", "/healthz"):
                st, _, body = self.c.get(p)
                self.assertTrue(st.startswith("200"), (p, st))
                if p not in ("/healthz", "/wallet.csv"):
                    self.assertIn("2601030006", body)
            oid = self.con.execute("SELECT id FROM offers").fetchone()[0]
            self.assertTrue(self.c.get(f"/offer/{oid}")[0].startswith("200"))
        self.assertTrue(self.c.get("/nope")[0].startswith("404"))
        self.assertTrue(self.c.get("/offer/99999")[0].startswith("404"))

    def test_marketplace_search_filter_sort_combined(self):
        _, _, body = self.c.get("/marketplace?q=guitar&category=Music&level=Beginner&sort=cost_asc")
        self.assertIn("Guitar Chords for Beginners", body)
        self.assertNotIn("Fingerstyle", body)                          # level filter
        self.assertNotIn("Python for Absolute", body)                  # search + category
        _, _, body = self.c.get("/marketplace?q=priya")                # mentor search
        self.assertIn("Conversational Hindi", body)
        self.assertNotIn("Guitar Chords", body)
        _, _, body = self.c.get("/marketplace?q=zzzz")
        self.assertIn("No offers match", body)
        _, _, body = self.c.get("/marketplace?sort=cost_desc")
        titles = re.findall(r'<h3 style="margin-top:10px"><a href="/offer/\d+"[^>]*>(.*?)</a>', body)
        costs = [self.con.execute("SELECT cost FROM offers WHERE title=?", (t.replace("&amp;", "&"),)).fetchone()[0] for t in titles]
        self.assertEqual(costs, sorted(costs, reverse=True))
        _, _, body = self.c.get("/marketplace?sort=rating_desc")
        titles = re.findall(r'<h3 style="margin-top:10px"><a href="/offer/\d+"[^>]*>(.*?)</a>', body)
        offs = {o["title"]: o for o in app.list_offers(self.con)}
        avgs = [offs[t.replace("&amp;", "&")]["avg"] for t in titles]
        self.assertEqual(avgs, sorted(avgs, reverse=True))
        _, _, body = self.c.get("/marketplace")
        self.assertIn("Fully Booked", body)

    def test_fully_booked_not_bookable_via_http(self):
        o = self.con.execute("SELECT id FROM offers WHERE title='Piano Sight-Reading'").fetchone()
        sid = self.con.execute("SELECT id FROM slots WHERE offer_id=?", (o["id"],)).fetchone()[0]
        _, _, body = self.c.get(f"/offer/{o['id']}")
        self.assertIn("Fully Booked", body)
        self.assertNotIn('action="/book"', body)
        st, h, _ = self.c.post("/book", {"slot_id": sid, "back": f"/offer/{o['id']}"})
        _, _, body = self.c.follow((st, h, ""))
        self.assertIn("Slot unavailable", body)

    def test_booking_flow_over_http_and_refresh(self):
        # act as Aarav and book Guitar slot
        self.c.post("/switch", {"member_id": 1, "next": "/"})
        s = future_slots(self.con, "Guitar Chords for Beginners")[0]
        st, h, _ = self.c.post("/book", {"slot_id": s["id"], "back": "/marketplace"})
        self.assertIn("/confirmation/SS-", h["Location"])
        st, _, body = self.c.follow((st, h, ""))
        self.assertIn("Booking confirmed", body)
        self.assertIn("Booking ID", body)
        _, _, wallet = self.c.get("/wallet")
        self.assertIn("-3", wallet)
        self.assertIn("matches the balance", wallet.lower())
        _, _, sess = self.c.get("/sessions")
        self.assertIn("Guitar Chords for Beginners", sess)
        # "refresh": a brand-new client (new browser) sees the same data
        c2 = Client()
        c2.post("/switch", {"member_id": 1, "next": "/"})
        self.assertIn("Guitar Chords for Beginners", c2.get("/sessions")[2])

    def test_error_messages_shown_over_http(self):
        self.c.post("/switch", {"member_id": 1, "next": "/"})
        own = future_slots(self.con, "Python for Absolute Beginners")[0]
        st, h, _ = self.c.post("/book", {"slot_id": own["id"], "back": "/offer/1"})
        _, _, body = self.c.follow((st, h, ""))
        self.assertIn("cannot book your own offer", body)
        self.assertIn('class="flash err"', body)

    def test_mentor_form_validation_http(self):
        self.c.post("/switch", {"member_id": 6, "next": "/"})
        st, _, body = self.c.post("/mentor/offer", {"title": "", "category": "", "level": "", "duration": "60", "cost": ""})
        self.assertTrue(st.startswith("400"))
        self.assertIn("Title is required", body)
        self.assertIn("Add at least one time slot", body)
        ok = {"title": "Zoom Etiquette", "category": "Productivity", "level": "Beginner", "duration": "30", "cost": "1",
              "slot1": app.fmt_input(app.now() + 2 * 86400)}
        r = self.c.post("/mentor/offer", ok)
        _, _, body = self.c.follow(r)
        self.assertIn("Offer created", body)
        self.assertIn("Zoom Etiquette", self.c.get("/marketplace")[2])

    def test_mentor_desk_sorted_by_start_time(self):
        self.c.post("/switch", {"member_id": 1, "next": "/"})
        _, _, body = self.c.get("/mentor")
        times = [int(x) for x in re.findall(r"data-label=\"Booking ID\"><b>(SS-[0-9A-F]+)", body) and
                 [self.con.execute("SELECT start_ts FROM bookings WHERE code=?", (c,)).fetchone()[0]
                  for c in re.findall(r'data-label="Booking ID"><b>(SS-[0-9A-F]+)', body)]]
        self.assertEqual(times, sorted(times))
        self.assertTrue(times)

    def test_csv_export_and_reset(self):
        self.c.post("/switch", {"member_id": 2, "next": "/"})
        st, h, body = self.c.get("/wallet.csv")
        self.assertIn("text/csv", h["Content-Type"])
        self.assertTrue(body.startswith("date,type"))
        s = future_slots(self.con, "Guitar Chords for Beginners")[0]
        self.c.post("/book", {"slot_id": s["id"], "back": "/"})
        self.c.follow(self.c.post("/reset", {}))
        _, _, wallet = self.c.get("/wallet")
        self.assertNotIn("Guitar Chords", wallet)


if __name__ == "__main__":
    unittest.main(verbosity=2)
