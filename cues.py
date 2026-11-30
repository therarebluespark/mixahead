"""Find useful cue points in a track and write them to Serato's tags.

Serato DJ 4 still keeps cues and beatgrids inside the audio file, as ID3 GEOB frames:
'Serato BeatGrid', 'Serato Markers2' (all 8 hot cues) and the older 'Serato Markers_'
(first 5 hot cues). Serato writes both marker tags, so we do too.

Analysis is energy based: bass per bar separates breakdowns from drops. It suits house, techno
and other four-to-the-floor music best. Every cue sits on a bar line of Serato's own beatgrid, so
it lines up with what Serato plays regardless of decoder offsets.

Writing never touches existing hot cues, and works on a temp copy that is checked (same audio,
same other tags) before it replaces the original. Old marker data goes to BACKUP_FILE first.
"""
import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

try:
    import numpy as np
    from mutagen.aiff import AIFF
    from mutagen.id3 import GEOB, ID3
    MISSING = None
except ImportError as e:
    MISSING = e.name

SUPPORTED = (".mp3", ".aif", ".aiff")
SLOTS = 8           # hot cues on the DDJ-1000SRT
LEGACY_SLOTS = 5    # hot cues that 'Serato Markers_' can hold
LOOP_SLOTS = 8      # saved loops
LOOP_COLOR = "27aae1"  # the blue Serato gives a new saved loop
BACKUP_FILE = Path.home() / "Music" / "mixassist-backups" / "cues.jsonl"
SF_DATALESS = 0x40000000  # macOS flag: file content is still in the cloud

# Lower number wins when there are more ideas than free slots. Colours are from Serato's palette.
KINDS = {
    "Intro":     (0, "00cc00"),
    "Drop":      (1, "cc0000"),
    "Mix Out":   (2, "0044cc"),
    "Breakdown": (3, "cc8800"),
    "Outro":     (4, "8800cc"),
    "Beat In":   (5, "00cccc"),
    "Build":     (6, "cccc00"),
    "Lift":      (7, "cc00cc"),
}


class CueError(Exception):
    """A reason shown to the DJ, not a bug."""


# ---------- paths ----------

def local_path(path):
    """Absolute file for a Serato portable path; older entries use the pre-CloudStorage OneDrive folder."""
    if not path or "://" in path:
        return None
    p = Path("/" + path.lstrip("/"))
    if not p.exists():
        old = str(Path.home() / "OneDrive")
        new = str(Path.home() / "Library" / "CloudStorage" / "OneDrive-Personal")
        if str(p).startswith(old + "/"):
            p = Path(new + str(p)[len(old):])
    return p if p.exists() else None


def problem(path):
    """Why cues can't be set on this track, or None."""
    if MISSING:
        return f"Start the app with 'uv run app.py' to enable cue points ({MISSING} is missing)."
    if path and "://" in path:
        return "Streaming track: there is no file to store cue points in."
    p = local_path(path)
    if not p:
        return "File not found on this Mac."
    if p.suffix.lower() not in SUPPORTED:
        return f"{p.suffix.lstrip('.').upper()} files aren't supported yet (MP3 and AIFF only)."
    return None


def is_cloud_only(p):
    return bool(os.stat(p).st_flags & SF_DATALESS)


# ---------- tag formats ----------

def _load(p):
    """Tag object plus its ID3 minor version, with frames kept exactly as stored."""
    if Path(p).suffix.lower() == ".mp3":
        tags = ID3(str(p), translate=False)
    else:
        tags = AIFF(str(p), translate=False).tags
    if tags is None:
        raise CueError("Serato hasn't saved its data to this file yet. It does when you eject the track, so try again after that.")
    if tags.version[1] not in (3, 4):
        raise CueError(f"ID3v2.{tags.version[1]} tags aren't supported.")
    return tags


def _geob(tags, name):
    return tags.get("GEOB:" + name)


def parse_beatgrid(data):
    """[(position seconds, beats to next marker or None, bpm or None)] from 'Serato BeatGrid'."""
    (count,) = struct.unpack(">I", data[2:6])
    out = []
    for i in range(count):
        pos, rest = data[6 + i * 8:10 + i * 8], data[10 + i * 8:14 + i * 8]
        pos = struct.unpack(">f", pos)[0]
        if i == count - 1:
            out.append((pos, None, struct.unpack(">f", rest)[0]))
        else:
            out.append((pos, struct.unpack(">I", rest)[0], None))
    return out


