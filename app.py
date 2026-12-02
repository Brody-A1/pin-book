#!/usr/bin/env python3
"""Pin Book — standalone multi-user pin-collection web app.

A kid-safe digital pin book: users register, log in, browse Hidden Disney
chasers by year / park / set, and check off the pins they own. Each user's
collection is saved in SQLite and shown back on login.

Run:
    pip install -r requirements.txt
    python seed.py          # loads data/chasers.json into pinbook.db
    python app.py           # serves on http://127.0.0.1:5000

Production: set the PINBOOK_SECRET_KEY environment variable to a long
random value, serve behind HTTPS, and run with gunicorn (see README.md).
There is no payment/subscription layer in v1; the users.plan column exists
so one can be added later (see README.md "Adding payments later").
"""
import base64
import io
import json
import os
import random
import re
import secrets
import sqlite3
from collections import Counter
from datetime import date
from functools import wraps

import battlers
import lens_client
from flask import (
    Flask, abort, flash, g, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get(
    "PINBOOK_SECRET_KEY", "dev-only-change-me-in-production")
# Photo uploads for /identify: a 12 MB backstop (the route itself caps at
# 10 MB with a friendly message). Phone photos are usually 2–4 MB.
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024
WANTED_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "data", "wanted.json")
# Pins added from photo search live here (same entry shape as
# data/chasers.json). seed.py merges this file in, so an added pin
# survives a re-seed; the app writes it on every /add-pin submit.
# Tests point it at a scratch file with PINBOOK_ADDED_JSON.
ADDED_PATH = os.environ.get(
    "PINBOOK_ADDED_JSON",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "data", "added_pins.json"))
PHOTO_MAX_BYTES = 10 * 1024 * 1024
DB_PATH = os.environ.get("PINBOOK_DB",
                         os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "pinbook.db"))


