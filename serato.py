"""Readers for Serato's own files: the library database and live history sessions.

Serato DJ 4 keeps both in an SQLite database instead (see the end of this file); the
older _Serato_ files below stop being updated after the upgrade.

Both use the same container format: a 4-byte ASCII tag, a 4-byte big-endian length,
then the payload. Tags starting with 'o' hold nested records, 't'/'p' hold UTF-16BE text.
History entries ('oent' > 'adat') use numeric field ids instead of text tags.
"""
import os
import sqlite3
import struct
from contextlib import closing
from pathlib import Path
from urllib.parse import quote


def _chunks(data):
    i = 0
    while i + 8 <= len(data):
        tag = data[i:i + 4]
        (length,) = struct.unpack(">I", data[i + 4:i + 8])
        yield tag, data[i + 8:i + 8 + length]
        i += 8 + length


def _text(b):
    return b.decode("utf-16-be", errors="replace").rstrip("\x00").strip()


def _float(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return 0.0


# ---------- library ----------

def read_database(serato_dir):
    """Return a list of track dicts from '<serato_dir>/database V2'.

    Paths in the database are relative to the root of the drive holding _Serato_.
    """
    serato_dir = Path(serato_dir)
    db = serato_dir / "database V2"
    data = db.read_bytes()
    root = serato_dir.parent if serato_dir.parent.anchor != str(serato_dir.parent) else Path(serato_dir.anchor)
    tracks = []
    for tag, payload in _chunks(data):
        if tag != b"otrk":
            continue
        t = {}
        for sub, val in _chunks(payload):
            if sub == b"pfil":
                t["path"] = _text(val)
            elif sub == b"tsng":
                t["title"] = _text(val)
            elif sub == b"tart":
                t["artist"] = _text(val)
            elif sub == b"talb":
                t["album"] = _text(val)
            elif sub == b"tgen":
                t["genre"] = _text(val)
            elif sub == b"tbpm":
                t["bpm"] = _float(_text(val))
            elif sub == b"tkey":
                t["key"] = _text(val)
            elif sub == b"tlen":
                t["length"] = _text(val)
            elif sub == b"tcom":
                t["comment"] = _text(val)
            elif sub == b"tgrp":
                t["grouping"] = _text(val)
        if "path" in t:
            t.setdefault("title", Path(t["path"]).stem)
            t.setdefault("artist", "")
            t["seconds"] = _length_to_seconds(t.get("length", ""))
            tracks.append(t)
    return tracks


def _length_to_seconds(s):
    # Serato writes e.g. "03:45.12"
    try:
        m, rest = s.split(":")
        return int(m) * 60 + float(rest)
    except ValueError:
        return 0.0


# ---------- history ----------

# Field ids inside a history 'adat' record
HIST_FIELDS = {
    1: ("row", "int"), 2: ("path", "str"), 6: ("title", "str"), 7: ("artist", "str"),
    8: ("album", "str"), 9: ("genre", "str"), 10: ("length", "str"), 15: ("bpm", "int"),
    17: ("comment", "str"), 21: ("label", "str"), 23: ("year", "str"),
    28: ("start", "int"), 29: ("end", "int"), 31: ("deck", "int"), 45: ("playtime", "int"),
    50: ("played", "byte"), 51: ("key", "str"), 63: ("player", "str"),
}


def read_session(path):
    """Return the entries of one history .session file, in load order."""
    data = Path(path).read_bytes()
    entries = []
    for tag, payload in _chunks(data):
        if tag != b"oent":
            continue
        for sub, adat in _chunks(payload):
            if sub != b"adat":
                continue
            e = {}
            i = 0
            while i + 8 <= len(adat):
                fid, ln = struct.unpack(">II", adat[i:i + 8])
                val = adat[i + 8:i + 8 + ln]
                i += 8 + ln
                if fid not in HIST_FIELDS:
                    continue
                name, kind = HIST_FIELDS[fid]
                if kind == "str":
                    e[name] = _text(val)
                elif kind == "int" and ln == 4:
                    e[name] = struct.unpack(">I", val)[0]
                elif kind == "byte" and ln >= 1:
                    e[name] = val[0]
            entries.append(e)
    return entries


def latest_session(serato_dir):
    sessions = Path(serato_dir) / "History" / "Sessions"
    files = sorted(sessions.glob("*.session"), key=os.path.getmtime)
    return files[-1] if files else None


def deck_state(entries):
    """Latest entry per deck. An entry without an end time is still on the deck."""
    decks = {}
    for e in entries:
        if "deck" in e:
            decks[e["deck"]] = e
    return decks


def now_playing(entries):
    """Best guess of the track the crowd hears: the most recently started track still loaded."""
    live = [e for e in deck_state(entries).values() if not e.get("end")]
    pool = live or entries
    pool = [e for e in pool if e.get("start")]
    return max(pool, key=lambda e: e["start"]) if pool else None


def default_serato_dir():
    return Path.home() / "Music" / "_Serato_"


# ---------- Serato 4 library (SQLite) ----------
# Serato DJ 4 moved the library and history out of _Serato_ into master.sqlite. Loads are written
# to history_entry as they happen; end_time stays -1 while the track is still on the deck.

def default_master_db():
    return Path.home() / "Library" / "Application Support" / "Serato" / "Library" / "master.sqlite"


def _connect(db):
    # read-only: Serato owns this file and holds it open while running
    return sqlite3.connect(f"file:{quote(str(db))}?mode=ro", uri=True, timeout=2)


def read_assets(db):
    """Return track dicts from the Serato 4 asset table, in the same shape as read_database."""
    with closing(_connect(db)) as c:
        rows = c.execute("SELECT portable_id, name, artist, album, genre, bpm, key, length_ms, comments, grouping "
                         "FROM asset WHERE is_missing = 0 AND portable_id != ''").fetchall()
    tracks = []
    for path, title, artist, album, genre, bpm, key, length_ms, comment, grouping in rows:
        tracks.append({"path": path, "title": title or Path(path).stem, "artist": artist, "album": album,
                       "genre": genre, "bpm": bpm or 0.0, "key": key, "seconds": (length_ms or 0) / 1000,
                       "comment": comment, "grouping": grouping})
    return tracks


def read_crates(db):
    """{track path: ["parent › crate", ...]} for the crates you made in Serato 4 (type 1 containers)."""
    with closing(_connect(db)) as c:
        boxes = {i: (parent, name, kind) for i, parent, name, kind in
                 c.execute("SELECT id, parent_id, name, type FROM container")}
        rows = c.execute("SELECT a.portable_id, lc.container_id FROM container_asset ca "
                         "JOIN location_container lc ON lc.id = ca.location_container_id "
                         "JOIN asset a ON a.id = ca.asset_id "
                         "JOIN container k ON k.id = lc.container_id WHERE k.type = 1").fetchall()

    def name(i):
        parts = []
        while i in boxes and boxes[i][2] == 1 and len(parts) < 8:
            parts.append(boxes[i][1].strip())
            i = boxes[i][0]
        return " › ".join(reversed(parts))

    out = {}
    for path, box in rows:
        out.setdefault(path, set()).add(name(box))
    return {path: sorted(names, key=str.lower) for path, names in out.items()}


def crate_tracks(db):
    """{"parent › crate": [track path, ...]} in Serato's order, for the crates you made in Serato 4."""
    with closing(_connect(db)) as c:
        boxes = {i: (parent, name, kind) for i, parent, name, kind in
                 c.execute("SELECT id, parent_id, name, type FROM container")}
        rows = c.execute("SELECT lc.container_id, a.portable_id FROM container_asset ca "
                         "JOIN location_container lc ON lc.id = ca.location_container_id "
                         "JOIN asset a ON a.id = ca.asset_id "
                         "JOIN container k ON k.id = lc.container_id "
                         "WHERE k.type = 1 AND a.is_missing = 0 ORDER BY ca.list_order").fetchall()

    def name(i):
        parts = []
        while i in boxes and boxes[i][2] == 1 and len(parts) < 8:
            parts.append(boxes[i][1].strip())
            i = boxes[i][0]
        return " › ".join(reversed(parts))

    out = {}
    for box, path in rows:
        paths = out.setdefault(name(box), [])
        if path not in paths:
            paths.append(path)
    return dict(sorted(out.items(), key=lambda kv: kv[0].lower()))


def latest_db_session(db):
    """(id, name) of the newest history session, or None."""
    with closing(_connect(db)) as c:
        return c.execute("SELECT id, name FROM history_session ORDER BY id DESC LIMIT 1").fetchone()


def read_db_session(db, session_id):
    """Entries of one Serato 4 history session, in load order, shaped like read_session's."""
    with closing(_connect(db)) as c:
        rows = c.execute("SELECT id, portable_id, name, artist, album, genre, bpm, key, length_ms, "
                         "start_time, end_time, deck, played FROM history_entry "
                         "WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
    entries = []
    for row, path, title, artist, album, genre, bpm, key, length_ms, start, end, deck, played in rows:
        e = {"row": row, "path": path, "title": title, "artist": artist, "album": album, "genre": genre,
             "bpm": bpm, "key": key, "start": start, "played": played,
             "seconds": (length_ms or 0) / 1000}
        if end and end > 0:
            e["end"] = end
        if str(deck).isdigit():
            e["deck"] = int(deck)
        entries.append(e)
    return entries