def beat_times(grid, duration):
    """Every beat of the track, extended backwards from the first marker."""
    beats = []
    for i, (pos, n, bpm) in enumerate(grid):
        if n is not None:
            step = (grid[i + 1][0] - pos) / n
            beats += [pos + k * step for k in range(n)]
        else:
            step = 60 / bpm
            t = pos
            while t < duration:
                beats.append(t)
                t += step
    first_step = beats[1] - beats[0]
    t = beats[0] - first_step
    lead = []
    while t >= 0:
        lead.append(t)
        t -= first_step
    return lead[::-1] + beats


def decode_markers2(payload):
    """Entries of 'Serato Markers2' as [(name, data)]."""
    b64 = payload[2:].split(b"\0")[0].replace(b"\n", b"")
    b64 += b"A" * (-len(b64) % 4)
    raw = base64.b64decode(b64)
    entries, i = [], 2
    while i < len(raw) and raw[i]:
        end = raw.index(b"\0", i)
        (n,) = struct.unpack(">I", raw[end + 1:end + 5])
        entries.append((raw[i:end].decode(), raw[end + 5:end + 5 + n]))
        i = end + 5 + n
    return entries


def encode_markers2(entries, size):
    raw = b"\x01\x01" + b"".join(
        name.encode() + b"\0" + struct.pack(">I", len(d)) + d for name, d in entries) + b"\0"
    # most tags end like this; Serato 4 sometimes ends with '=' instead, but reads both
    b64 = base64.b64encode(raw).rstrip(b"=")
    lines = b"\n".join(b64[i:i + 72] for i in range(0, len(b64), 72))
    return (b"\x01\x01" + lines + b"\0").ljust(size, b"\0")


def existing_cues(entries):
    """{slot: position ms} of the hot cues already on the track."""
    return {d[1]: struct.unpack(">I", d[2:6])[0] for name, d in entries if name == "CUE"}


def existing_loops(entries):
    """{slot: (start ms, end ms)} of the saved loops already on the track."""
    return {d[1]: struct.unpack(">II", d[2:10]) for name, d in entries if name == "LOOP"}


def _loop_entry(slot, start, end, label):
    return ("LOOP", b"\0" + bytes([slot]) + struct.pack(">II", start, end) + b"\xff" * 4
            + b"\0" + bytes.fromhex(LOOP_COLOR) + b"\0\0" + label.encode() + b"\0")


def _cue_entry(slot, ms, color, label):
    return ("CUE", b"\0" + bytes([slot]) + struct.pack(">I", ms) + b"\0" + bytes.fromhex(color)
            + b"\0\0" + label.encode() + b"\0")


def _pack7(value, n):
    return bytes((value >> (7 * (n - 1 - i))) & 0x7F for i in range(n))


def _legacy_set(payload, slot, ms, color):
    """'Serato Markers_' with one hot cue filled in. Entries are 22 bytes after a 6-byte header."""
    entry = (_pack7(ms, 5) + b"\x7f" * 5 + b"\0" + b"\x7f" * 5
             + _pack7(int(color, 16), 4) + b"\x01\0")
    at = 6 + slot * 22
    return payload[:at] + entry + payload[at + 22:]


def _legacy_set_loop(payload, slot, start, end):
    """'Serato Markers_' with one saved loop filled in. Loops follow the 5 hot cue entries."""
    entry = (_pack7(start, 5) + _pack7(end, 5) + b"\0" + b"\x7f" * 5
             + _pack7(int(LOOP_COLOR, 16), 4) + b"\x03\0")
    at = 6 + (LEGACY_SLOTS + slot) * 22
    return payload[:at] + entry + payload[at + 22:]


# ---------- analysis ----------

