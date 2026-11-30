"""Next-track scoring and transition recipes.

Everything here is rule-based: Camelot key relations, tempo distance, genre family and
the energy direction the DJ picked. Phrase timing assumes 4/4 and 8-bar phrases.
"""
import math
import re
from pathlib import PurePath

# ---------- keys ----------

_NOTES = {"C": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3, "E": 4, "F": 5, "F#": 6,
          "GB": 6, "G": 7, "G#": 8, "AB": 8, "A": 9, "A#": 10, "BB": 10, "B": 11}
# Camelot number for each pitch class: major (B) and minor (A)
_MAJOR = {0: 8, 7: 9, 2: 10, 9: 11, 4: 12, 11: 1, 6: 2, 1: 3, 8: 4, 3: 5, 10: 6, 5: 7}
_MINOR = {9: 8, 4: 9, 11: 10, 6: 11, 1: 12, 8: 1, 3: 2, 10: 3, 5: 4, 0: 5, 7: 6, 2: 7}


def camelot(key):
    """Normalise 'Amin', 'Am', 'Bbmin', 'Gmaj', 'A', '8A', '1m' (Open Key) to (number, 'A'|'B')."""
    if not key:
        return None
    k = key.strip().upper().replace("♯", "#").replace("♭", "B")
    m = re.fullmatch(r"(\d{1,2})([AB])", k)
    if m:
        return int(m.group(1)), m.group(2)
    m = re.fullmatch(r"(\d{1,2})([MD])", k)  # Open Key: 1d = 8B, 1m = 8A
    if m:
        n = (int(m.group(1)) + 6) % 12 + 1
        return n, "A" if m.group(2) == "M" else "B"
    m = re.fullmatch(r"([A-G][#B]?)\s*(MIN|MINOR|M|MAJ|MAJOR)?", k)
    if not m:
        return None
    pc = _NOTES.get(m.group(1))
    if pc is None:
        return None
    minor = m.group(2) in ("MIN", "MINOR", "M")
    return (_MINOR[pc], "A") if minor else (_MAJOR[pc], "B")


def camelot_str(key):
    c = camelot(key)
    return f"{c[0]}{c[1]}" if c else "?"


def key_relation(a, b):
    """Return (score 0..1, label) for mixing from key a into key b."""
    ca, cb = camelot(a), camelot(b)
    if not ca or not cb:
        return 0.5, "key unknown"
    na, la = ca
    nb, lb = cb
    step = (nb - na) % 12
    if ca == cb:
        return 1.0, "same key"
    if la == lb and step in (1, 11):
        return 0.9, "adjacent key (+1)" if step == 1 else "adjacent key (-1)"
    if na == nb:
        return 0.85, "relative major/minor"
    if la == lb and step == 2:
        return 0.7, "energy boost (+2)"
    if la == lb and step == 7:
        return 0.65, "semitone up — energy lift"
    if la != lb and step in (1, 11):
        return 0.6, "diagonal mix"
    return 0.1, "key clash"


# ---------- tempo ----------

def tempo_relation(a, b):
    """Return (score, pct change, note). Considers half/double time."""
    if not a or not b:
        return 0.5, 0.0, "BPM unknown"
    best = min((b, b * 2, b / 2), key=lambda x: abs(x - a))
    pct = (best - a) / a * 100
    note = "" if best == b else (" (double-time)" if best > b else " (half-time)")
    d = abs(pct)
    if d <= 2:
        score = 1.0
    elif d <= 4:
        score = 0.85
    elif d <= 6:
        score = 0.6
    elif d <= 10:
        score = 0.3
    else:
        score = 0.05
    return score, pct, note.strip()


# ---------- genre ----------