# ---------------------------------------------------------------- DB ----
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_schema():
    db = get_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT 'free',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS sets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year INTEGER NOT NULL,
            park TEXT NOT NULL,
            wave TEXT NOT NULL,
            set_name TEXT NOT NULL,
            UNIQUE (year, park, wave, set_name)
        );
        CREATE TABLE IF NOT EXISTS pins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id INTEGER NOT NULL REFERENCES sets(id),
            pin_name TEXT NOT NULL,
            tier TEXT NOT NULL,
            pinpics_id TEXT,
            pinpop_id TEXT,
            image_url TEXT,
            source_notes TEXT
        );
        CREATE TABLE IF NOT EXISTS ownership (
            user_id INTEGER NOT NULL REFERENCES users(id),
            pin_id INTEGER NOT NULL REFERENCES pins(id),
            PRIMARY KEY (user_id, pin_id)
        );
    """)
    db.commit()


with app.app_context():
    init_schema()


# ------------------------------------------------------------- helpers ----
def current_user():
    if "user_id" not in session:
        return None
    return get_db().execute("SELECT * FROM users WHERE id = ?",
                            (session["user_id"],)).fetchone()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Log in to see your collection.")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return session["csrf_token"]


@app.context_processor
def inject_globals():
    return {"current_user": current_user(), "csrf_token": csrf_token()}


def check_csrf():
    if request.form.get("csrf_token") != session.get("csrf_token"):
        abort(400)


# -------------------------------------------------------------- routes ----
@app.route("/sw.js")
def service_worker():
    # Served from the site root so the worker's scope covers the whole app.
    return send_from_directory(
        os.path.join(app.root_path, "static"), "sw.js",
        mimetype="application/javascript",
    )


@app.route("/")
def index():
    db = get_db()
    years = db.execute("""
        SELECT s.year, COUNT(p.id) AS pins, COUNT(DISTINCT s.id) AS sets
        FROM sets s JOIN pins p ON p.set_id = s.id
        GROUP BY s.year ORDER BY s.year DESC
    """).fetchall()
    owned = 0
    if "user_id" in session:
        owned = db.execute("SELECT COUNT(*) FROM ownership WHERE user_id = ?",
                           (session["user_id"],)).fetchone()[0]
    total = db.execute("SELECT COUNT(*) FROM pins").fetchone()[0]
    return render_template("index.html", years=years, owned=owned,
                           total=total)


@app.route("/browse/<int:year>")
def browse_year(year):
    db = get_db()
    sets = db.execute("""
        SELECT s.*, COUNT(p.id) AS pins,
               COALESCE(SUM(CASE WHEN o.user_id = ? THEN 1 ELSE 0 END), 0)
                   AS owned
        FROM sets s
        JOIN pins p ON p.set_id = s.id
        LEFT JOIN ownership o ON o.pin_id = p.id
        WHERE s.year = ?
        GROUP BY s.id ORDER BY s.park, s.wave, s.set_name
    """, (session.get("user_id", -1), year)).fetchall()
    if not sets:
        abort(404)
    return render_template("browse.html", year=year, sets=sets)


@app.route("/sets")
def sets_page():
    """The Sets library: every set in the book, with its pins, owned
    counts and rare pins. Public, like the year browse — owned counts
    only show when logged in. ?q= filters by set name."""
    db = get_db()
    q = (request.args.get("q") or "").strip()
    like = "%" + q + "%" if q else "%"
    sets = db.execute("""
        SELECT s.*,
               COUNT(p.id) AS pins,
               COALESCE(SUM(CASE WHEN o.user_id = ?
                              THEN 1 ELSE 0 END), 0) AS owned,
               COALESCE(SUM(CASE WHEN p.tier = 'chaser'
                              THEN 1 ELSE 0 END), 0) AS chasers,
               COALESCE(SUM(CASE WHEN p.tier = 'super_chaser'
                              THEN 1 ELSE 0 END), 0) AS super_chasers
        FROM sets s
        JOIN pins p ON p.set_id = s.id
        LEFT JOIN ownership o ON o.pin_id = p.id
        WHERE s.set_name LIKE ?
        GROUP BY s.id
        ORDER BY s.year DESC, s.park, s.wave, s.set_name
    """, (session.get("user_id", -1), like)).fetchall()
    # Featured pins per set: rare pins first, so the library shows
    # the chasers/super chasers a kid is hunting for.
    featured = {}
    for s in sets:
        featured[s["id"]] = db.execute("""
            SELECT id, pin_name, tier, image_url FROM pins
            WHERE set_id = ? AND image_url IS NOT NULL
            ORDER BY CASE tier WHEN 'super_chaser' THEN 0
                               WHEN 'chaser' THEN 1 ELSE 2 END,
                     pin_name LIMIT 3
        """, (s["id"],)).fetchall()
    total_sets = db.execute("SELECT COUNT(*) FROM sets").fetchone()[0]
    return render_template("sets.html", sets=sets, featured=featured,
                           q=q, total_sets=total_sets)


@app.route("/set/<int:set_id>")
def set_page(set_id):
    db = get_db()
    s = db.execute("SELECT * FROM sets WHERE id = ?", (set_id,)).fetchone()
    if s is None:
        abort(404)
    pins = db.execute("""
        SELECT p.*,
               CASE WHEN o.user_id IS NOT NULL THEN 1 ELSE 0 END AS owned
        FROM pins p
        LEFT JOIN ownership o
               ON o.pin_id = p.id AND o.user_id = ?
        WHERE p.set_id = ? ORDER BY p.pin_name
    """, (session.get("user_id", -1), set_id)).fetchall()
    owned = sum(p["owned"] for p in pins)
    return render_template("set.html", s=s, pins=pins, owned=owned)


@app.route("/toggle", methods=["POST"])
@login_required
def toggle():
    check_csrf()
    pin_id = request.form.get("pin_id", type=int)
    set_id = request.form.get("set_id", type=int)
    db = get_db()
    pin = db.execute("SELECT id, pin_name FROM pins WHERE id = ?",
                     (pin_id,)).fetchone()
    if pin is None:
        abort(404)
    row = db.execute("SELECT 1 FROM ownership WHERE user_id = ? AND pin_id = ?",
                     (session["user_id"], pin_id)).fetchone()
    who = (session.get("username") or "").strip()
    if not who:
        u = current_user()
        who = u["username"] if u is not None else ""
    if row:
        db.execute("DELETE FROM ownership WHERE user_id = ? AND pin_id = ?",
                   (session["user_id"], pin_id))
        if who:
            flash(f"Removed {pin['pin_name']} from {who.title()}’s collection.")
        else:
            flash(f"Removed {pin['pin_name']} from your collection.")
    else:
        db.execute("INSERT INTO ownership (user_id, pin_id) VALUES (?, ?)",
                   (session["user_id"], pin_id))
        if who:
            flash(f"Added {pin['pin_name']} to {who.title()}’s collection.")
        else:
            flash(f"Added {pin['pin_name']} to your collection.")
    db.commit()
    return redirect(url_for("set_page", set_id=set_id))


@app.route("/collection")
@login_required
def collection():
    db = get_db()
    rows = db.execute("""
        SELECT s.year, s.park, s.wave, s.set_name, s.id AS set_id,
               p.id AS pin_id, p.pin_name, p.tier, p.image_url,
               p.pinpics_id, p.pinpop_id
        FROM ownership o
        JOIN pins p ON p.id = o.pin_id
        JOIN sets s ON s.id = p.set_id
        WHERE o.user_id = ?
        ORDER BY s.year DESC, s.park, s.wave, s.set_name, p.pin_name
    """, (session["user_id"],)).fetchall()
    groups = {}
    for r in rows:
        groups.setdefault((r["year"], r["park"], r["wave"], r["set_name"],
                           r["set_id"]), []).append(r)
    progress = []
    for (year, park, wave, set_name, set_id), pins in groups.items():
        total = db.execute("SELECT COUNT(*) FROM pins WHERE set_id = ?",
                           (set_id,)).fetchone()[0]
        progress.append({"year": year, "park": park, "wave": wave,
                         "set_name": set_name, "set_id": set_id,
                         "pins": pins, "owned": len(pins), "total": total})
    total_owned = len(rows)
    return render_template("collection.html", progress=progress,
                           total_owned=total_owned)


# ------------------------------------------------------- Most Wanted ----
def load_wanted():
    """Read data/wanted.json (researched eBay sold prices, as_of dated).
    Returns the parsed dict, or None when the file is missing/unreadable."""
    try:
        with open(WANTED_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("sets"), list):
        return None
    return data


def wanted_entries(db, user_id):
    """Resolve wanted.json sets against the catalog: matching set pages
    and key pins (with photos and owned state). Unmatched names are
    skipped rather than invented."""
    data = load_wanted()
    if data is None:
        return None
    entries = []
    for w in data["sets"]:
        sets = db.execute("""
            SELECT id, wave FROM sets
            WHERE year = ? AND park = ? AND set_name = ?
            ORDER BY wave
        """, (w.get("year"), w.get("park"), w.get("set_name"))).fetchall()
        if not sets:
            continue
        set_ids = [s["id"] for s in sets]
        pins = []
        for name in w.get("key_pins") or []:
            row = db.execute("""
                SELECT p.*,
                       CASE WHEN o.user_id IS NOT NULL THEN 1 ELSE 0 END
                           AS owned
                FROM pins p
                LEFT JOIN ownership o
                       ON o.pin_id = p.id AND o.user_id = ?
                WHERE p.set_id IN (%s) AND p.pin_name = ?
                ORDER BY p.pin_name LIMIT 1
            """ % ",".join("?" * len(set_ids)),
                (user_id, *set_ids, name)).fetchone()
            if row is not None:
                pins.append(row)
        entries.append({
            "year": w.get("year"), "park": w.get("park"),
            "set_name": w.get("set_name"),
            "why_wanted": w.get("why_wanted"),
            "sold_low": w.get("sold_low"), "sold_high": w.get("sold_high"),
            "sold_median": w.get("sold_median"),
            "sold_count": w.get("sold_count"),
            "condition_note": w.get("condition_note"),
            "sets": sets, "pins": pins,
        })
    return {"as_of": data.get("as_of"), "note": data.get("note"),
            "entries": entries}


@app.route("/wanted")
def wanted_page():
    """Most Wanted: the desirable, high-value sets to hunt for at the
    pin-trading boards. Prices are recent eBay sold prices, not promises
    of value. Public page, like the year browse."""
    db = get_db()
    wanted = wanted_entries(db, session.get("user_id", -1))
    if wanted is None:
        abort(404)
    return render_template("wanted.html", wanted=wanted)


# --------------------------------------------------------- Photo ID -----
_TITLE_STOPWORDS = frozenset(
    "disney pin pins hidden mickey chaser super common wdw dlr set series "
    "wave trading trader".split()
)
# Only these hosts ever become clickable links in photo results. Pin
# catalog pages only — never a shop or marketplace.
_LINK_HOSTS = ("pinpics.com", "pinandpop.com")


def _words(text):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [w for w in words if w not in _TITLE_STOPWORDS]


def _link_is_catalog(link):
    """True when a candidate link points at a PinPics / Pin & Pop page."""
    if not link:
        return False
    host = re.sub(r"^https?://(www\.)?", "", link).split("/")[0].lower()
    return host in _LINK_HOSTS or host.endswith(
        tuple("." + h for h in _LINK_HOSTS))


def _match_candidates(db, candidates):
    """Match Lens candidates against the catalog.

    Returns (matches, web_only). A match is a catalog pin row plus the
    candidate title/source that found it, scored by ID match first
    (PinPics PP number or Pin & Pop number in the link), then by
    shared words between the candidate title and the pin name — but
    title-word matching only runs when the candidate link points at a
    catalog site (PinPics / Pin & Pop). A marketplace listing title
    names a listing Lens happened to return, not the photographed pin,
    so it must never claim a pin (a Mercari "orange bird" listing once
    claimed the Orange Bird chaser for a Pascal photo). At most
    3 matches. Web-only candidates (no catalog match) are returned
    with title/source/thumbnail and a link only when it points at a
    catalog site — never a shop or marketplace link.
    """
    by_pinpics = {}
    by_pinpop = {}
    all_pins = db.execute(
        "SELECT p.*, s.year, s.park, s.wave, s.set_name "
        "FROM pins p JOIN sets s ON s.id = p.set_id").fetchall()
    for row in all_pins:
        if row["pinpics_id"]:
            digits = re.search(r"\d+", str(row["pinpics_id"]))
            if digits:
                by_pinpics[digits.group(0)] = row
        if row["pinpop_id"]:
            by_pinpop[str(row["pinpop_id"])] = row
    scored = {}
    web_only = []
    for cand in candidates:
        link = cand.get("link") or ""
        title = cand.get("title") or ""
        pin = None
        score = 0
        pp = re.search(r"PP(\d+)", link.upper())
        if pp and pp.group(1) in by_pinpics:
            pin = by_pinpics[pp.group(1)]
            score = 100
        if pin is None:
            for num in re.findall(r"\d{4,}", link):
                if num in by_pinpop:
                    pin = by_pinpop[num]
                    score = 100
                    break
        # Title-word matching only from catalog pages: a marketplace
        # listing title names a listing Lens happened to return, not the
        # photographed pin, so it must never claim a pin.
        if pin is None and _link_is_catalog(link):
            title_words = set(_words(title))
            if len(title_words) >= 2:
                best = None
                best_score = 0
                for row in all_pins:
                    if row["tier"] == "common":
                        continue
                    shared = title_words & set(_words(row["pin_name"]))
                    if len(shared) >= 2:
                        s = len(shared) * 10
                        if cand.get("exact_match"):
                            s += 5
                        if s > best_score:
                            best, best_score = row, s
                if best is not None:
                    pin, score = best, best_score
        if pin is not None:
            prev = scored.get(pin["id"])
            if prev is None or score > prev["score"]:
                scored[pin["id"]] = {"pin": pin, "score": score,
                                     "found_as": title,
                                     "source": cand.get("source")}
        else:
            web_only.append({
                "title": title,
                "source": cand.get("source"),
                "thumbnail": cand.get("thumbnail"),
                "link": link if _link_is_catalog(link) else None,
            })
    matches = sorted(scored.values(), key=lambda m: -m["score"])[:3]
    return matches, web_only[:3]


def _thumb_data_uri(image_bytes, max_side=400):
    """Small JPEG data URI of an uploaded photo (in-memory only), so
    the results page can show what was photographed. None when the
    bytes are not a readable image."""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img.thumbnail((max_side, max_side))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=70)
        return ("data:image/jpeg;base64,"
                + base64.b64encode(out.getvalue()).decode("ascii"))
    except Exception:
        return None


def _other_sets_for_pin(db, pin_name, exclude_set_id):
    """Other sets holding a pin with the same name (look-alikes: e.g.
    Figment appears in 5 sets). Returns set rows the kid can jump to
    when the first match is the wrong one."""
    return db.execute("""
        SELECT DISTINCT s.id, s.year, s.park, s.wave, s.set_name
        FROM pins p JOIN sets s ON s.id = p.set_id
        WHERE p.pin_name = ? AND s.id != ?
        ORDER BY s.year DESC, s.set_name
    """, (pin_name, exclude_set_id)).fetchall()


@app.route("/identify", methods=["GET", "POST"])
@login_required
def identify():
    """Snap a pin, find out what it is. Login required so a confirmed
    match can be added to the kid's own book.

    Two photos: FRONT (required) does the Lens search; BACK (optional,
    but asked for) only gets searched when the front finds nothing at
    all — no match and no look-alikes. That's a quota guard on the 250
    free searches/month, and a guard against the back photo: a pin's
    back is a generic gold pattern, so searching it when the front
    already found look-alikes can replace good results with a wrong
    match. The back is what settles pins that look alike from the
    front, and it's what we use if the front doesn't find a match.

    Without a SERPAPI_API_KEY the page still loads and says so plainly
    instead of breaking. Uploaded photos live only in memory for the
    search — nothing is saved to disk.
    """
    if not lens_client.lens_configured():
        return render_template("identify.html", setup_needed=True)
    if request.method == "POST":
        check_csrf()
        front = request.files.get("photo")
        if front is None or not front.filename:
            flash("Pick a photo of the front of the pin first.")
            return render_template("identify.html", setup_needed=False)
        front_bytes = front.read()
        if len(front_bytes) > PHOTO_MAX_BYTES:
            flash("That front photo is too big (over 10 MB). "
                  "Try a smaller one.")
            return render_template("identify.html", setup_needed=False)
        back = request.files.get("photo_back")
        back_bytes = None
        if back is not None and back.filename:
            back_bytes = back.read()
            if len(back_bytes) > PHOTO_MAX_BYTES:
                flash("That back photo is too big (over 10 MB). "
                      "Try a smaller one.")
                return render_template("identify.html", setup_needed=False)
        api_key = os.environ["SERPAPI_API_KEY"].strip()
        try:
            image_id = lens_client.upload_image(front_bytes, api_key)
            candidates = lens_client.search_lens(api_key, image_id)
        except ValueError as exc:
            message = str(exc)
            if "429" in message or "quota" in message.lower():
                flash("Photo searches are used up for now — "
                      "try again tomorrow.")
            elif "401" in message or "403" in message:
                flash("The photo-search key isn't working — "
                      "ask Dad to check it.")
            else:
                flash("The photo search didn't work — "
                      "try a clearer photo, straight on, no flash.")
            return render_template("identify.html", setup_needed=False)
        db = get_db()
        matches, web_only = _match_candidates(db, candidates)
        searched_back = False
        if not matches and not web_only and back_bytes:
            # Front found nothing at all (no match, no look-alikes):
            # spend one more search on the back photo before giving up.
            # The back is only searched here — a pin's back is a generic
            # gold pattern, so searching it when the front already found
            # look-alikes can wipe out good results with a wrong match. A failed back search
            # keeps the front results instead of erroring out.
            try:
                back_id = lens_client.upload_image(back_bytes, api_key)
                back_candidates = lens_client.search_lens(api_key, back_id)
                searched_back = True
                matches, web_only = _match_candidates(db, back_candidates)
            except ValueError:
                pass
        for m in matches:
            m["pin"] = dict(m["pin"])
            m["pin"]["owned"] = db.execute(
                "SELECT 1 FROM ownership WHERE user_id = ? AND pin_id = ?",
                (session["user_id"], m["pin"]["id"])).fetchone() is not None
            m["also_in"] = _other_sets_for_pin(
                db, m["pin"]["pin_name"], m["pin"]["set_id"])
        if not matches and web_only:
            # No catalog match: spend one more SerpAPI search looking
            # the top look-alike up on PinPics, so its card can offer
            # a one-tap add (pin + set together) instead of the form.
            # At most one extra search per identify, on the quota.
            web_only[0]["lookup"] = _lookup_pin_set(
                api_key, web_only[0]["title"])
        return render_template(
            "identify.html", setup_needed=False, results=True,
            matches=matches, web_only=web_only,
            found=len(matches) + len(web_only),
            front_thumb=_thumb_data_uri(front_bytes),
            back_thumb=_thumb_data_uri(back_bytes) if back_bytes else None,
            searched_back=searched_back,
            current_year=_CURRENT_YEAR)
    return render_template("identify.html", setup_needed=False)


_ADD_NAME_STOPWORDS = frozenset(
    "disney trading pins pin hidden mickey series like new individual "
    "collectible wave set wdw dlr".split())


def _clean_pin_name(title):
    """Prefill a pin name from a photo-search listing title.

    Drops the site suffix (after '|'), the year, and generic words;
    the user can edit the result on the add form.
    """
    head = (title or "").split("|")[0]
    words = re.findall(r"[a-z0-9]+", head.lower())
    kept = [w for w in words
            if w not in _ADD_NAME_STOPWORDS and not re.fullmatch(r"\d{4}", w)]
    return " ".join(kept).title() or head.strip()


def _years_in_text(text):
    """All plausible release years (2000-2026) in a string, in order."""
    return [int(t) for t in re.findall(r"\d{4}", text or "")
            if 2000 <= int(t) <= 2026]


def _year_from_title(title):
    """First plausible release year (2000-2026) in a listing title."""
    years = _years_in_text(title)
    return years[0] if years else None


_PINPICS_PIN_RE = re.compile(r"pinpics\.com/pin/(\d+)", re.IGNORECASE)


def _parse_pinpics_result(result):
    """Parse one SerpAPI organic result into a PinPics pin + set.

    PinPics result titles read "PP123456 - Pin Name - Set Name - ...
    - PinPics" (the PP prefix and the trailing site name vary); the
    link carries the PP number (pinpics.com/pin/<id>). Returns
    {pin_name, set_name, pinpics_id} or None when the result is not
    a pin page — a PinPics search page has no pin link, so its title
    can never pass the link check. Never fetches pinpics.com: the
    pages 403 to automated fetches, so only the search response is
    used.
    """
    if not isinstance(result, dict):
        return None
    link = result.get("link") or ""
    m = _PINPICS_PIN_RE.search(link)
    if not m:
        return None
    title = (result.get("title") or "").strip()
    title = re.sub(r"^PP\d+\s*-\s*", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*-\s*PinPics\s*$", "", title, flags=re.IGNORECASE)
    parts = [p.strip() for p in title.split(" - ")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    return {"pin_name": parts[0], "set_name": parts[1],
            "pinpics_id": "PP" + m.group(1)}


def _mentions_pin_or_set(text, pin_name, set_name):
    """True when a snippet/title is about this pin or set: it carries
    every word of the set name, or every word of a multi-word pin
    name. A one-word pin name ("Lady") is too generic to gate on
    alone — the set name is the anchor."""
    words = set(re.findall(r"[a-z0-9]+", (text or "").lower()))
    set_words = set(re.findall(r"[a-z0-9]+", (set_name or "").lower()))
    if set_words and set_words <= words:
        return True
    pin_words = set(re.findall(r"[a-z0-9]+", (pin_name or "").lower()))
    return len(pin_words) >= 2 and pin_words <= words


def _year_from_search_results(results, pin_name, set_name):
    """Best year for a pin/set from SerpAPI snippets: the most
    frequent plausible year (2000-2026) in a result whose title or
    snippet is about this pin or set. None when no such result
    carries a year."""
    counts = Counter()
    for result in results or []:
        if not isinstance(result, dict):
            continue
        text = ((result.get("title") or "") + " "
                + (result.get("snippet") or ""))
        if _mentions_pin_or_set(text, pin_name, set_name):
            counts.update(_years_in_text(text))
    if not counts:
        return None
    return counts.most_common(1)[0][0]


def _lookup_pin_set(api_key, candidate_title):
    """Look up an unknown pin's set on PinPics, via SerpAPI Google.

    Runs only for the top web-only candidate when a photo matched
    nothing in the book. One SerpAPI call at most; returns
    {pin_name, set_name, pinpics_id, year} or None. The year comes
    from the candidate listing title first, then from snippets about
    the same pin or set; when no year turns up anywhere the year is
    None — never silently stamped with the current year. Parses
    only the search response: PinPics (and Pin & Pop) pages 403 to
    automated fetches, so they are never fetched.
    """
    query = _clean_pin_name(candidate_title)
    if not query:
        return None
    try:
        results = lens_client.search_pinpics(
            api_key, f"site:pinpics.com {query}")
    except ValueError:
        return None
    parsed = None
    for result in results or []:
        parsed = _parse_pinpics_result(result)
        if parsed is not None:
            break
    if parsed is None:
        return None
    year = _year_from_title(candidate_title)
    if year is None:
        year = _year_from_search_results(results, parsed["pin_name"],
                                         parsed["set_name"])
    parsed["year"] = year
    return parsed


_CURRENT_YEAR = date.today().year


def _guess_new_set_name(title):
    """Best-guess new-set name from a photo-search listing title.

    The set name is usually the pin name minus its last, pin-specific
    word ("Colorful Pascal Yellow" -> "Colorful Pascal"). It is only
    a prefilled guess — the user can edit it, and the form never
    blocks on it.
    """
    name = _clean_pin_name(title)
    words = name.split()
    if len(words) >= 3:
        return " ".join(words[:-1])
    return name


def _suggest_set(db, title):
    """Best existing set for a listing title, by shared words + year.

    Returns the set row or None. A suggestion needs at least two
    shared non-stopword words with the set name — a year match alone
    is never enough to claim a set.
    """
    title_words = set(_words(title))
    year = _year_from_title(title)
    best = None
    best_score = 0
    for s in db.execute("SELECT * FROM sets").fetchall():
        shared = title_words & set(_words(s["set_name"]))
        if len(shared) < 2:
            continue
        score = len(shared) * 10 + (5 if year and year == s["year"] else 0)
        if score > best_score:
            best, best_score = s, score
    return best


def _load_added_entries():
    """User-added catalog entries (pins/sets added from photo search)."""
    try:
        with open(ADDED_PATH, encoding="utf-8") as fh:
            entries = json.load(fh)
    except (OSError, ValueError):
        return []
    return entries if isinstance(entries, list) else []


def _save_added_entries(entries):
    os.makedirs(os.path.dirname(ADDED_PATH), exist_ok=True)
    with open(ADDED_PATH, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def _append_added_entry(entry):
    entries = _load_added_entries()
    entries.append(entry)
    _save_added_entries(entries)


def _drop_added_entry(entry):
    """Remove one added entry by natural key (undo after a DB failure)."""
    key = (entry["year"], entry["park"], entry.get("wave") or "",
           entry["set"], entry["pin_name"])
    kept = [e for e in _load_added_entries()
            if (e["year"], e["park"], e.get("wave") or "",
                e["set"], e["pin_name"]) != key]
    _save_added_entries(kept)


@app.route("/add-pin", methods=["GET", "POST"])
@login_required
def add_pin():
    """Add a pin the book doesn't have yet — from a photo-search result.

    The pin joins the library (and its set too, when the set is new),
    and is marked owned by the user who adds it, so a photo search is
    the whole flow: no trip back to Dad to add pins by hand. The entry
    is written to data/added_pins.json (merged by seed.py) AND to the
    live database, so it survives a re-seed.
    """
    db = get_db()
    who = (session.get("username") or "").strip()
    if not who:
        u = current_user()
        who = u["username"] if u is not None else ""
    who = who.title() if who else "you"

    def show(form, sets):
        return render_template("add_pin.html", form=form, sets=sets)

    sets = db.execute(
        "SELECT * FROM sets ORDER BY year DESC, set_name").fetchall()
    if request.method == "GET":
        title = request.args.get("title") or ""
        suggested = _suggest_set(db, title)
        form = {
            "pin_name": _clean_pin_name(title),
            "tier": "common",
            "set_id": suggested["id"] if suggested else "new",
            # The new-set fields are hidden unless "New set..." is
            # picked, but they still come prefilled — from the
            # suggestion when the book has the set, otherwise from a
            # best guess off the title (plus the current year when
            # the title has none) — so a kid never has to type a set
            # name, year, park or wave from scratch.
            "new_set_name": (suggested["set_name"] if suggested else
                             _guess_new_set_name(title)),
            "new_year": (suggested["year"] if suggested else
                         _year_from_title(title) or _CURRENT_YEAR),
            "new_park": suggested["park"] if suggested else "WDW",
            "new_wave": suggested["wave"] if suggested else "",
            "image_url": request.args.get("thumbnail") or "",
            "title": title,
            "source": request.args.get("source") or "",
        }
        return show(form, sets)

    check_csrf()
    pin_name = (request.form.get("pin_name") or "").strip()
    tier = (request.form.get("tier") or "common").strip()
    if tier not in ("common", "chaser", "super_chaser"):
        tier = "common"
    image_url = (request.form.get("image_url") or "").strip()
    if not image_url.startswith(("http://", "https://")):
        image_url = None
    pinpics_id = (request.form.get("pinpics_id") or "").strip()
    # Only a well-formed PP id is kept: it is what lets a later photo
    # search ID-match this pin, so a bad value is dropped, not stored.
    if not re.fullmatch(r"PP\d+", pinpics_id, re.IGNORECASE):
        pinpics_id = None
    else:
        pinpics_id = "PP" + pinpics_id[2:]
    title = (request.form.get("title") or "").strip()
    source = (request.form.get("source") or "").strip()
    set_choice = (request.form.get("set_id") or "").strip()
    form = {
        "pin_name": pin_name,
        "tier": tier,
        "set_id": int(set_choice) if set_choice.isdigit() else "new",
        "new_set_name": (request.form.get("new_set_name") or "").strip(),
        "new_year": (request.form.get("new_year") or "").strip(),
        "new_park": (request.form.get("new_park") or "WDW").strip(),
        "new_wave": (request.form.get("new_wave") or "").strip(),
        "image_url": image_url or "",
        "title": title,
        "source": source,
    }
    if not pin_name:
        flash("Give the pin a name first.")
        return show(form, sets)
    if set_choice == "new":
        # The set fields are a best guess, never a blocker: a blank
        # name or year still adds the pin, under "Needs a Set" in the
        # current year, so a kid can tap the button and sort the set
        # out later instead of hitting an error.
        set_name = form["new_set_name"] or "Needs a Set"
        try:
            year = int(form["new_year"])
        except (TypeError, ValueError):
            year = 0
        if not 2000 <= year <= 2026:
            year = _year_from_title(title) or _CURRENT_YEAR
        park = form["new_park"] or "WDW"
        wave = form["new_wave"]
        s = db.execute(
            "SELECT * FROM sets WHERE year = ? AND park = ? AND wave = ? "
            "AND set_name = ?",
            (year, park, wave, set_name)).fetchone()
        is_new_set = s is None
        set_id = s["id"] if s else None
    else:
        s = db.execute("SELECT * FROM sets WHERE id = ?",
                       (form["set_id"],)).fetchone()
        if s is None:
            abort(404)
        year, park, wave, set_name = (s["year"], s["park"], s["wave"],
                                      s["set_name"])
        is_new_set = False
        set_id = s["id"]
    existing = db.execute("""
        SELECT p.id, s.id AS set_id FROM pins p
        JOIN sets s ON s.id = p.set_id
        WHERE s.year = ? AND s.park = ? AND s.wave = ? AND
              s.set_name = ? AND p.pin_name = ?""",
        (year, park, wave, set_name, pin_name)).fetchone()
    if existing:
        db.execute(
            "INSERT OR IGNORE INTO ownership (user_id, pin_id) "
            "VALUES (?, ?)", (session["user_id"], existing["id"]))
        db.commit()
        flash(f"{pin_name} is already in the book — added it to "
              f"{who}’s collection.")
        return redirect(url_for("set_page", set_id=existing["set_id"]))
    notes = "Added from photo search"
    if title:
        notes += f": {title}" + (f" ({source})" if source else "")
    entry = {"year": year, "park": park, "wave": wave, "set": set_name,
             "pin_name": pin_name, "tier": tier,
             "pinpics_id": pinpics_id, "pinpop_id": None,
             "image_url": image_url, "source_notes": notes[:200]}
    _append_added_entry(entry)
    try:
        if is_new_set:
            cur = db.execute(
                "INSERT INTO sets (year, park, wave, set_name) "
                "VALUES (?, ?, ?, ?)", (year, park, wave, set_name))
            set_id = cur.lastrowid
        cur = db.execute(
            """INSERT INTO pins
               (set_id, pin_name, tier, pinpics_id, pinpop_id, image_url,
                source_notes) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (set_id, pin_name, tier, pinpics_id, None, image_url,
             entry["source_notes"]))
        pin_id = cur.lastrowid
        db.execute(
            "INSERT OR IGNORE INTO ownership (user_id, pin_id) "
            "VALUES (?, ?)", (session["user_id"], pin_id))
        db.commit()
    except Exception:
        db.rollback()
        _drop_added_entry(entry)
        flash("Couldn't add that pin — try again.")
        return show(form, sets)
    if is_new_set:
        flash(f"Added {pin_name} to {who}’s collection — and the "
              f"{set_name} set is in the book now.")
    else:
        flash(f"Added {pin_name} to {who}’s collection.")
    return redirect(url_for("set_page", set_id=set_id))