def _bands(p, duration):
    """Low/mid/high power over time, about 10 ms per frame, plus the frame length in seconds."""
    rate, n, hop = 11025, 1024, 128
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-ac", "1", "-ar", str(rate),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if len(x) < n:
        raise CueError("Couldn't decode this file.")
    freqs = np.fft.rfftfreq(n, 1 / rate)
    masks = [(freqs >= 30) & (freqs < 150), (freqs >= 150) & (freqs < 2500), freqs >= 2500]
    window = np.hanning(n).astype(np.float32)
    starts = np.arange(0, len(x) - n, hop)
    out = np.empty((len(starts), 3), dtype=np.float32)
    for i in range(0, len(starts), 4096):  # in blocks, so a long track doesn't need gigabytes
        idx = starts[i:i + 4096, None] + np.arange(n)
        spec = np.abs(np.fft.rfft(x[idx] * window, axis=1)) ** 2
        for b, m in enumerate(masks):
            out[i:i + 4096, b] = spec[:, m].sum(axis=1)
    return out, hop / rate


def _runs(flags):
    """[(value, start, end)] of consecutive equal values."""
    runs, s = [], 0
    for i in range(1, len(flags) + 1):
        if i == len(flags) or flags[i] != flags[s]:
            runs.append((bool(flags[s]), s, i))
            s = i
    return runs


def _bass_on(bass_db):
    """Bars with a bassline or kick, ignoring fills too short to be a real section."""
    flags = list(bass_db > -9)
    changed = True
    while changed:
        changed = False
        runs = _runs(flags)
        for k, (val, s, e) in enumerate(runs):
            if 0 < k < len(runs) - 1 and e - s < (4 if not val else 2):
                flags[s:e] = [not val] * (e - s)
                changed = True
                break
    return flags


def find_points(bass_db, total_db, steady):
    """[(kind, bar index)] from per-bar levels in dB, 0 dB being a loud part of the track."""
    sounding = np.nonzero(total_db > -30)[0]
    if len(sounding) < 8:
        return []
    start, end = int(sounding[0]), int(sounding[-1]) + 1
    runs = [r for r in _runs(_bass_on(bass_db)) if r[2] > start and r[1] < end]
    on = [r for r in runs if r[0]]
    points = [("Intro", start)]
    if not on:
        return points
    if on[0][1] - start >= 4:
        points.append(("Beat In", on[0][1]))
    for val, s, e in runs:
        if val or s <= on[0][1] or e >= on[-1][2]:
            continue
        drop = next((b for b in range(e, min(e + 8, len(steady))) if steady[b]), e)
        points.append(("Breakdown", s))
        points.append(("Drop", drop))
        if e - s >= 16:
            points.append(("Build", drop - 8))
    if not any(k == "Drop" for k, _ in points):
        # no breakdowns (common outside dance music): mark the biggest step ups in level instead
        steps = [(float(total_db[b:b + 8].mean() - total_db[b - 8:b].mean()), b)
                 for b in range(start + 8, end - 8, 4)]
        for rise, b in sorted(steps, reverse=True)[:2]:
            if rise >= 3 and all(abs(b - p) >= 16 for _, p in points):
                points.append(("Lift", b))
    last = on[-1][2]
    if end - last >= 4:
        points.append(("Outro", last))
    if last - 32 > on[0][1] and all(abs(last - 32 - p) >= 8 for _, p in points):
        points.append(("Mix Out", last - 32))
    return points