_FAMILIES = {
    "house": ["house", "tech", "techno", "deep", "afro", "dance", "edm", "electro", "disco", "garage", "melodic", "progressive"],
    "trance": ["trance", "psy"],
    "hiphop": ["hip", "rap", "gangsta", "r&b", "rnb", "trap", "urban"],
    "reggae": ["reggae", "dancehall", "dub", "ska"],
    "soul": ["soul", "funk", "motown", "jazz"],
    "chill": ["chill", "lounge", "downtempo", "ambient"],
    "pop": ["pop", "rock", "indie", "alternative"],
}


def family(track):
    text = " ".join([track.get("genre") or "", track.get("path") or ""]).lower()
    for fam, words in _FAMILIES.items():
        if any(w in text for w in words):
            return fam
    return "other"


# ---------- phrasing ----------

def bars_to_seconds(bars, bpm):
    return bars * 4 * 60 / bpm if bpm else 0


# ---------- suggestions ----------

def ident(t):
    """(title, artist), lowercased: the same song stored in two files has the same ident."""
    return (t.get("title") or "").lower(), (t.get("artist") or "").lower()


def suggest(current, library, played_paths, direction="maintain", limit=8, same_family_only=False, maps=None,
            played_idents=()):
    """Best next tracks. maps holds track_map results by path; tracks without one get generic advice.
    played_idents skips other files of songs already played (see ident)."""
    maps = maps or {}
    cur_map = maps.get(current.get("path"))
    cur_bpm = current.get("bpm") or 0
    cur_fam = family(current)
    cur_path = norm_path(current.get("path"))
    skip = set(played_idents) | {ident(current)}
    out = []
    for t in library:
        if "_norm" not in t:  # per-track values cached on first use; the library has ~30k tracks
            t["_norm"], t["_family"], t["_song"] = norm_path(t.get("path")), family(t), is_song(t)
        if t["_norm"] in played_paths or t["_norm"] == cur_path:
            continue
        if ident(t) in skip:
            continue  # the playing song, or one already played, stored in another file
        if not t.get("bpm") or not t["_song"]:
            continue
        fam = t["_family"]
        if same_family_only and fam != cur_fam:
            continue
        ks, klabel = key_relation(current.get("key"), t.get("key"))
        ts, pct, tnote = tempo_relation(cur_bpm, t["bpm"])
        fs = 1.0 if fam == cur_fam else 0.4
        # energy direction: nudge tempo the way the DJ wants the floor to go
        if direction == "build":
            es = 1.0 if 0.5 <= pct <= 6 else (0.6 if abs(pct) < 0.5 else 0.3)
        elif direction == "cool":
            es = 1.0 if -6 <= pct <= -0.5 else (0.6 if abs(pct) < 0.5 else 0.3)
        else:
            es = 1.0 if abs(pct) <= 3 else 0.5
        score = 0.35 * ks + 0.3 * ts + 0.2 * fs + 0.15 * es
        out.append((round(score * 100), abs(pct), t, ks, klabel, pct, tnote))
    out.sort(key=lambda s: (-s[0], s[1]))
    seen, unique = set(), []
    for score, _, t, ks, klabel, pct, tnote in out:  # same song stored in two folders shows once
        if ident(t) in seen:
            continue
        seen.add(ident(t))
        how = recipe(current, t, ks, pct, placed=bool(_ready(cur_map)))
        next_map = maps.get(t["path"])
        how["timed"] = mix_timing(cur_map, next_map, how["style"], direction)
        how["tension"] = handover_tips(cur_map, next_map, direction, pct)
        how["loops"] = mix_loops(cur_map, next_map, how["style"])
        unique.append({
            "track": public(t),
            "score": score,
            "key_label": klabel,
            "tempo_pct": round(pct, 1),
            "tempo_note": tnote,
            "recipe": how,
            "map": next_map,
            "fit": mix_fit(next_map),
        })
        if len(unique) == limit:
            break
    return unique


