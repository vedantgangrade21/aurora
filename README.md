# Aurora

An ambient album display for whatever your PC is playing. The cover art sits
in the middle of the screen, the background is built from the colours of that
cover, and the whole thing moves with the actual audio coming out of your
speakers. Lyrics scroll underneath, in time with the song.

No account, no API key and no sign-in. Aurora reads what's playing straight
from Windows, so it works with the Spotify app, YouTube or SoundCloud in a
browser, Apple Music, VLC, foobar2000 and most other players.

![Aurora, centred layout](docs/screenshots/aurora-centred.png)

**Windows 10/11 only.** Needs Python 3.12.

## Screenshots

| Split layout | Album art only |
| --- | --- |
| ![Split layout, cover left and lyrics right](docs/screenshots/aurora-split.png) | ![Album art only mode](docs/screenshots/aurora-art-only.png) |

![Settings panel](docs/screenshots/aurora-settings.png)

*The cover, track and lyrics in these shots are made up for the demo.*

## Install

1. **Download** the latest `Aurora-vX.zip` from the
   [Releases page](https://github.com/vedantgangrade21/aurora/releases/latest)
   and extract it somewhere permanent (e.g. `Documents\Aurora`). Or:

   ```
   git clone https://github.com/vedantgangrade21/aurora.git
   ```

2. **Install Python 3.12** if you don't have it:

   ```
   winget install Python.Python.3.12
   ```

   3.12 specifically - `PyAudioWPatch`, which captures the audio, has no
   wheels for newer versions yet.

3. **Run `Setup.bat`.** It builds a private environment in `.venv`, installs
   the dependencies, and offers to put a shortcut on your Desktop.

4. **Run `Aurora.bat`** (or the shortcut). `Aurora-debug.bat` does the same but
   keeps a console open so you can see errors.

That's it. Play something and it shows up.

## Where the music comes from

Two things, both local:

- **What's playing** - the title, artist, album, cover art and position - comes
  from Windows' media sessions. That is the same record the volume flyout and
  the lock screen show, and any player that shows up there works with Aurora.
  If several apps are playing, Aurora follows the one Windows considers
  current; **Settings -> Now playing -> Follow** pins one app instead.
- **The visuals** come from the sound itself. Aurora taps your default output
  device, so the background reacts to anything you can hear - even a game or a
  video call with no "now playing" info at all.

Most players only tell Windows the main artist, so Aurora looks the song up
on YouTube Music and shows every artist credited on it - featured artists
included, even when the title does not mention them. The full line appears a
moment after the song starts. Only listings that credit the artist your player
reported, by that exact name, count, so a tribute act such as "QUEENWAYS" is
never added to a Queen song.

Nothing leaves your machine except these lookups: the title, artist, album and
length go to YouTube Music for the credits, and to LRCLIB (then YouTube Music
and NetEase, if LRCLIB has no synced version) for the lyrics.

## Browsing the lyrics

Scroll the lyric ticker with the mouse wheel, or drag it, to read ahead or back
through the song. Every line comes out of the blur while you browse, and the
line being sung stays highlighted. Leave it alone for three seconds and it
glides back to wherever the song has got to.

## Keyboard

| Key | Does |
| --- | --- |
| `Space` | Play or pause |
| `←` `→` | Seek 5 seconds |
| `⇧` + `←` `→` | Previous or next track |
| `↑` `↓` | Volume |
| `F` | Fullscreen |
| `L` | Switch between centred and split layout |
| `K` | Show or hide the lyric ticker |
| `S` | Settings |
| `[` `]` | Nudge lyric timing by 100 ms |
| `?` | Shortcut list |
| `Esc` | Hide to the tray |

The window chrome fades out after a few seconds of no mouse movement, and comes
back the moment you move it.

## Controlling playback

Play/pause, previous, next, a draggable playhead and a volume slider sit under
the track title. They drive the playing app through Windows, the same way your
keyboard's media keys do.

- **Each player decides what it allows.** Buttons a player does not accept are
  dimmed - a video site may not allow skipping, and a live stream has no
  timeline, so the progress bar hides.
- **Volume is the app's own level** in the Windows volume mixer, so other
  sounds are left alone. If Aurora cannot match the player to its audio (some
  Microsoft Store apps), the slider controls the system volume instead.
  Settings -> Now playing shows which.

## Settings

Reachable with `S`, or from the tray icon.

- **Layout** - cover centred with lyrics below, or cover left and lyrics right.
- **Reactivity** - how strongly the visuals respond to the music, from 30% up
  to 300%. Past about 180% every beat also throws a second, trailing ring.
- **Colours** - *Album cover* takes the accent from each track's artwork and
  tints everything with it: the background, the glow, the panels, the progress
  bar and the secondary text. *Custom* holds one colour instead - pick a swatch
  or any colour from the picker - and switching between the two fades across.
  The cover accent is the colour that most fills the artwork, sampled from its
  own pixels; covers with no real colour resolve to white or black.
- **Film grain** - the subtle texture over everything.
- **Show on screen** - independently hide the window bar (the logo top-left and
  the buttons top-right), the title and artist, the progress bar, the playback
  controls, and the lyric ticker. **Album art only** switches all five off at
  once; **Show everything** brings them back. With nothing but the cover left,
  it sits dead centre in the window. With the window bar hidden, `S` still
  opens settings, `Esc` still hides Aurora, and the tray icon always works.
- **Lyrics** - shift the timing if lyrics run early or late, or re-fetch them
  for the current track.
- **Always on top / Open fullscreen** - window behaviour.
- **Now playing** - which app Aurora is showing, which audio device it is
  listening to, what the volume slider controls, and the **Follow** choice.

## How it works

| Piece | What it does |
| --- | --- |
| `aurora/media.py` | Reads the current Windows media session (title, artist, cover, timeline) and sends it transport commands |
| `aurora/credits.py` | Looks up the song's full artist credits on YouTube Music |
| `aurora/volume.py` | Finds the playing app in the Windows volume mixer and sets its level |
| `aurora/audio.py` | WASAPI loopback capture of your default output, FFT into five bands plus a 64-bin spectrum, with beat detection |
| `aurora/lyrics.py` | Finds synced lyrics (LRCLIB, then YouTube Music, then NetEase), cached to disk |
| `aurora/server.py` | Serves the UI over local HTTP; audio frames go out as binary over a WebSocket at 60 fps, everything else as JSON |
| `aurora/icon.py` | Draws the app mark and writes the .ico / .png |
| `aurora/singleton.py` | Brings the running copy forward instead of starting a second |
| `aurora/app.py` | Ties it together and owns the windows |
| `web/js/palette.js` | Pulls the accent palette out of the cover art |
| `web/js/visualizer.js` | Draws the reactive background |
| `web/js/lyrics.js` | The ticker |

Cover art is cached and re-served from Aurora's own local origin. That is
deliberate: it keeps the canvas untainted so the palette extractor can read the
cover's pixels.

## The app icon, and starting with Windows

The Aurora mark is drawn in code (`aurora/icon.py`) and written out to
`assets/aurora.ico` and `assets/aurora.png` on first run, so nothing binary
lives in the source tree. To redraw it after changing the colours:

```
.venv\Scripts\python.exe -m aurora.icon
```

`Aurora.bat` shows a console icon in Explorer, because it is a batch file. For a
real icon, make a shortcut:

```
powershell -ExecutionPolicy Bypass -File Create-Shortcut.ps1
```

That puts an Aurora shortcut on your Desktop pointing straight at `pythonw.exe`,
so there is no console window at all. Add `-Startup` to put it in the startup
folder instead, where it launches quietly into the tray.

## When something is off

**"Nothing playing" while music plays.** The player has to publish its media
info to Windows. Check that it shows up in the volume flyout's media controls
(or the lock screen). Most players do; a few need a setting turned on, and
some browsers only publish for sites that support it. If the wrong app is
shown, pin the right one under Settings -> Now playing -> Follow.

**Blurry or missing cover art.** Aurora uses the artwork the player hands to
Windows. Some players hand over a small thumbnail, and some none at all.

**Too many (or too few) beat rings.** Beat detection lives at the top of
`aurora/audio.py`. `BEAT_COOLDOWN` is the blunt one - it caps how often a ring
can fire, currently 0.40s for roughly 2.5 per second. `BEAT_SENSITIVITY` is how
far above the running bass average a hit has to sit to count, and
`BEAT_FLOOR` is the minimum bass energy. Raise any of them for fewer rings.

**The background does not move.** Aurora captures the *default* playback
device. If you changed outputs after starting it, restart Aurora. Settings ->
Now playing shows which device it grabbed, or the error if it could not.

**No lyrics.** Aurora tries three free sources in turn - LRCLIB, YouTube
Music, then NetEase Cloud Music - and uses the first with a synced version.
Settings -> Lyrics says which one the current track came from. Coverage is
still not universal, especially for very new or very obscure tracks, and for
videos whose titles are not just the song name. A miss is retried after a few
days, or straight away with "Re-fetch lyrics for this track" in Settings. Some
networks block NetEase; Aurora notices and skips it for a while rather than
waiting on it every song.

**Lyrics drift.** Use `[` and `]`, or the offset buttons in Settings.

**Nothing on screen.** The window may be hidden. Click the tray icon, or run
`Aurora-debug.bat` to see what it is complaining about. If Aurora refuses to
start after a crash and claims another copy is running when there is not one,
delete `%APPDATA%\Aurora\aurora.pid` and try again.

## License

Aurora is free software, released under the
[GNU General Public License v3.0](LICENSE). You can use, study, share and
modify it; if you distribute a modified version, it must stay under the GPL
with its source available.