def _scan(p, tags):
    """Sections of a track, from its audio: ([(kind, ms, bar index)], ms per bar, duration in seconds)."""
    grid_frame, m2 = _geob(tags, "Serato BeatGrid"), _geob(tags, "Serato Markers2")
    if not m2 or not grid_frame or not parse_beatgrid_ok(grid_frame.data):
        raise CueError("No beatgrid in the file yet. Serato saves it when you eject the track. If Serato hasn't analysed it, analyse it first.")
    duration = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
        capture_output=True, text=True, check=True).stdout.strip())
    beats = beat_times(parse_beatgrid(grid_frame.data), duration)
    power, frame = _bands(p, duration)

    idx = np.clip((np.array(beats) / frame).astype(int), 0, len(power) - 1)
    per_beat = np.array([power[a:max(b, a + 1)].mean(axis=0) for a, b in zip(idx[:-1], idx[1:])])

    # bar lines as Serato draws them: every 4 beats counted from the grid's first marker
    grid = parse_beatgrid(grid_frame.data)
    phase = sum(b < grid[0][0] - 1e-6 for b in beats) % 4
    bar_starts = list(range(phase, len(per_beat) - 3, 4))
    bars = [beats[b] for b in bar_starts]
    per_bar = np.array([per_beat[b:b + 4].mean(axis=0) for b in bar_starts])

    bass = 10 * np.log10(per_bar[:, 0] + 1e-9)
    total = 10 * np.log10(per_bar.sum(axis=1) + 1e-9)
    # risers and fake-outs get loud too: a real drop is followed by 2 bars of bass at full level
    level = 10 * np.log10(per_beat[:, 0] + 1e-9)
    level -= np.percentile(level, 80)
    steady = [level[b:b + 8].min() > -3.5 for b in bar_starts]
    points = find_points(bass - np.percentile(bass, 80), total - np.percentile(total, 80), steady)
    found = [(kind, int(round(max(bars[bar], 0) * 1000)), bar) for kind, bar in sorted(points, key=lambda x: x[1])]
    return found, 4000 * (beats[1] - beats[0]), duration


def _loop_ideas(found, bar_ms, duration):
    """Loops worth saving, most useful first: [(label, start ms, bars)]."""
    ideas = []
    for i, (kind, ms, _) in enumerate(found):
        room = (found[i + 1][1] - ms) / bar_ms if i + 1 < len(found) else (duration * 1000 - ms) / bar_ms
        if kind == "Outro" and room >= 4:
            ideas.append((0, "Outro Loop", ms, 4))
        elif kind == "Intro" and room >= 4:
            ideas.append((1, "Intro Loop", ms, 4))
        elif kind == "Breakdown" and room >= 4:
            ideas.append((2, "Breakdown Loop", ms, 8 if room >= 8 else 4))
        elif kind == "Drop" and room >= 12:
            ideas.append((3, "Peak Loop", int(ms + 8 * bar_ms), 4))
    return [x[1:] for x in sorted(ideas, key=lambda x: (x[0], x[2]))]


def analyze(path):
    """Proposed cues and saved loops for a track, with what's there already."""
    why = problem(path)
    if why:
        raise CueError(why)
    p = local_path(path)
    tags = _load(p)
    found, bar_ms, duration = _scan(p, tags)
    entries = decode_markers2(_geob(tags, "Serato Markers2").data)
    existing = existing_cues(entries)
    saved = existing_loops(entries)
    free = [s for s in range(SLOTS) if s not in existing]
    fresh = []
    drops = 0
    for kind, ms, bar in found:
        if any(abs(ms - e) < 2 * bar_ms for e in existing.values()):
            continue  # you already have a cue here
        label = kind
        if kind == "Drop":
            drops += 1
            label = f"Drop {drops}"
        fresh.append({"kind": kind, "label": label, "ms": ms, "color": KINDS[kind][1], "bar": bar + 1})
    keep = sorted(fresh, key=lambda c: (KINDS[c["kind"]][0], c["ms"]))[:len(free)]
    keep.sort(key=lambda c: c["ms"])
    for slot, c in zip(free, keep):
        c["slot"] = slot
    open_loops = [s for s in range(LOOP_SLOTS) if s not in saved]
    loops = []
    for label, ms, bars in _loop_ideas(found, bar_ms, duration):
        end = int(round(ms + bars * bar_ms))
        if len(loops) < len(open_loops) and not any(ms < e and end > s for s, e in saved.values()):
            loops.append({"slot": open_loops[len(loops)], "label": label, "ms": ms, "end_ms": end, "bars": bars})
    loops.sort(key=lambda x: x["ms"])
    for slot, x in zip(open_loops, loops):
        x["slot"] = slot
    return {"cues": keep, "loops": loops, "existing": sorted(existing.values()), "free": len(free),
            "saved_loops": sorted(saved.values()), "duration": round(duration, 1)}


def _hot_cues(entries):
    """[(slot, ms, label)] of a track's hot cues."""
    return [(d[1], struct.unpack(">I", d[2:6])[0], d[12:].split(b"\0")[0].decode("utf-8", "replace"))
            for name, d in entries if name == "CUE"]


