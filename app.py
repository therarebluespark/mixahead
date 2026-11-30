# /// script
# requires-python = ">=3.9"
# dependencies = ["mutagen", "numpy"]
# ///
"""Mix Assistant — live next-track and transition suggestions for Serato DJ.

Run on the laptop that runs Serato:
    uv run app.py                        # uses ~/Music/_Serato_
    uv run app.py --serato /Volumes/USB/_Serato_
    uv run app.py --replay path/to/1234.session    # practise / test with an old set
    uv run --with pyrekordbox app.py --rekordbox   # rekordbox 6/7 instead of Serato (beta)

Then open http://localhost:8765. Add --lan to use it from a tablet or phone on the same Wi-Fi.
Suggestions need only the standard library (plain python3 works). Cue points need numpy,
mutagen and ffmpeg; 'uv run' fetches the first two.
"""
import argparse
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cues
import engine
import rekordbox
import serato

HERE = Path(__file__).parent
MAP_CACHE = Path.home() / "Library" / "Caches" / "mixassist" / "maps.json"
MAP_VERSION = 3  # raise when analysis changes, so old results are redone


class State:
    def __init__(self, serato_dirs, replay=None, master_db=None, src=serato):
        self.serato_dirs = serato_dirs
        self.master_db = master_db  # Serato 4 or rekordbox library; None for Serato 3 and older
        self.src = src              # the module that reads master_db: serato or rekordbox
        self.cue_writing = src is serato  # cues go into Serato's tags, which rekordbox doesn't read
        self.replay = replay        # a .session file, or a Serato 4 session id
        self.replay_pos = 1
        self.direction = "maintain"
        self.same_family = False
        self.crate_pick = ""  # suggestions from: "" any track, "@same" the playing track's crates, or one crate
        self.onair_override = None  # (deck, row) chosen by the DJ
        self._session_cache = (None, 0, [])
        self.library = self._load_library()
        self._by_path = {}
        for t in self.library:
            self._by_path.setdefault(engine.norm_path(t.get("path")), t)
        self._exact_paths = {t["path"] for t in self.library}
        self.cue_jobs = {}  # path -> what the cue panel shows for that track
        self.crate_job = None  # one crate at a time: analysis, then write, then maybe undo
        self._crate_stop = False
        self._cue_lock = threading.Lock()
        self.wanted = []  # tracks on screen, most useful first; map_loop reads their sections
        self.maps, self._map_stamps = self._load_maps()

    def _load_library(self):
        """Database tracks, enriched with BPM/key/genre Serato wrote into past history sessions."""
        by_path = {}
        if self.master_db:
            for t in self.src.read_assets(self.master_db):
                by_path.setdefault(engine.norm_path(t["path"]), t)
        for d in self.serato_dirs:
            if (d / "database V2").exists():
                for t in serato.read_database(d):
                    by_path.setdefault(engine.norm_path(t["path"]), t)
            sessions = d / "History" / "Sessions"
            for f in sorted(sessions.glob("*.session")) if sessions.exists() else []:
                for e in serato.read_session(f):
                    if not e.get("path"):
                        continue
                    t = by_path.setdefault(engine.norm_path(e["path"]), {"path": e["path"], "seconds": 0.0})
                    for k in ("title", "artist", "genre", "key", "bpm"):
                        if e.get(k) and not t.get(k):
                            t[k] = e[k]
                    if not t.get("seconds") and e.get("length"):
                        t["seconds"] = serato._length_to_seconds(e["length"])
        if self.master_db:
            try:
                for path, names in self.src.read_crates(self.master_db).items():
                    t = by_path.get(engine.norm_path(path))
                    if t:
                        t["crates"] = names
            except Exception as e:  # crates only help you find a track; never stop the app for them
                print(f"Crates not read: {e}")
        lib = [t for t in by_path.values() if t.get("title")]
        print(f"Library: {len(lib)} tracks, {sum(1 for t in lib if t.get('bpm'))} with BPM, "
              f"{sum(1 for t in lib if engine.camelot(t.get('key')))} with key")
        return lib

    def session_file(self):
        if isinstance(self.replay, Path):
            return self.replay
        files = [serato.latest_session(d) for d in self.serato_dirs]
        files = [f for f in files if f]
        return max(files, key=lambda f: f.stat().st_mtime) if files else None

    def entries(self):
        """History entries of the session being followed, and a label naming it."""
        if self.master_db and not isinstance(self.replay, Path):
            if self.replay:
                sid, label = self.replay, str(self.replay)
            else:
                latest = self.src.latest_db_session(self.master_db)
                if not latest:
                    return [], None
                sid, label = latest[0], f"{latest[0]} ({latest[1]})"
            # cheap enough to re-read on every poll; new loads land here immediately
            self._session_cache = (sid, 0, self.src.read_db_session(self.master_db, sid))
        else:
            f = self.session_file()
            if not f:
                return [], None
            mtime = f.stat().st_mtime
            if self._session_cache[:2] != (f, mtime):
                self._session_cache = (f, mtime, serato.read_session(f))
            label = f.name
        entries = self._session_cache[2]
        if self.replay:
            entries = entries[: self.replay_pos]
        return entries, label

    def lookup(self, entry):
        """Library record for a history entry (has BPM/key even when history lacks them)."""
        t = self._by_path.get(engine.norm_path(entry.get("path")))
        if t is None:
            return dict(entry)
        merged = dict(t)
        merged.update({k: v for k, v in entry.items() if v and k in ("title", "artist", "key", "bpm", "genre")})
        return merged

    def snapshot(self):
        entries, label = self.entries()
        decks = serato.deck_state(entries)
        current = None
        if self.onair_override:
            deck, row = self.onair_override
            if deck in decks and decks[deck].get("row") == row:
                current = decks[deck]
            else:
                self.onair_override = None  # a new track was loaded on that deck
        if current is None:
            current = self._guess_onair(decks, entries)
        played_entries = [e for e in entries if e.get("played") or (e.get("playtime") or 0) > 45]
        played = {engine.norm_path(e.get("path")) for e in played_entries}
        played_idents = {engine.ident(self.lookup(e)) for e in played_entries}
        result = {
            "session": label,
            "source": "rekordbox" if self.src is rekordbox else "serato",
            "replay": bool(self.replay),
            "replay_pos": self.replay_pos,
            "replay_total": len(self._session_cache[2]),
            "direction": self.direction,
            "same_family": self.same_family,
            "crate_pick": self.crate_pick,
            "crate_note": None,
            "decks": {str(k): self._deck_view(v, v is current) for k, v in sorted(decks.items())},
            "history": [engine.public(self.lookup(e)) for e in entries[-12:]][::-1],
            "current": None,
            "suggestions": [],
            "trend": self._trend(entries),
            "cues": dict(self.cue_jobs),
            "crate_job": self._crate_view(),
        }
        if current:
            cur = self.lookup(current)
            result["current"] = engine.public(cur) | {"deck": current.get("deck")}
            result["timing"] = self._timing(cur, current)
            pool = self.library
            if self.crate_pick:
                want = set(cur.get("crates") or ()) if self.crate_pick == "@same" else {self.crate_pick}
                if want:
                    pool = [t for t in self.library if want & set(t.get("crates") or ())]
                    result["crate_note"] = "from " + ", ".join(sorted(want, key=str.lower)[:3]) + (
                        f" +{len(want) - 3}" if len(want) > 3 else "")
                else:
                    result["crate_note"] = "The playing track isn't in a crate, so this is every track."
            result["suggestions"] = engine.suggest(cur, pool, played, self.direction,
                                                   same_family_only=self.same_family, maps=self.maps,
                                                   played_idents=played_idents)
            result["current_map"] = self.maps.get(cur.get("path"))
            result["tension"] = engine.tension_tips(self.maps.get(cur.get("path")), self.direction)
            result["loops"] = engine.loop_tips(self.maps.get(cur.get("path")), self.direction)
            self.wanted = [cur.get("path")] + [s["track"]["path"] for s in result["suggestions"]]
        return result

    def _guess_onair(self, decks, entries):
        """With two decks loaded, the one loaded earlier is usually the one playing out;
        the newer load is being cued. If only one is loaded, it's that one."""
        loaded = [e for e in decks.values() if e.get("start") and engine.is_song(self.lookup(e))]
        if not loaded:
            return entries[-1] if entries else None
        if len(loaded) == 1:
            return loaded[0]
        loaded.sort(key=lambda e: e["start"])
        newest, older = loaded[-1], loaded[-2]
        if not self.replay:
            now = time.time()
            # once the newer track has been playing a while, it has taken over
            if now - newest["start"] > 150:
                return newest
            # a track loaded longer ago than it lasts has finished, even if it's still on the deck
            length = self.lookup(older).get("seconds") or 0
            if length and now - older["start"] > length + 60:
                return newest
        return older

    def _deck_view(self, e, onair):
        t = engine.public(self.lookup(e))
        return t | {"row": e.get("row"), "onair": onair, "start": e.get("start")}

    def _timing(self, cur, entry):
        bpm = cur.get("bpm") or 0
        info = {"bar_seconds": round(engine.bars_to_seconds(1, bpm), 2) if bpm else None,
                "phrase16": round(engine.bars_to_seconds(16, bpm)) if bpm else None}
        if not self.replay and entry.get("start"):
            elapsed = time.time() - entry["start"]
            info["elapsed"] = round(elapsed)
            if cur.get("seconds"):
                info["remaining"] = round(cur["seconds"] - elapsed)
        return info

    def on_deck(self, path):
        """True while Serato has this track loaded. It may rewrite the tags when it unloads."""
        if self.master_db:
            latest = self.src.latest_db_session(self.master_db)
            entries = self.src.read_db_session(self.master_db, latest[0]) if latest else []
        else:
            entries = self.entries()[0]
        return any(e.get("path") == path and not e.get("end") for e in serato.deck_state(entries).values())

    def cue_action(self, action, path, slots=(), loop_slots=()):
        """Start an analysis, or write or undo a track's cues. Progress shows up in cue_jobs."""
        if not self.cue_writing:
            return {"error": "Cue points are written in Serato's format, so they're off in rekordbox mode."}
        if path not in self._exact_paths and not any(e.get("path") == path for e in self.entries()[0]):
            return {"error": "Unknown track."}  # library, or loaded since the app started
        with self._cue_lock:
            job = self.cue_jobs.get(path, {})
            if job.get("status") == "working":
                return {"ok": True}
            if action == "analyze":
                p = cues.local_path(path)
                cloud = bool(p) and cues.is_cloud_only(p)
                self.cue_jobs[path] = {"status": "working",
                                       "message": "Downloading from OneDrive…" if cloud else "Analysing…"}
                threading.Thread(target=self._analyze, args=(path,), daemon=True).start()
            elif action == "write" and job.get("status") == "ready":
                chosen = [c for c in job["cues"] if c["slot"] in slots]
                loops = [x for x in job["loops"] if x["slot"] in loop_slots]
                if chosen or loops:
                    self.cue_jobs[path] = dict(job, status="queued", chosen=chosen, chosen_loops=loops)
                    self._flush_cues()
            elif action == "cancel" and job.get("status") == "queued":
                self.cue_jobs[path] = dict(job, status="ready")
            elif action == "undo" and job.get("status") == "written":
                if self.on_deck(path):
                    return {"error": "Eject the track first."}
                self._guarded(path, job, lambda: cues.undo_last(path), "undone")
        return {"ok": True}

    # ---------- a whole crate ----------

    def crate_list(self):
        if not self.master_db:
            return []
        return [{"name": n, "count": len(p)} for n, p in self.src.crate_tracks(self.master_db).items()]

    def _crate_view(self):
        j = self.crate_job
        if not j:
            return None
        return {k: j[k] for k in ("crate", "status", "include", "done", "total")} | {"tracks": [
            {k: t.get(k) for k in ("path", "title", "artist", "state", "message")}
            | {"cues": [c["label"] for c in t.get("cues", [])], "loops": [x["label"] for x in t.get("loops", [])]}
            for t in j["tracks"]]}

    def crate_action(self, action, crate=None, include="both", skip=()):
        """analyze / write / undo / stop for every track in a crate, one track at a time in the background."""
        j = self.crate_job
        busy = j and j["status"] in ("analysing", "writing", "undoing")
        if action == "stop":
            self._crate_stop = True
            return {"ok": True}
        if busy:
            return {"error": "Still working on the last crate. Stop it first."}
        if not self.cue_writing:
            return {"error": "Cue points are written in Serato's format, so they're off in rekordbox mode."}
        if action == "analyze":
            paths = self.src.crate_tracks(self.master_db).get(crate) if self.master_db else None
            if paths is None:
                return {"error": "Crate not found."}
            include = include if include in ("both", "cues", "loops") else "both"
            tracks = []
            for path in paths:
                t = self._by_path.get(engine.norm_path(path)) or {}
                tracks.append({"path": path, "title": t.get("title") or Path(path).stem, "artist": t.get("artist"),
                               "state": "waiting"})
            self.crate_job = {"crate": crate, "status": "analysing", "include": include,
                              "done": 0, "total": len(tracks), "tracks": tracks}
            target = self._crate_analyze
        elif action == "write" and j and j["status"] == "ready":
            skip = set(skip)
            for t in j["tracks"]:
                if t["state"] == "ready" and t["path"] in skip:
                    t["state"] = "skipped"
            todo = [t for t in j["tracks"] if t["state"] == "ready"]
            if not todo:
                return {"error": "Nothing to write."}
            j.update(status="writing", done=0, total=len(todo))
            target = self._crate_write
        elif action == "undo" and j and j["status"] == "written":
            j.update(status="undoing", done=0, total=sum(t["state"] == "written" for t in j["tracks"]))
            target = self._crate_undo
        else:
            return {"error": "Not possible right now."}
        self._crate_stop = False
        threading.Thread(target=target, daemon=True).start()
        return {"ok": True}

    def _crate_analyze(self):
        j = self.crate_job
        for t in j["tracks"]:
            if self._crate_stop:
                t.update(state="off", message="Stopped before this track.")
                continue
            path = t["path"]
            why = cues.problem(path)
            p = cues.local_path(path) if not why else None
            if not why and cues.is_cloud_only(p):
                why = "In OneDrive only. Download it first, so the whole crate doesn't download at once."
            if why:
                t.update(state="off", message=why)
            else:
                t["state"] = "working"
                try:
                    done = subprocess.run(["nice", "-n", "15", sys.executable, str(HERE / "cues.py"), "--analyze", path],
                                          capture_output=True, text=True, timeout=180)
                    r = json.loads(done.stdout)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    r = {"error": "Couldn't analyse this track."}
                if r.get("error"):
                    t.update(state="off", message=r["error"])
                else:
                    t["cues"] = r["cues"] if j["include"] != "loops" else []
                    t["loops"] = r["loops"] if j["include"] != "cues" else []
                    if t["cues"] or t["loops"]:
                        t["state"] = "ready"
                    else:
                        t.update(state="off", message="Nothing to add: its cues and loops already cover it, or the slots are full.")
            j["done"] += 1
        j["status"] = "ready"

    def _crate_write(self):
        j = self.crate_job
        for t in j["tracks"]:
            if t["state"] != "ready":
                continue
            if self._crate_stop:
                t.update(state="off", message="Stopped before this track.")
            elif self.on_deck(t["path"]):
                t.update(state="off", message="On a deck. Eject it, then write it from its own Cues & loops.")
            else:
                try:
                    cues.write_cues(t["path"], t["cues"], t["loops"])
                    t.update(state="written", message=None)
                    self.cue_jobs.pop(t["path"], None)  # its own panel re-reads the track
                except cues.CueError as e:
                    t.update(state="off", message=str(e))
                except Exception as e:
                    t.update(state="off", message=f"Nothing was written: {e}")
            j["done"] += 1
        j["status"] = "written"

    def _crate_undo(self):
        j = self.crate_job
        for t in j["tracks"]:
            if t["state"] != "written":
                continue
            if self.on_deck(t["path"]):
                t["message"] = "On a deck, so not undone. Eject it and press Undo again."
            else:
                try:
                    cues.undo_last(t["path"])
                    t.update(state="undone", message=None)
                except Exception as e:
                    t["message"] = f"Not undone: {e}"
            j["done"] += 1
        j["status"] = "written" if any(t["state"] == "written" for t in j["tracks"]) else "undone"

    def _analyze(self, path):
        try:
            job = dict(cues.analyze(path), status="ready")
        except cues.CueError as e:
            job = {"status": "error", "message": str(e)}
        except Exception as e:
            job = {"status": "error", "message": f"Couldn't analyse this track: {e}"}
        self.cue_jobs[path] = job

    def _guarded(self, path, job, step, status):
        try:
            step()
            self.cue_jobs[path] = dict(job, status=status)
        except cues.CueError as e:
            self.cue_jobs[path] = dict(job, status="error", message=str(e))
        except Exception as e:
            self.cue_jobs[path] = dict(job, status="error", message=f"Nothing was written: {e}")

    def _flush_cues(self):
        """Write queued cues for tracks that are off the decks and have been for a few seconds."""
        for path, job in list(self.cue_jobs.items()):
            if job.get("status") != "queued":
                continue
            if self.on_deck(path):
                self.cue_jobs[path] = dict(job, waiting=True, clear_at=None)
            elif job.get("waiting") and not job.get("clear_at"):
                self.cue_jobs[path] = dict(job, clear_at=time.time() + 5)  # let Serato finish its own save
            elif not job.get("waiting") or time.time() >= job["clear_at"]:
                self._guarded(path, job, lambda: cues.write_cues(path, job["chosen"], job["chosen_loops"]), "written")

    def cue_loop(self):
        while True:
            time.sleep(3)
            try:
                with self._cue_lock:
                    self._flush_cues()
            except Exception as e:
                print(f"Cue queue: {e}")

    def _load_maps(self):
        try:
            saved = json.loads(MAP_CACHE.read_text())
        except (OSError, ValueError):
            return {}, {}
        if saved.get("version") != MAP_VERSION:
            return {}, {}
        return saved["maps"], saved["stamps"]

    def _read_map(self, path):
        """Refresh one track's sections. True if that took an analysis, which is the slow part."""
        p = cues.local_path(path)
        if not p or "://" in path:
            return False
        if cues.is_cloud_only(p):  # reading any of it would download the whole file
            self.maps[path] = {"status": "cloud"}
            return False
        stamp = p.stat().st_mtime_ns  # Serato's saves change this, so edited hot cues get picked up
        if self._map_stamps.get(path) == stamp:
            return False
        try:
            done = subprocess.run(["nice", "-n", "15", sys.executable, str(HERE / "cues.py"), path],
                                  capture_output=True, text=True, timeout=120)
            self.maps[path] = json.loads(done.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.maps[path] = {"status": "none", "message": "Couldn't read this track."}
        self._map_stamps[path] = stamp
        MAP_CACHE.parent.mkdir(parents=True, exist_ok=True)
        MAP_CACHE.write_text(json.dumps({"version": MAP_VERSION, "maps": self.maps, "stamps": self._map_stamps}))
        return True

    def map_loop(self):
        while True:
            time.sleep(1)
            try:
                any(self._read_map(path) for path in list(self.wanted) if path)  # one at a time, then look again
            except Exception as e:
                print(f"Track map: {e}")

    def _trend(self, entries):
        bpms = [self.lookup(e).get("bpm") for e in entries[-8:]]
        bpms = [b for b in bpms if b]
        return {"bpms": bpms}


def make_handler(state, lan=False):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
            if url.path == "/":
                body = (HERE / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/api/crates":
                self._json(state.crate_list())
            elif url.path == "/api/state":
                self._json(state.snapshot())
            elif url.path == "/api/set":
                if q.get("direction") in ("maintain", "build", "cool"):
                    state.direction = q["direction"]
                if "crate_pick" in q:
                    state.crate_pick = q["crate_pick"]
                if "same_family" in q:
                    state.same_family = q["same_family"] == "1"
                if "onair" in q:
                    entries, _ = state.entries()
                    deck = int(q["onair"])
                    e = serato.deck_state(entries).get(deck)
                    state.onair_override = (deck, e.get("row")) if e else None
                if "replay_step" in q and state.replay:
                    total = len(state._session_cache[2]) or 1
                    state.replay_pos = max(1, min(total, state.replay_pos + int(q["replay_step"])))
                    state.onair_override = None
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            # Without --lan, only a page served from this Mac may write cues (blocks DNS rebinding)
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if not lan and host not in ("localhost", "127.0.0.1"):
                return self._json({"error": "forbidden"}, 403)
            # JSON only: a web page can't send this type to us without a CORS check, which we don't pass
            if self.path not in ("/api/cues", "/api/crate") or self.headers.get("Content-Type") != "application/json":
                return self._json({"error": "not found"}, 404)
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/api/crate":
                return self._json(state.crate_action(q.get("action"), q.get("crate"), q.get("include", "both"),
                                                     q.get("skip", ())))
            self._json(state.cue_action(q.get("action"), q.get("path"), q.get("slots", ()), q.get("loops", ())))

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serato", action="append", type=Path,
                    help="_Serato_ folder (repeat for external drives). Default: ~/Music/_Serato_")
    ap.add_argument("--replay", help="step through an old set instead of the live one: "
                                     "a .session file, or a Serato 4 session number")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--rekordbox", action="store_true",
                    help="follow rekordbox 6/7 instead of Serato (beta; run with 'uv run --with pyrekordbox')")
    ap.add_argument("--lan", action="store_true",
                    help="also allow phones and tablets on the same network (anyone on it can open the page)")
    args = ap.parse_args()
    src = rekordbox if args.rekordbox else serato
    replay = args.replay
    if args.rekordbox:
        dirs, master_db = [], rekordbox.default_master_db()
        if not master_db.exists():
            raise SystemExit(f"No rekordbox library at {master_db}. Open rekordbox once first.")
        if rekordbox.MISSING:
            raise SystemExit("rekordbox mode needs pyrekordbox. Start it with: uv run --with pyrekordbox app.py --rekordbox")
        print(f"rekordbox library: {master_db} (read from a copy)")
    else:
        dirs = [p for p in (args.serato or [serato.default_serato_dir()]) if p.exists()]
        master_db = serato.default_master_db()
        master_db = master_db if master_db.exists() else None
        if not dirs and not master_db:
            raise SystemExit("No _Serato_ folder found. Pass it with --serato /path/to/_Serato_")
        if replay:
            replay = int(replay) if replay.isdigit() and master_db else Path(replay)
        if master_db:
            print(f"Serato 4 library: {master_db}")
    state = State(dirs, replay, master_db, src)
    threading.Thread(target=state.cue_loop, daemon=True).start()
    if not cues.MISSING:
        threading.Thread(target=state.map_loop, daemon=True).start()
    if args.lan:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = "localhost"
        print(f"Mix Assistant running: http://localhost:{args.port}  (tablet: http://{ip}:{args.port})")
        print("Anyone on this network can open it and write cues. Leave out --lan on shared Wi-Fi.")
    else:
        print(f"Mix Assistant running: http://localhost:{args.port}  (for a phone or tablet, restart with --lan)")
    bind = "0.0.0.0" if args.lan else "127.0.0.1"
    ThreadingHTTPServer((bind, args.port), make_handler(state, args.lan)).serve_forever()


if __name__ == "__main__":
    main()