def recipe(cur, nxt, key_score, pct, placed=False):
    """Step-by-step transition advice for any Serato controller. placed: mix_timing says where, so don't guess."""
    bpm = cur.get("bpm") or nxt.get("bpm") or 120
    fam_a, fam_b = family(cur), family(nxt)
    clash = key_score < 0.5
    big_jump = abs(pct) > 6
    s16 = round(bars_to_seconds(16, bpm))
    s32 = round(bars_to_seconds(32, bpm))
    steps = []
    if big_jump or (fam_a != fam_b and not {fam_a, fam_b} <= {"house", "trance"}):
        style = "Echo-out cut"
        steps = [
            "Cue the next track on its first downbeat or a strong vocal hook (hot cue 1).",
            f"Near the end of a phrase in the playing track, turn on an Echo at 1/2 beat on the outgoing channel (Serato's FX or your mixer's beat FX).",
            "On the last beat of the phrase, slam the outgoing channel fader down and drop the new track on the 1.",
            "Turn the Echo off after 2 bars, so it trails out instead of cutting.",
        ]
        if big_jump:
            steps.insert(0, f"Tempo jump of {pct:+.1f}% — don't beatmatch. Let the echo cover the change.")
    elif fam_a in ("house", "trance") and not clash:
        style = f"Long blend (32 bars ≈ {s32}s)"
        steps = [
            "Sync or beatmatch, then start the next track at the point above." if placed else
            "Sync or beatmatch, then start the next track on its intro at the start of the outgoing track's outro phrase.",
            "Bring the channel fader up with LOW EQ fully cut on the incoming track.",
            "Swap the bass at the point above: low EQ in on the new track, out on the old." if placed else
            f"After 16 bars (≈{s16}s) swap the bass: low EQ in on the new track, out on the old, on a phrase boundary.",
            "Over the next 16 bars, ease the outgoing track out with the filter knob (high-pass), then the fader.",
        ]
    elif clash:
        style = "Key-safe filter mix"
        steps = [
            "Keys clash — keep the overlap short (8 bars max) and avoid overlapping melodies or vocals.",
            "Mix the new track in from a drums-only intro or loop a percussive 4-bar section (Auto Loop 4).",
            "High-pass the outgoing track with the filter knob while bringing the new one in.",
            "Option: Pitch 'n Time key shift on the incoming deck to a compatible key if the vocals sound off.",
        ]
    else:
        style = f"Short blend (16 bars ≈ {s16}s)"
        steps = [
            "Beatmatch and start the new track at the point above." if placed else
            "Beatmatch and start the new track 16 bars before the outgoing vocal or hook ends.",
            "Bass swap at the point above (low EQ in on new, out on old)." if placed else
            "Bass swap on the next phrase boundary (low EQ in on new, out on old).",
            "Fade out the old track over 8 bars, optionally with REVERB on the tail.",
        ]
    if fam_b == "hiphop" or fam_a == "hiphop":
        steps.append("Hip-hop tip: a quick cut on the 1 or a spinback/backspin into the new track also works well.")
    return {"style": style, "steps": steps}


# ---------- plans from cue points ----------
# Times are positions in the track, as Serato shows them. Bars are counted on the track's own grid,
# and the incoming track is pitched to the playing one, so a bar on either side lasts the same.

OVERLAP = {"Long": 32, "Short": 16, "Key-safe": 8}  # bars, by recipe style; the echo-out cut has none


def clock(ms):
    ms = int(ms)
    return f"{ms // 60000}:{ms // 1000 % 60:02d}"


def _spot(p):
    pad = f", hot cue {p['cue'] + 1}" if p.get("cue") is not None else ""
    return f"{p['label']} ({clock(p['ms'])}{pad})"


def _ready(m):
    return m if m and m.get("status") == "ready" and m.get("points") else None


def _kind(m, *kinds):
    return [p for p in m["points"] if p["kind"] in kinds] if m else []


def _intro_bars(m):
    """Bars before the kick or bass arrives. 0 when the track starts with them."""
    beat = _kind(m, "Beat In")
    return round((beat[0]["ms"] - m["points"][0]["ms"]) / m["bar_ms"]) if beat else 0