def track_map(path):
    """Where a track's sections are, for planning a mix. Hot cues named after a section beat the analysis."""
    why = problem(path)
    if why:
        raise CueError(why)
    p = local_path(path)
    tags = _load(p)
    found, bar_ms, duration = _scan(p, tags)
    points = [{"kind": k, "ms": ms, "cue": None} for k, ms, _ in found]
    entries = decode_markers2(_geob(tags, "Serato Markers2").data)
    hot = _hot_cues(entries)
    for slot, ms, label in hot:
        kind = next((k for k in KINDS if label.lower().startswith(k.lower())), None)
        if kind:
            points = [x for x in points if x["kind"] != kind or abs(x["ms"] - ms) > 8 * bar_ms]
            points.append({"kind": kind, "ms": ms, "cue": slot})
    for x in points:  # an unnamed hot cue on the same bar is still the pad to press
        if x["cue"] is None:
            x["cue"] = next((s for s, ms, _ in hot if abs(ms - x["ms"]) < bar_ms), None)
    points.sort(key=lambda x: x["ms"])
    drops = 0
    for x in points:
        drops += x["kind"] == "Drop"
        x["label"] = f"Drop {drops}" if x["kind"] == "Drop" else x["kind"]
        x["color"] = KINDS[x["kind"]][1]
    return {"status": "ready", "points": points, "hot": sorted(ms for _, ms, _ in hot),
            "loops": [{"slot": k, "ms": v[0]} for k, v in sorted(existing_loops(entries).items())],
            "bar_ms": bar_ms, "duration": round(duration, 1)}


def parse_beatgrid_ok(data):
    return len(data) >= 14 and struct.unpack(">I", data[2:6])[0] >= 1


# ---------- writing ----------

def _audio_digest(p):
    """Hash of everything except the ID3 tag, to prove a tag edit left the audio alone."""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        head = f.read(12)
        if head[:3] == b"ID3":
            f.seek(0)
            hdr = f.read(10)
            f.seek(10 + ((hdr[6] << 21) | (hdr[7] << 14) | (hdr[8] << 7) | hdr[9]))
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        elif head[:4] == b"FORM":
            while True:
                chunk = f.read(8)
                if len(chunk) < 8:
                    break
                (n,) = struct.unpack(">I", chunk[4:])
                if chunk[:4].upper() == b"ID3 ":
                    f.seek(n + (n & 1), 1)
                    continue
                h.update(chunk)
                h.update(f.read(n + (n & 1)))
        else:  # mp3 with no ID3 header
            h.update(head)
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    return h.hexdigest()


def _frames(tags):
    return {k: bytes(v._writeData()) for k, v in tags.items()
            if k not in ("GEOB:Serato Markers2", "GEOB:Serato Markers_")}


def _restore_id3v1(original, edited):
    """mutagen regenerates the old 128-byte tag at the end of an MP3; keep the DJ's as it was."""
    with open(original, "rb") as f:
        f.seek(-128, 2)
        tail = f.read()
    if tail[:3] != b"TAG":
        return
    with open(edited, "r+b") as f:
        f.seek(-128, 2)
        if f.read(3) == b"TAG":
            f.seek(-128, 2)
            f.write(tail)


def _replace_tags(p, change):
    """Run change(tags) on a temp copy, check it, then swap it in. Returns nothing; raises CueError."""
    p = Path(p)
    tmp = p.with_name(f".{p.stem}.mixassist{p.suffix}")
    before = os.stat(p).st_mtime_ns
    shutil.copy2(p, tmp)
    try:
        tags = _load(tmp)
        kept = _frames(tags)
        version = tags.version[1]
        change(tags)
        tags.save(str(tmp), v2_version=version, v23_sep="/")
        _restore_id3v1(p, tmp)
        if _frames(_load(tmp)) != kept:
            raise CueError("Check failed: other tags would have changed. Nothing was written.")
        if _audio_digest(tmp) != _audio_digest(p):
            raise CueError("Check failed: the audio would have changed. Nothing was written.")
        if os.stat(p).st_mtime_ns != before:
            raise CueError("Serato changed this file just now. Nothing was written, try again.")
        os.replace(tmp, p)
    finally:
        if tmp.exists():
            tmp.unlink()


