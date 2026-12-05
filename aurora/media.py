"""What's playing, read from Windows' own media sessions.

Windows keeps a "now playing" record for every app that plays media through
the system transport controls: the Spotify app, browser tabs, Apple Music,
VLC, foobar2000 and most others. It is the same information the volume flyout
and the lock screen show. Reading it needs no account, no API key and no
network, and the same session object accepts play/pause/skip/seek commands.

All WinRT work happens on one background thread with its own asyncio loop.
"""
import asyncio
import datetime
import hashlib
import re
import threading
import time

from winrt.windows.media.control import \
    GlobalSystemMediaTransportControlsSessionManager as SessionManager
from winrt.windows.storage.streams import Buffer, InputStreamOptions

from . import artcache

POLL_S = 0.5
PLAYING = 4

# AppUserModelIDs that do not say which program they belong to.
FRIENDLY = {"308046b0af4a39cb": "Firefox", "msedge": "Edge", "chrome": "Chrome"}
EXE = {"308046b0af4a39cb": "firefox.exe", "msedge": "msedge.exe", "chrome": "chrome.exe"}


# ---- artist credits --------------------------------------------------------

# "Song (feat. A & B)", "Song [with A, B and C]", "Song - feat. A"
_FEAT = re.compile(r"[(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^)\]]+)[)\]]"
                   r"|\s-\s(?:feat\.?|ft\.?|featuring)\s+(.+)$", re.I)
_SPLIT = re.compile(r"\s*(?:,|&|(?<=\s)(?:and|x)(?=\s))\s*", re.I)
# A listed name is only taken out of the title when it is a whole entry
# between separators, never part of a longer name.
_ALONE_L = r"(?:^|(?<=[,&])|(?<=\sand\s)|(?<=\sx\s))\s*"
_ALONE_R = r"\s*(?=$|[,&]|\s(?:and|x)\s)"


def credit_artists(artist: str, title: str) -> str:
    """Every credited artist: the ones Windows reports, plus anyone credited
    only in the title, in order and without repeats."""
    names = [n.strip() for n in (artist or "").split(", ") if n.strip()]
    extra = []
    for m in _FEAT.finditer(title or ""):
        text = (m.group(1) or m.group(2) or "").strip()
        # Take out names already listed first, so one containing a separator
        # ("Tyler, The Creator") is not split into fake artists.
        for known in sorted(names + [artist or ""], key=len, reverse=True):
            if known:
                text = re.sub(_ALONE_L + re.escape(known) + _ALONE_R, ",", text, flags=re.I)
        extra += _SPLIT.split(text)
    out, seen = [], set()
    for name in names + extra:
        name = name.strip()
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            out.append(name)
    return ", ".join(out)


# ---- app identity ------------------------------------------------------------

def app_name(aumid: str) -> str:
    a = aumid or ""
    for key, name in FRIENDLY.items():
        if key in a.lower():
            return name
    a = a.split("!")[-1] if "!" in a else a
    a = a.rsplit("\\", 1)[-1]
    if a.lower().endswith(".exe"):
        a = a[:-4]
    a = a.split("_")[0].split(".")[-1] if "_" in a else a
    return a[:1].upper() + a[1:] if a else "Media"


def app_exe(aumid: str) -> str:
    """The program's .exe name, for finding its audio session, or ''."""
    a = (aumid or "").lower()
    for key, exe in EXE.items():
        if key in a:
            return exe
    a = a.rsplit("\\", 1)[-1]
    return a if a.endswith(".exe") else ""


# ---- helpers ---------------------------------------------------------------

def _secs(value) -> float:
    return value.total_seconds() if isinstance(value, datetime.timedelta) else 0.0


async def _read_thumbnail(ref, limit=8 * 1024 * 1024):
    if ref is None:
        return None
    stream = await ref.open_read_async()
    try:
        size = min(int(stream.size), limit)
        if size <= 0:
            return None
        buf = Buffer(size)
        res = await stream.read_async(buf, size, InputStreamOptions.READ_AHEAD)
        return bytes(memoryview(res))[: res.length]
    finally:
        try:
            stream.close()
        except Exception:
            pass