def _overlap(style):
    return next((bars for name, bars in OVERLAP.items() if style.startswith(name)), 0)


def _lead(nm, overlap):
    """Bars the two tracks run together: the new track's intro if it suits, else the recipe's length."""
    intro = _intro_bars(nm) if nm else 0
    return intro if 8 <= intro <= 2 * overlap and overlap > 8 else overlap  # key clashes stay short


def mix_fit(m):
    """How this track's opening suits a blend, for its row in the list."""
    if m and m.get("status") == "cloud":
        return {"label": "in OneDrive only", "level": "muted"}
    m = _ready(m)
    if not m:
        return None
    bars = _intro_bars(m)
    if not bars:
        return {"label": "beat from bar 1", "level": "okc"}
    return {"label": f"{bars}-bar intro", "level": "good" if bars >= 16 else "okc"}


def mix_timing(cur_map, next_map, style, direction="maintain"):
    """Steps saying where in both tracks this transition happens."""
    cm, nm = _ready(cur_map), _ready(next_map)
    if not cm and not nm:
        return []
    entry = nm["points"][0] if nm else None
    drops = _kind(nm, "Drop", "Lift")
    tail = (_kind(cm, "Outro") or [None])[-1]
    overlap = _overlap(style)

    if not overlap:
        steps = []
        out = tail or (_kind(cm, "Mix Out") or [None])[-1]
        if out:
            steps.append(f"Cut out at {_spot(out)}.")
        if nm:
            land = drops[0] if direction == "build" and drops else entry
            steps.append(f"Land the new track on {_spot(land)}.")
        return steps

    if not cm:
        bars = _intro_bars(nm)
        intro = f" It has {bars} bars before the beat." if bars else " The beat starts straight away."
        return [f"Cue it on {_spot(entry)}.{intro}"]

    bar = cm["bar_ms"]
    end = tail["ms"] if tail else cm["duration"] * 1000
    end_name = _spot(tail) if tail else "the end of the track"
    intro = _intro_bars(nm) if nm else 0
    lead = _lead(nm, overlap)
    start = max(end - lead * bar, 0)
    near = next((p for p in _kind(cm, "Mix Out") if abs(p["ms"] - start) < 2 * bar), None)
    where = f"at your {_spot(near)}" if near else f"when this track reaches {clock(start)}"
    steps = [f"Start the new track{' from ' + _spot(entry) if nm else ''} {where}."]
    if lead == intro:
        steps.append(f"Its {_spot(_kind(nm, 'Beat In')[0])} then lands on your {end_name}. Swap the bass there.")
    else:
        steps.append(f"Have the bass swapped by {end_name}.")
    late = [p for p in _kind(cm, "Drop") if p["ms"] > start]
    if late:
        steps.append(f"Your {_spot(late[-1])} comes after that, so keep the new track low until it has played.")
    if nm and drops and (drops[0]["ms"] - entry["ms"]) / nm["bar_ms"] < lead:
        steps.append(f"Its {_spot(drops[0])} arrives during the blend, so finish the swap before it.")
    return steps