@app.route("/battlers")
@login_required
def battlers_page():
    """The user's battlers: one per owned pin."""
    db = get_db()
    rows = db.execute("""
        SELECT s.set_name, p.id AS pin_id, p.pin_name, p.tier
        FROM ownership o
        JOIN pins p ON p.id = o.pin_id
        JOIN sets s ON s.id = p.set_id
        WHERE o.user_id = ?
        ORDER BY s.set_name, p.pin_name
    """, (session["user_id"],)).fetchall()
    roster = [battlers.battler_for_pin(r) for r in rows]
    return render_template("battlers.html", roster=roster)


def _owned_battler(pin_id):
    """Battler dict for one of the current user's owned pins, or None."""
    db = get_db()
    row = db.execute("""
        SELECT s.set_name, p.id AS pin_id, p.pin_name, p.tier
        FROM ownership o
        JOIN pins p ON p.id = o.pin_id
        JOIN sets s ON s.id = p.set_id
        WHERE o.user_id = ? AND p.id = ?
    """, (session["user_id"], pin_id)).fetchone()
    if row is None:
        return None
    return battlers.battler_for_pin(row)


@app.route("/battle", methods=["GET", "POST"])
@login_required
def battle():
    """Turn-based 1v1 vs the computer. Battle state lives in session."""
    if request.method == "POST":
        check_csrf()
        action = request.form.get("action", "")
        if action == "start":
            pin_id = request.form.get("pin_id", type=int)
            mine = _owned_battler(pin_id)
            if mine is None:
                flash("Pick one of your own battlers.")
                return redirect(url_for("battle"))
            foe = battlers.random_ai_battler()
            session["battle"] = {
                "player": dict(mine, hp=mine["max_hp"], defending=False),
                "foe": dict(foe, hp=foe["max_hp"], defending=False),
                "log": [f"A wild {foe['species']} appeared!"],
                "over": False,
                "winner": None,
            }
            return redirect(url_for("battle"))
        if action == "end":
            session.pop("battle", None)
            return redirect(url_for("battle"))
        if action == "move":
            state = session.get("battle")
            if not state or state.get("over"):
                return redirect(url_for("battle"))
            move = request.form.get("move", "attack")
            player, foe = state["player"], state["foe"]
            log = state["log"]
            # --- player's turn ---
            if move == "defend":
                player["defending"] = True
                log.append(f"{player['species']} braces for impact.")
            else:
                elemental = move == "special"
                power = player["special_power"] if elemental else 12
                dmg, note = battlers.calc_damage(player, foe, power, elemental)
                if foe.get("defending"):
                    dmg = max(1, dmg // 2)
                    foe["defending"] = False
                    note = (note + " " if note else "") + "(Blocked!)"
                foe["hp"] = max(0, foe["hp"] - dmg)
                verb = player["special"] if elemental else "Attack"
                log.append(f"{player['species']} used {verb} — {dmg} damage. {note}".strip())
            if foe["hp"] <= 0:
                state["over"] = True
                state["winner"] = "player"
                log.append(f"Wild {foe['species']} fainted! You win!")
                session["battle"] = state
                return redirect(url_for("battle"))
            # --- computer's turn ---
            ai_move = random.choices(["attack", "special", "defend"],
                                     weights=[60, 25, 15])[0]
            if ai_move == "defend":
                foe["defending"] = True
                log.append(f"Wild {foe['species']} braces for impact.")
            else:
                elemental = ai_move == "special"
                power = foe["special_power"] if elemental else 12
                dmg, note = battlers.calc_damage(foe, player, power, elemental)
                if player.get("defending"):
                    dmg = max(1, dmg // 2)
                    player["defending"] = False
                    note = (note + " " if note else "") + "(Blocked!)"
                player["hp"] = max(0, player["hp"] - dmg)
                verb = foe["special"] if elemental else "Attack"
                log.append(f"Wild {foe['species']} used {verb} — {dmg} damage. {note}".strip())
            if player["hp"] <= 0:
                state["over"] = True
                state["winner"] = "foe"
                log.append(f"Your {player['species']} fainted! Wild {foe['species']} wins.")
            session["battle"] = state
            return redirect(url_for("battle"))
        return redirect(url_for("battle"))

    state = session.get("battle")
    roster = None
    if state is None:
        db = get_db()
        rows = db.execute("""
            SELECT s.set_name, p.id AS pin_id, p.pin_name, p.tier
            FROM ownership o
            JOIN pins p ON p.id = o.pin_id
            JOIN sets s ON s.id = p.set_id
            WHERE o.user_id = ?
            ORDER BY s.set_name, p.pin_name
        """, (session["user_id"],)).fetchall()
        roster = [battlers.battler_for_pin(r) for r in rows]
    return render_template("battle.html", state=state, roster=roster)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        check_csrf()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = get_db()
        if len(username) < 3 or len(username) > 32:
            flash("Username must be 3–32 characters.")
        elif len(password) < 6:
            flash("Password must be at least 6 characters.")
        elif db.execute("SELECT 1 FROM users WHERE username = ?",
                        (username,)).fetchone():
            flash("That username is taken.")
        else:
            db.execute(
                "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                (username, generate_password_hash(password)))
            db.commit()
            user = db.execute("SELECT id FROM users WHERE username = ?",
                              (username,)).fetchone()
            session["user_id"] = user["id"]
            session["username"] = username
            return redirect(url_for("index"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        check_csrf()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE username = ?",
                          (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(request.args.get("next") or url_for("index"))
        flash("Wrong username or password.")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    check_csrf()
    session.clear()
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
