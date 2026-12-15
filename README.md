# SkillSwap - Peer Skill Exchange & Time-Credit Platform

**Aditya Shukla - Roll No. 2601030006** (shown on the landing page and in every page header/footer)

Pure Python: standard-library WSGI app + SQLite. No Flask, no JavaScript, no external packages
(`gunicorn` is only used as the production web server when deploying).

## Run locally
    python3 app.py                      # then open http://localhost:8000
    python3 -m unittest -v test_app     # 38 automated checks of the rules in the brief

## Deploy (public link, no sign-in)
**PythonAnywhere (free, keeps the database file permanently - recommended)**
1. Upload `app.py`, create a Web app -> Manual configuration (Python 3.10+).
2. In the WSGI file use:
       import sys; sys.path.insert(0, "/home/<username>/")
       from app import application
3. Reload. Your link is https://<username>.pythonanywhere.com

**Render / Railway (GitHub repo)**: Build `pip install -r requirements.txt`, Start
`gunicorn app:application --workers 1 --threads 8 --bind 0.0.0.0:$PORT`.
Free tiers use a temporary disk, so data resets when the service restarts or redeploys (it still survives page
refreshes). Attach a persistent disk and set `SKILLSWAP_DB=/data/skillswap.db` to keep it.

Optional env vars: `SKILLSWAP_DB`, `SKILLSWAP_TZ_MINUTES` (default 330 = IST), `SKILLSWAP_TZ_LABEL`.

## Where the rules live
All business rules are in the SERVICES section of `app.py` (book_slot, cancel_booking, complete_booking,
rate_booking, create_offer). The wallet balance is never stored: it is always 10 + SUM(ledger), so wallet and
ledger cannot disagree. Every action runs in one SQLite transaction and a unique partial index guarantees one
live booking per slot.

## Quick self-test
Use "Switch member" in the header. Demo slots starting in about 1 h and 5 h are created at start-up
(footer -> "Reset demo data" recreates them).
- Book: Sara -> Marketplace -> Guitar Chords for Beginners -> Book this slot.
- Blocked bookings: own offer, a taken slot, a 4th active booking, an overlapping time, too few credits.
- Refunds: book Python (5 h slot) and cancel = full; book the 1 h slot and cancel = 50% rounded down.
- Mentor: Aarav -> Mentor Desk -> Mark completed on Priya's already-started session (not-yet-started rows are rejected).
- Rate once: Sara -> My Sessions -> rate her completed Hindi session.
- Invalid offer: Mentor Desk -> submit with an empty title or no slot.

## Known notes
- Credits not refunded on a late cancellation (the other 50%) are kept by the platform; the Wallet page panel
  "Credits across SkillSwap" shows every credit is still accounted for.
- Cancelling is allowed while a session is still Booked, even after its start time (50% refund).
- Tested on Python 3.12.