def tension_tips(m, direction="maintain", limit=6):
    """Where this track gives you a chance to raise or lower the tension, and how."""
    m = _ready(m)
    if not m:
        return []
    bar, tips = m["bar_ms"], []

    def add(way, ms, what, how):
        if direction == "maintain" or way == {"build": "raise", "cool": "lower"}[direction]:
            tips.append({"way": way, "ms": ms, "at": clock(ms), "what": what, "how": how})

    for p in m["points"]:
        ms, spot = p["ms"], _spot(p)
        if p["kind"] == "Drop":
            add("raise", max(ms - 8 * bar, 0), f"8 bars before {spot}",
                "Sweep the filter towards high-pass, then pull LOW EQ out for the last 2 bars. "
                "Put both back exactly on the drop.")
            add("lower", ms, f"From {spot}",
                "Hold LOW EQ down and bring it back over 4 bars, so the drop rolls in instead of hitting.")
        elif p["kind"] == "Build":
            add("raise", ms, f"At {spot}", "Loop 1 bar and halve it each bar (1, 1/2, 1/4). Release on the drop.")
        elif p["kind"] == "Breakdown":
            add("raise", ms, f"At {spot}", "Add Echo or Reverb and ride it up slowly. Leave the space: don't fill it.")
            add("lower", ms, f"At {spot}", "Loop 4 or 8 bars to hold the calm, or start your next track here "
                                           "and skip the drop.")
        elif p["kind"] == "Lift":
            add("raise", ms, f"At {spot}", "Turn HI EQ up a touch just before it, so the lift feels bigger.")
        elif p["kind"] == "Mix Out":
            add("lower", ms, f"From {spot}", "Ease the filter towards low-pass over 16 bars to take the edge off.")
        elif p["kind"] == "Outro":
            add("raise", max(ms - 8 * bar, 0), f"8 bars before {spot}",
                "Bring the next track's hats in with LOW EQ cut, so energy doesn't dip as this one thins out.")
            add("lower", ms, f"At {spot}", "Let it thin out with no FX, then Echo out the last phrase.")
    tips.sort(key=lambda t: t["ms"])
    return tips[:limit]


def loop_tips(m, direction="maintain", limit=5):
    """Where a loop helps in this track, and how to set it. Positions are bar lines of Serato's grid."""
    m = _ready(m)
    if not m:
        return []
    bar, points, tips = m["bar_ms"], m["points"], []

    def add(way, ms, size, what, how):
        saved = next((x for x in m.get("loops", []) if abs(x["ms"] - ms) < bar), None)
        if saved:
            how = f"Saved loop {saved['slot'] + 1} is here: press its pad on the way in. {how.split('. ', 1)[-1]}"
        if way == "hold" or direction == "maintain" or way == {"build": "raise", "cool": "lower"}[direction]:
            tips.append({"way": way, "ms": ms, "at": clock(ms), "size": size, "what": what, "how": how})

    for i, p in enumerate(points):
        ms, spot = p["ms"], _spot(p)
        room = (points[i + 1]["ms"] - ms) / bar if i + 1 < len(points) else 99
        if p["kind"] == "Drop":
            add("raise", max(ms - 2 * bar, 0), "1 bar, shrinking", f"Roll into {spot}",
                "In Roll pad mode, hold 1 bar, then 1/2, then 1/4. Let go on the drop: the track kept "
                "running underneath, so it lands on time.")
            if room >= 12:
                add("raise", ms + 8 * bar, "4 bars", f"Stretch the peak after {spot}",
                    f"LOOP IN on the 1, LOOP OUT 4 bars later. Exit on the 1 when you've had enough.")
        elif p["kind"] == "Breakdown":
            size = 8 if room >= 8 else 4
            add("lower", ms, f"{size} bars", f"Hold {spot}",
                f"LOOP IN on the 1, LOOP OUT {size} bars later. Keeps the floor calm for as long as you need.")
        elif p["kind"] == "Outro":
            add("hold", ms, "4 bars", f"Buy time at {spot}",
                "LOOP IN on the 1, LOOP OUT 4 bars later. It holds the beat while you finish the blend, "
                "and you can fade out inside the loop.")
    tips.sort(key=lambda t: t["ms"])
    return tips[:limit]