class MediaWatcher:
    """Polls the current media session and reports it through callbacks.

    on_change(state | None) runs on the media thread after every poll.
    on_sessions(list) runs whenever the set of media apps changes.
    """

    def __init__(self, on_change, on_sessions=None, source: str = ""):
        self.on_change = on_change
        self.on_sessions = on_sessions
        self.source = source or ""        # pinned app id; "" follows Windows
        self._loop = None
        self._mgr = None
        self._wake = None
        self._stop = False
        self._key = None
        self._art = ""
        self._art_hash = ""
        self._art_checks = 0
        self._next_art_check = 0.0
        self._sessions_sig = None

    # ---- lifecycle ------------------------------------------------------

    def start(self):
        threading.Thread(target=self._thread, daemon=True, name="media").start()

    def stop(self):
        self._stop = True
        self.wake()

    def wake(self):
        loop, ev = self._loop, self._wake
        if loop and ev:
            loop.call_soon_threadsafe(ev.set)

    def set_source(self, aumid: str):
        self.source = aumid or ""
        self._key = None                  # re-read everything for the new app
        self.wake()

    def _thread(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._wake = asyncio.Event()
        self._loop.run_until_complete(self._run())

    async def _run(self):
        while not self._stop:
            try:
                if self._mgr is None:
                    self._mgr = await SessionManager.request_async()
                await self._poll()
            except Exception:
                self._mgr = None          # e.g. the media service restarted
                self._key = None
            try:
                await asyncio.wait_for(self._wake.wait(), POLL_S)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    # ---- reading ----------------------------------------------------------

    def _pick(self):
        sessions = list(self._mgr.get_sessions())
        if self.source:
            for s in sessions:
                if s.source_app_user_model_id == self.source:
                    return s, sessions
        current = self._mgr.get_current_session()
        if current is not None:
            return current, sessions
        for s in sessions:
            if int(s.get_playback_info().playback_status) == PLAYING:
                return s, sessions
        return (sessions[0] if sessions else None), sessions

    def _report_sessions(self, sessions, chosen):
        listed = []
        for s in sessions:
            aumid = s.source_app_user_model_id or ""
            try:
                playing = int(s.get_playback_info().playback_status) == PLAYING
            except Exception:
                playing = False
            listed.append({"id": aumid, "app": app_name(aumid), "playing": playing,
                           "current": chosen is not None
                           and aumid == chosen.source_app_user_model_id})
        sig = tuple(tuple(d.values()) for d in listed)
        if sig != self._sessions_sig:
            self._sessions_sig = sig
            if self.on_sessions:
                self.on_sessions(listed)

    async def _poll(self):
        session, sessions = self._pick()
        self._report_sessions(sessions, session)
        if session is None:
            self._key = None
            self.on_change(None)
            return

        props = await session.try_get_media_properties_async()
        title = props.title or ""
        if not title:
            self._key = None
            self.on_change(None)
            return
        aumid = session.source_app_user_model_id or ""
        key = (aumid, title, props.artist or "", props.album_title or "")

        now = time.time()
        if key != self._key:
            self._key = key
            self._art, self._art_hash = "", ""
            # Some players publish the new title a moment before the new
            # thumbnail, so look again for a few seconds after a change.
            self._art_checks = 6
            self._next_art_check = 0.0
        if self._art_checks and now >= self._next_art_check:
            self._art_checks -= 1
            self._next_art_check = now + 0.6
            try:
                data = await _read_thumbnail(props.thumbnail)
            except Exception:
                data = None
            if data:
                digest = hashlib.sha1(data).hexdigest()[:20]
                if digest != self._art_hash:
                    url = artcache.store_bytes(data, digest)
                    if url:
                        self._art, self._art_hash = url, digest

        info = session.get_playback_info()
        tl = session.get_timeline_properties()
        playing = int(info.playback_status) == PLAYING
        start = _secs(tl.start_time)
        end = _secs(tl.end_time) - start
        pos = _secs(tl.position) - start
        # Players only refresh the timeline now and then (Spotify every few
        # seconds), so move it on by the time since their last update.
        try:
            since = now - tl.last_updated_time.timestamp()
            if playing and 0 < since < 3600:
                pos += since
        except Exception:
            pass
        pos = max(0.0, min(pos, end)) if end > 0 else 0.0
        ctrl = info.controls

        self.on_change({
            "id": hashlib.sha1("|".join(key).encode("utf-8")).hexdigest()[:16],
            "title": title,
            "artist": credit_artists(props.artist or "", title),
            "album": props.album_title or "",
            "art": self._art,
            "duration_ms": int(end * 1000),
            "progress_ms": int(pos * 1000),
            "is_playing": playing,
            "server_ts": now * 1000.0,
            "app": app_name(aumid),
            "app_id": aumid,
            "app_exe": app_exe(aumid),
            "can": {
                "play": bool(ctrl.is_play_enabled or ctrl.is_pause_enabled
                             or ctrl.is_play_pause_toggle_enabled),
                "next": bool(ctrl.is_next_enabled),
                "previous": bool(ctrl.is_previous_enabled),
                "seek": bool(ctrl.is_playback_position_enabled) and end > 0,
            },
        })

    # ---- commands -----------------------------------------------------------

    def control(self, name: str, value=None, timeout: float = 4.0) -> bool:
        """Run a transport command on the shown app. Thread-safe."""
        if self._loop is None:
            return False
        future = asyncio.run_coroutine_threadsafe(self._control(name, value), self._loop)
        try:
            return bool(future.result(timeout))
        except Exception:
            return False

    async def _control(self, name, value):
        if self._mgr is None:
            return False
        session, _ = self._pick()
        if session is None:
            return False
        if name == "play":
            ok = await session.try_play_async()
        elif name == "pause":
            ok = await session.try_pause_async()
        elif name == "toggle":
            ok = await session.try_toggle_play_pause_async()
        elif name == "next":
            ok = await session.try_skip_next_async()
        elif name == "previous":
            ok = await session.try_skip_previous_async()
        elif name == "seek":
            start = _secs(session.get_timeline_properties().start_time)
            ticks = int((max(0, int(value or 0)) / 1000 + start) * 10_000_000)
            ok = await session.try_change_playback_position_async(ticks)
        else:
            return False
        # Give the player a moment, then poll so the screen catches up.
        await asyncio.sleep(0.15)
        self._wake.set()
        return ok