def _backup(path, tags):
    BACKUP_FILE.parent.mkdir(parents=True, exist_ok=True)
    record = {"time": int(time.time()), "path": path}
    for key, name in (("markers2", "Serato Markers2"), ("markers1", "Serato Markers_")):
        frame = _geob(tags, name)
        record[key] = base64.b64encode(frame.data).decode() if frame else None
    with open(BACKUP_FILE, "a") as f:
        f.write(json.dumps(record) + "\n")


def _set_data(tags, name, data):
    frame = _geob(tags, name)
    if frame:
        frame.data = data
    else:
        tags.add(GEOB(encoding=0, mime="application/octet-stream", filename="", desc=name, data=data))


def write_cues(path, cues, loops=()):
    """Add cues ({'slot','ms','color','label'}) and saved loops ({'slot','ms','end_ms','label'}) to
    free slots. Existing hot cues and loops stay as they are."""
    why = problem(path)
    if why:
        raise CueError(why)
    p = local_path(path)
    current = _load(p)
    if not _geob(current, "Serato Markers2"):
        raise CueError("Serato hasn't saved its data to this file yet. It does when you eject the track, so try again after that.")
    entries = decode_markers2(_geob(current, "Serato Markers2").data)
    taken, saved = existing_cues(entries), existing_loops(entries)
    if any(c["slot"] in taken for c in cues) or any(x["slot"] in saved for x in loops):
        raise CueError("A hot cue or loop slot was taken since the analysis. Run it again.")
    _backup(path, current)

    def change(tags):
        m2 = _geob(tags, "Serato Markers2")
        entries = decode_markers2(m2.data)
        at = max((i + 1 for i, (name, _) in enumerate(entries) if name in ("COLOR", "CUE")), default=0)
        new = [_cue_entry(c["slot"], c["ms"], c["color"], c["label"]) for c in sorted(cues, key=lambda c: c["slot"])]
        entries = entries[:at] + new + entries[at:]
        at = max((i + 1 for i, (name, _) in enumerate(entries) if name in ("COLOR", "CUE", "LOOP")), default=0)
        new = [_loop_entry(x["slot"], x["ms"], x["end_ms"], x["label"]) for x in sorted(loops, key=lambda x: x["slot"])]
        m2.data = encode_markers2(entries[:at] + new + entries[at:], len(m2.data))
        m1 = _geob(tags, "Serato Markers_")
        if m1:
            for c in cues:
                if c["slot"] < LEGACY_SLOTS:
                    m1.data = _legacy_set(m1.data, c["slot"], c["ms"], c["color"])
            for x in loops:
                m1.data = _legacy_set_loop(m1.data, x["slot"], x["ms"], x["end_ms"])

    _replace_tags(p, change)


def undo_last(path):
    """Put back the marker data saved before the most recent write to this track."""
    if not BACKUP_FILE.exists():
        raise CueError("Nothing to undo.")
    lines = BACKUP_FILE.read_text().splitlines()
    record = next((json.loads(x) for x in reversed(lines) if json.loads(x)["path"] == path), None)
    if not record:
        raise CueError("Nothing to undo.")

    def change(tags):
        for key, name in (("markers2", "Serato Markers2"), ("markers1", "Serato Markers_")):
            if record[key]:
                _set_data(tags, name, base64.b64decode(record[key]))

    _replace_tags(local_path(path), change)
    lines.remove(next(x for x in reversed(lines) if json.loads(x)["path"] == path))
    BACKUP_FILE.write_text("".join(x + "\n" for x in lines))


if __name__ == "__main__":  # the app runs this at low priority, so analysis can't disturb Serato
    if sys.argv[1] == "--analyze":  # proposed cues and loops, for a whole crate
        try:
            print(json.dumps(analyze(sys.argv[2])))
        except CueError as e:
            print(json.dumps({"error": str(e)}))
        raise SystemExit
    try:
        print(json.dumps(track_map(sys.argv[1])))
    except CueError as e:
        print(json.dumps({"status": "none", "message": str(e)}))
