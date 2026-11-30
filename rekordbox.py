"""Read rekordbox 6/7's library and play history, for `app.py --rekordbox`.

rekordbox keeps everything in ~/Library/Pioneer/rekordbox/master.db, encrypted with SQLCipher.
pyrekordbox knows how to unlock it. We never open rekordbox's own file: when it changes, we copy
it (with its -wal and -shm files, which hold the newest changes) and read the copy.

The functions mirror serato.py's Serato 4 ones, so app.py can use either:
read_assets, read_crates, crate_tracks, latest_db_session, read_db_session.

What rekordbox doesn't record: which deck a track is on, or when it was unloaded. History only
lists the tracks played, in order, with the time each was added.
"""
import shutil
import threading
from datetime import datetime
from pathlib import Path

CACHE = Path.home() / "Library" / "Caches" / "mixassist" / "rekordbox"
_SIDECARS = ("", "-wal", "-shm")
_lock = threading.Lock()
_open = {"stamp": None, "db": None}

try:
    from pyrekordbox import Rekordbox6Database
    from sqlalchemy import text
    MISSING = None
except ImportError as e:  # plain python3 without uv: say how to fix it instead of crashing
    MISSING = e.name or "pyrekordbox"


def default_master_db():
    return Path.home() / "Library" / "Pioneer" / "rekordbox" / "master.db"


def _stamp(db):
    out = []
    for s in _SIDECARS:
        f = Path(str(db) + s)
        st = f.stat() if f.exists() else None
        out.append((st.st_mtime_ns, st.st_size) if st else None)
    return tuple(out)


def _rows(db, sql, params=None):
    """Run one query on a fresh-enough copy of master.db."""
    if MISSING:
        raise RuntimeError(f"rekordbox mode needs pyrekordbox. Start the app with 'uv run app.py --rekordbox' "
                           f"({MISSING} is missing).")
    with _lock:
        stamp = _stamp(db)
        if _open["stamp"] != stamp:
            if _open["db"]:
                _open["db"].close()
                _open["db"] = None
            CACHE.mkdir(parents=True, exist_ok=True)
            for s in _SIDECARS:
                src, dst = Path(str(db) + s), CACHE / ("master.db" + s)
                if src.exists():
                    shutil.copy2(src, dst)
                elif dst.exists():
                    dst.unlink()
            _open["db"] = Rekordbox6Database(CACHE / "master.db")
            _open["stamp"] = stamp
        return _open["db"].session.execute(text(sql), params or {}).fetchall()


def _epoch(s):
    """'2026-11-30 02:57:15.507 +00:00' -> seconds since 1970."""
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f %z").timestamp()
    except ValueError:
        try:
            return datetime.strptime(s, "%Y-%m-%d %H:%M:%S %z").timestamp()
        except ValueError:
            return None


_TRACK = ("SELECT c.ID, c.FolderPath, c.Title, a.Name, al.Name, g.Name, c.BPM, k.ScaleName, c.Length, c.Commnt "
          "FROM djmdContent c LEFT JOIN djmdArtist a ON a.ID = c.ArtistID "
          "LEFT JOIN djmdAlbum al ON al.ID = c.AlbumID LEFT JOIN djmdGenre g ON g.ID = c.GenreID "
          "LEFT JOIN djmdKey k ON k.ID = c.KeyID ")


def _track(row):
    _id, path, title, artist, album, genre, bpm, key, length, comment = row
    return {"path": path, "title": title or Path(path or "").stem, "artist": artist, "album": album,
            "genre": genre, "bpm": (bpm or 0) / 100, "key": key, "seconds": float(length or 0),
            "comment": comment}


def read_assets(db):
    """Track dicts in the same shape as serato.read_assets. Paths are absolute."""
    rows = _rows(db, _TRACK + "WHERE c.rb_local_deleted = 0 AND c.FolderPath != ''")
    return [_track(r) for r in rows]


def _playlists(db):
    """{playlist id: "folder › playlist"} for ordinary playlists (not folders or smart lists)."""
    boxes = {i: (parent, name, attr) for i, parent, name, attr in
             _rows(db, "SELECT ID, ParentID, Name, Attribute FROM djmdPlaylist WHERE rb_local_deleted = 0")}

    def name(i):
        parts = []
        while i in boxes and len(parts) < 8:
            parts.append((boxes[i][1] or "").strip())
            i = boxes[i][0]
        return " › ".join(reversed(parts))

    # 0 playlist, 1 folder, 4 smart playlist. rekordbox makes "CUE Analysis Playlist" itself.
    return {i: name(i) for i, (_, n, attr) in boxes.items() if attr == 0 and n != "CUE Analysis Playlist"}


def crate_tracks(db):
    """{"folder › playlist": [track path, ...]} in rekordbox's order."""
    names = _playlists(db)
    rows = _rows(db, "SELECT sp.PlaylistID, c.FolderPath FROM djmdSongPlaylist sp "
                     "JOIN djmdContent c ON c.ID = sp.ContentID "
                     "WHERE sp.rb_local_deleted = 0 AND c.rb_local_deleted = 0 ORDER BY sp.TrackNo")
    out = {}
    for pid, path in rows:
        if pid in names:
            paths = out.setdefault(names[pid], [])
            if path not in paths:
                paths.append(path)
    return dict(sorted(out.items(), key=lambda kv: kv[0].lower()))


def read_crates(db):
    """{track path: ["folder › playlist", ...]}"""
    out = {}
    for name, paths in crate_tracks(db).items():
        for p in paths:
            out.setdefault(p, []).append(name)
    return {p: sorted(n, key=str.lower) for p, n in out.items()}


def latest_db_session(db):
    """(id, name) of the newest history list, or None. rekordbox starts one per day you play."""
    rows = _rows(db, "SELECT ID, Name FROM djmdHistory WHERE Attribute = 0 AND rb_local_deleted = 0 "
                     "ORDER BY created_at DESC LIMIT 1")
    return tuple(rows[0]) if rows else None


def read_db_session(db, session_id):
    """Entries of one history list in play order, shaped like serato.read_db_session's (no deck)."""
    rows = _rows(db, "SELECT sh.ID, sh.created_at, " + _TRACK[len("SELECT "):] +
                 "JOIN djmdSongHistory sh ON sh.ContentID = c.ID "
                 "WHERE sh.HistoryID = :sid AND sh.rb_local_deleted = 0 ORDER BY sh.TrackNo, sh.created_at",
                 {"sid": str(session_id)})
    entries = []
    for row in rows:
        e = _track(row[2:])
        e.update(row=row[0], start=_epoch(row[1]), played=1)  # history only lists tracks that played
        entries.append(e)
    return entries