def mix_loops(cur_map, next_map, style):
    """Loops this transition needs, because one of the tracks is too short for it."""
    cm, nm = _ready(cur_map), _ready(next_map)
    overlap, tips = _overlap(style), []
    if not overlap:
        out = (_kind(cm, "Outro") or _kind(cm, "Mix Out") or [None])[-1]
        if out:
            tips.append(f"Going into {_spot(out)}, hold a Roll pad at 1 bar, then 1/2, with Echo on. Cut as you let go.")
        return tips
    if nm and overlap == 8:
        spot = (_kind(nm, "Beat In") or nm["points"])[0]
        tips.append(f"Loop 4 bars of the new track at {_spot(spot)} and stay there until the old track is out.")
    elif nm and len(nm["points"]) > 1:
        lead, entry, after = _lead(nm, overlap), nm["points"][0], nm["points"][1]
        room = round((after["ms"] - entry["ms"]) / nm["bar_ms"])
        if 4 <= room < lead:
            extra = math.ceil((lead - room) / 4)
            tips.append(f"Only {room} bars before its {_spot(after)}. Loop its first 4 bars and let them "
                        f"repeat {extra} extra time{'s' if extra > 1 else ''} to fill the {lead}-bar blend.")
    if cm:
        end, bar = cm["duration"] * 1000, cm["bar_ms"]
        tail = (_kind(cm, "Outro") or [None])[-1]
        if not tail:
            first = cm["points"][0]["ms"]
            at = first + (end - 8 * bar - first) // bar * bar  # a bar line about 8 bars from the end
            tips.append(f"This track has no outro. Loop 4 bars at {clock(at)} so it doesn't run out mid-blend.")
        elif (end - tail["ms"]) / bar < 8:
            tips.append(f"Under 8 bars remain after your {_spot(tail)}. Loop 4 bars there so it doesn't run out mid-blend.")
    return tips


def handover_tips(cur_map, next_map, direction, pct):
    """How this transition moves the tension, and the next place the new track can peak."""
    cm, nm = _ready(cur_map), _ready(next_map)
    tips = []
    if direction == "build":
        tail = (_kind(cm, "Outro") or [None])[-1]
        where = f"until your {_spot(tail)}" if tail else "until the phrase ends"
        tips.append({"way": "raise", "how": f"Hold the new track's bass back {where}, then bring it in fully on the 1."})
        if pct >= 0.5:
            tips.append({"way": "raise", "how": f"It's {pct:.1f}% faster. Ease the tempo up across the blend, not all at once."})
    elif direction == "cool":
        calm = (_kind(cm, "Breakdown") or [None])[-1]
        if calm:
            tips.append({"way": "lower", "how": f"To ease off sooner, bring it in during your {_spot(calm)}, so the floor never gets that drop."})
        else:
            tips.append({"way": "lower", "how": "Take this track's bass out before the new bass comes in, leaving a few bars with none."})
        if pct <= -0.5:
            tips.append({"way": "lower", "how": f"It's {-pct:.1f}% slower. Ease the tempo down across the blend, not all at once."})
    else:
        tips.append({"way": "hold", "how": "Swap the bass in a single bar and match gain first, so the level doesn't jump."})
    peak = _kind(nm, "Drop", "Lift")
    if peak and direction == "cool":
        tips.append({"way": "lower", "how": f"Its first peak is {_spot(peak[0])}. Keep LOW EQ down there to stay calm."})
    elif peak:
        tips.append({"way": "raise", "how": f"Its first peak is {_spot(peak[0])}. Save your big effect for that."})
    return tips


# ---------- helpers ----------

_NOT_SONG = re.compile(r"sample|scratch|\bfx\b|sfx|movie clip|public talk|\bclip\b|drum ?loop", re.I)


def is_song(t):
    """Skip one-shots, samples, clips and spoken word — things you'd never mix into."""
    if 0 < (t.get("seconds") or 0) < 90:
        return False
    return not _NOT_SONG.search(f"{t.get('title', '')} {t.get('path', '')}")


def norm_path(p):
    if not p:
        return ""
    parts = PurePath(p.replace("\\", "/")).parts
    return "/".join(parts[-2:]).lower()


def public(t):
    return {k: t.get(k) for k in ("title", "artist", "bpm", "key", "genre", "path", "seconds", "crates")} | {
        "camelot": camelot_str(t.get("key")), "family": family(t)}
