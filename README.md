# MixAhead for Serato DJ and rekordbox

**Website: [mixahead.app](https://mixahead.app)**

A live helper that watches what you load in Serato and suggests the next track plus
step-by-step transition instructions. It runs beside Serato and reads Serato's library and history.
It never changes your library or crates. It changes your track files only when you write cue points
or loops yourself (see [Cue points](#cue-points)).

> **Beta.** Works with any controller or mixer that runs Serato DJ, because it reads Serato's files
> and never talks to the hardware. Tested so far on one setup: macOS, Serato DJ Pro / Serato DJ 4 and a
> Pioneer DDJ-1000SRT. rekordbox 6/7 works too, with fewer features: see [rekordbox](#rekordbox-beta).
> Traktor and VirtualDJ aren't supported. Please report what works and what doesn't in GitHub Issues,
> including your controller.
>
> **Back up your music before writing cues.** The app keeps its own backup of every cue and loop
> it changes and has **Undo**, but a copy of your library is the real safety net.

## Install

You need a Mac with Serato installed and [Homebrew](https://brew.sh).

The commands below go in **Terminal**: press **⌘ Space**, type **Terminal** and press Return, then paste each command and press Return.

1. In Terminal, install `uv` (runs the app and fetches its Python packages) and `ffmpeg` (needed for cue points):

   ```
   brew install uv ffmpeg
   ```

2. Get the app: on [GitHub](https://github.com/therarebluespark/mixahead) press **Code → Download ZIP** and unzip it into `~/Music/mixahead`,
   or run `git clone https://github.com/therarebluespark/mixahead.git ~/Music/mixahead`.

## Run it

1. Open Terminal and run:

   ```
   cd ~/Music/mixahead
   uv run app.py
   ```

   Plain `python3 app.py` works too, without cue points (no uv or ffmpeg needed then).

   If your music is on an external drive, add its Serato folder too:
   `uv run app.py --serato ~/Music/_Serato_ --serato /Volumes/MyDrive/_Serato_`
2. Open http://localhost:8765 in a browser. Then start Serato and load tracks as usual.
3. Press Ctrl+C in Terminal to stop it.

### From a phone or tablet

Start it with `uv run app.py --lan` and open the address Terminal prints on a device on the same Wi-Fi.
Anyone on that network can then open the page and write cues to your files, so only use `--lan`
on your own Wi-Fi, never at a venue or on public Wi-Fi.

## rekordbox (beta)

Start it with:

```
cd ~/Music/mixahead
uv run --with pyrekordbox app.py --rekordbox
```

Then open http://localhost:8765 and play as usual in rekordbox's Performance mode. The app reads
rekordbox's library, playlists (in the **from** menu) and history.

- rekordbox encrypts its library. [pyrekordbox](https://github.com/dylanljones/pyrekordbox) unlocks it.
  A rekordbox update can break that until pyrekordbox catches up.
- The app never opens rekordbox's own file. Each time it changes, the app copies it to
  `~/Library/Caches/mixassist/rekordbox` and reads the copy.
- rekordbox adds a track to its history a little after it starts playing, not when you load it.
  So the app moves on to a new track shortly after you bring it in, and its "since logged" clock
  starts then, not at the load.
- rekordbox doesn't record decks, so the newest track in its history counts as on air.
- **Cues & loops** are off: the app writes Serato's cue format, which rekordbox doesn't read.
- Mix timing and tension tips need a Serato beatgrid in the file, so they only appear for tracks
  Serato has analysed. Other tracks get generic advice.
- Tested with rekordbox 7.2 on macOS.

## Practise with an old set

```
python3 app.py --replay ~/Music/_Serato_/History/Sessions/4464.session
```

With Serato DJ 4, pass a session number instead (e.g. `--replay 152`).
Use ◀ ▶ in the header to step through the set track by track and compare the suggestions
with what you actually played.

## Compact panel

Press **Compact** at the top right for a small panel to keep over Serato. It shows the deck on air, your
next move, the top 3 suggestions and the next tension or loop tip. Tap a suggestion for its steps.
**Cues & loops** works here too: on the playing track at the top, and inside an open suggestion.
Each suggestion shows the Serato crates it's in (e.g. "in Mashup"), so you know where to turn the browse knob. Hover for the full list. Crates are read when the app starts, so restart it after reorganising them.

- In Chrome or Edge it stays on top of other windows. Keep the main tab open, because closing it closes the panel.
- In other browsers it opens as an ordinary small window.
- On a phone or tablet (started with `--lan`), add `/?compact` to the address Terminal prints.
- "Coming up" is picked from the time since the track loaded, so it's approximate. **All** lists every tip.

## Cue points

**Cues & loops** on the now-playing track and on each suggestion finds the intro, beat in, breakdowns,
drops, builds, mix out and outro. Tick the ones you want and press **Write**.
It also proposes saved loops (Intro, Breakdown, Peak, Outro), which appear on Serato's Saved Loop pads.

- Cues land on bar lines of Serato's beatgrid, in free slots only. Your own cues and loops stay as they are.
- A track on a deck isn't written until you eject or replace it, and the app has to stay running until then.
- Serato shows the new cues the next time the track loads.
- **Undo** puts the old cue and loop data back. Backups: `~/Music/mixassist-backups/cues.jsonl`.
- MP3 and AIFF only so far. Spotify tracks have no file to store cues in. Tracks need a Serato beatgrid.
- Detection works from bass and level per bar, so it's best on house and techno. Check the cues on
  other styles: a track with no breakdown gets only Intro, Mix Out, Outro or Lift.

### A whole crate

**Cues & loops for a whole crate** (left column) analyses every track in a crate, one at a time at low priority.
Pick cues and loops, cues only or loops only, check the list, untick any track, then **Write**.
**Undo all** puts every written track back.

- Skipped, with the reason shown: WAV, FLAC, Spotify, tracks stored only in OneDrive (so a crate never
  downloads all at once) and tracks with no Serato beatgrid in the file yet.
- Tracks on a deck aren't written. Eject them and use their own **Cues & loops**.
- Every changed file gets uploaded by OneDrive again, which adds up for a big crate of AIFFs.
- The crate result is kept only while the app runs.

## Mix timing and tension

While a track is playing, the app reads the sections of that track and of the suggestions, in the
background at low priority. It uses your hot cues when they're named Intro, Drop, Mix Out and so on,
and its own analysis otherwise. Nothing is written to your files.

- Each suggestion shows its intro length and a strip of its sections. Open it for **Where**: when to
  start it, which hot cue to start from, and where the bass swap lands.
- **Tension** gives places to raise (↑) or lower (↓) the energy and how, by track time. Build shows
  only raises, Cool down only lowers, Maintain both.
- **Loops** lists where a loop helps in the playing track, how long, and how to set it. A suggestion
  adds a loop when one track is too short for the blend. The app can't hear vocals, so if a loop
  repeats a vocal awkwardly, move it or shorten it.
- The list order doesn't use this, so it won't reshuffle while you mix.
- Tracks stored only in OneDrive get generic advice until they're downloaded, because reading one
  would download the whole file. Spotify tracks get generic advice too.
- Results are kept in `~/Library/Caches/mixassist/maps.json`.

## How it works

| What | Where it comes from |
|---|---|
| Which tracks are on the decks | Serato DJ 4: `~/Library/Application Support/Serato/Library/master.sqlite` (read-only), updated every time you load a track. Older Serato: the history files in `_Serato_/History/Sessions` |
| BPM, key, genre | The same `master.sqlite` (Serato 4), plus `_Serato_/database V2` and every past history session |
| Which deck is on air | Guess: with two tracks loaded, the one loaded earlier is playing and the newer one is being cued. **Tap a deck card to correct it.** |
| Next-track score | Camelot key match 35%, tempo distance 30%, genre family 20%, energy direction 15% |
| Transition recipe | Rules: long blend + bass swap for house/techno, echo-out for big tempo or genre jumps, short filter mix for key clashes |

The **Cool down / Maintain / Build** switch steers suggestions slower, equal or faster in tempo.
**from** limits suggestions to one crate, or to the crates the playing track is in ("same crate as playing").

## Known limits (next steps)

- **Playhead position isn't known.** Serato's history records when a track was *loaded*, not where
  the playhead is, so "since load" and "left (est.)" are approximate. Next step: read the
  controller's MIDI (on macOS several apps can listen to the same controller) to pick up
  play/pause, channel faders and crossfader. That fixes the on-air guess and timing.
- Tracks Serato hasn't analysed (no BPM) are never suggested. Analyse your whole library in Serato
  first (drag the folders onto *Analyze Files*).

## License

MIT, see [LICENSE](LICENSE). Not affiliated with Serato or Pioneer DJ.
