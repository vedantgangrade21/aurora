"""Aurora orchestration: follows what's playing, drives the display, owns the windows."""
import ctypes
import sys
import threading
import time
from pathlib import Path

import webview

from . import config, credits as credits_mod, icon as icon_mod, lyrics as lyrics_mod
from .audio import AudioEngine
from .media import MediaWatcher
from .server import AuroraServer
from .tray import Tray
from .volume import Volume

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# The renderer runs its own playback clock, so a tick only goes out when
# something changed, the clock drifted, or as an occasional refresh.
TICK_DRIFT_MS = 1000
TICK_REFRESH_S = 5.0

APP_ID = "Aurora.AmbientDisplay"


def _claim_taskbar_identity():
    """Without its own AppUserModelID the taskbar groups Aurora under Python
    and shows the Python icon instead of ours."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass


def _timer_resolution(enable: bool):
    """Ask Windows for 1 ms timers so the 60 fps audio pump actually hits 60."""
    try:
        winmm = ctypes.WinDLL("winmm")
        (winmm.timeBeginPeriod if enable else winmm.timeEndPeriod)(1)
    except Exception:
        pass


class Aurora:
    def __init__(self, start_hidden: bool = False):
        self.cfg = config.load()
        self.start_hidden = start_hidden

        self.audio = AudioEngine()
        self.server = AuroraServer(WEB_DIR, self.audio,
                                   on_message=self.handle_message,
                                   on_connect=self.initial_messages)
        self.media = MediaWatcher(self._on_media, self._on_sessions,
                                  source=self.cfg.get("source_app") or "")
        self.volume = Volume()
        self.sessions = []
        self._last_tick = None
        self._last_tick_at = 0.0

        self.track = None
        self.lyrics = None
        self.status = {"type": "status", "state": "starting", "message": ""}

        self.display = None
        self.tray = None
        # pywebview does not report show/hide back to us, so track it ourselves.
        self._display_visible = not start_hidden
        self._stop = threading.Event()
        self._quitting = False
        self._lyrics_token = 0
        # Full artist credits by track id, looked up after the track starts.
        self._credits: dict[str, str] = {}

    # ---- setup --------------------------------------------------------

    def run(self):
        _timer_resolution(True)
        _claim_taskbar_identity()
        ico_path, _ = icon_mod.ensure_files()
        url = self.server.start()
        self.audio.start()

        self.display = webview.create_window(
            "Aurora",
            url,
            width=1280,
            height=820,
            min_size=(760, 520),
            frameless=True,
            easy_drag=False,
            background_color="#07070C",
            fullscreen=bool(self.cfg.get("start_fullscreen")),
            on_top=bool(self.cfg.get("always_on_top")),
            hidden=self.start_hidden,
        )
        self.display.events.closing += self._on_display_closing

        self.tray = Tray(self.show_display, self.open_settings, self.quit)
        self.tray.start()

        self.media.start()

        # Older pywebview builds do not take an icon; fall back rather than fail.
        try:
            webview.start(private_mode=False, debug=False, icon=str(ico_path))
        except TypeError:
            webview.start(private_mode=False, debug=False)
        self.shutdown()

    # ---- window plumbing ----------------------------------------------

    # pywebview may or may not hand the window to event handlers depending on
    # version, so this stays tolerant about its arguments.
    def _on_display_closing(self, *_args):
        if self._quitting:
            return True
        self.display.hide()   # closing the display just parks it in the tray
        self._display_visible = False
        return False

    def show_display(self):
        try:
            self.display.show()
            self.display.restore()
            self._display_visible = True
        except Exception:
            pass

    def open_settings(self):
        self.show_display()
        self.server.broadcast({"type": "open_settings"})

    def quit(self):
        self._quitting = True
        self._stop.set()
        try:
            self.display.destroy()
        except Exception:
            pass

    def shutdown(self):
        self._stop.set()
        self.audio.stop()
        self.media.stop()
        try:
            self.tray.stop()
        except Exception:
            pass
        self.server.stop()
        _timer_resolution(False)

    # ---- state out ----------------------------------------------------

    def initial_messages(self, role: str):
        messages = [
            {"type": "config", "config": config.public()},
            dict(self.status, audio=self.audio.status()),
            {"type": "sessions", "sessions": self.sessions},
        ]
        if self.track:
            messages.append({"type": "track", "track": self.track})
            messages.append(self._tick_message(self.track))
            if self.lyrics:
                messages.append(dict(self.lyrics, type="lyrics"))
        elif role == "display":
            messages.append({"type": "idle"})
        return messages

    def _set_status(self, state, message=""):
        if self.status.get("state") == state and self.status.get("message") == message:
            return
        self.status = {"type": "status", "state": state, "message": message}
        self.server.broadcast(dict(self.status, audio=self.audio.status()))

    # ---- now playing ----------------------------------------------------

    def _on_media(self, track):
        """Called by the media watcher after every poll (media thread)."""
        if track is None:
            if self.track is not None:
                self.track = None
                self.lyrics = None
                self._last_tick = None
                self.server.broadcast({"type": "idle"})
            self._set_status("idle", "Nothing is playing right now.")
            return

        self.volume.follow(track.get("app_exe") or "")
        full = self._credits.get(track["id"])
        if full:
            track["artist"] = full
        previous = self.track
        self.track = track
        if previous is None or track["id"] != previous.get("id"):
            self.lyrics = None
            self._last_tick = None
            self.server.broadcast({"type": "track", "track": track})
            self._load_lyrics(track)
            if not full:
                self._load_credits(track)
        elif track.get("art") != previous.get("art"):
            # Same song, but the artwork arrived late or was replaced.
            self.server.broadcast({"type": "track", "track": track})

        self._set_status("ok", track.get("app", ""))
        self._maybe_tick(track)

    def _on_sessions(self, sessions):
        self.sessions = sessions
        self.server.broadcast({"type": "sessions", "sessions": sessions})

    def _tick_message(self, track: dict) -> dict:
        return {
            "type": "tick",
            "id": track["id"],
            "progress_ms": track["progress_ms"],
            "duration_ms": track["duration_ms"],
            "is_playing": track["is_playing"],
            "server_ts": track["server_ts"],
            "volume": self.volume.level,
            "supports_volume": self.volume.target != "none" and self.volume.level is not None,
            "volume_target": self.volume.target,
            "app": track.get("app", ""),
            "can": track.get("can") or {},
        }

    def _maybe_tick(self, track: dict):
        msg = self._tick_message(track)
        now = time.time()
        last = self._last_tick
        send = last is None or now - self._last_tick_at >= TICK_REFRESH_S
        if not send:
            for key in ("id", "duration_ms", "is_playing", "volume",
                        "supports_volume", "volume_target", "can"):
                if msg[key] != last[key]:
                    send = True
                    break
        if not send:
            predicted = last["progress_ms"]
            if last["is_playing"]:
                predicted += msg["server_ts"] - last["server_ts"]
            send = abs(predicted - msg["progress_ms"]) > TICK_DRIFT_MS
        if send:
            self._last_tick = msg
            self._last_tick_at = now
            self.server.broadcast(msg)

    def _load_credits(self, track: dict):
        """Swap in the song's full artist list once it has been looked up."""
        reported = track.get("artist") or ""

        def work():
            try:
                full = credits_mod.lookup(dict(track, artist=reported))
            except Exception:
                return   # offline or blocked: keep what the player reported
            if not full or full == reported:
                return
            if len(self._credits) > 500:
                self._credits.clear()
            self._credits[track["id"]] = full
            current = self.track
            if current is not None and current.get("id") == track["id"]:
                current["artist"] = full
                self.server.broadcast({"type": "track", "track": dict(current)})

        threading.Thread(target=work, daemon=True, name="credits").start()

    def _load_lyrics(self, track: dict):
        self._lyrics_token += 1
        token = self._lyrics_token

        def work():
            result = lyrics_mod.fetch(track)
            if token != self._lyrics_token:
                return   # a newer track already superseded this lookup
            payload = dict(result, type="lyrics", track_id=track["id"])
            self.lyrics = payload
            self.server.broadcast(payload)

        threading.Thread(target=work, daemon=True, name="lyrics").start()

    # ---- messages in ---------------------------------------------------

    def handle_message(self, data: dict):
        kind = data.get("type")
        if kind == "setting":
            patch = data.get("patch") or {}
            self.cfg = config.set_many(patch)
            self._apply_settings(patch)
            if "source_app" in patch:
                self.media.set_source(self.cfg.get("source_app") or "")
            self.server.broadcast({"type": "config", "config": config.public()})
        elif kind == "action":
            self._action(data.get("name") or "")
        elif kind == "control":
            self._control(data.get("name") or "", data.get("value"))
        elif kind == "reload_lyrics":
            if self.track:
                track_id = self.track.get("id") or ""
                lyrics_mod._memo.pop(track_id, None)
                path = lyrics_mod._cache_path(track_id)
                try:
                    path.unlink(missing_ok=True)
                except Exception:
                    pass
                self._load_lyrics(self.track)

    def _control(self, name: str, value):
        if name == "volume":
            try:
                self.volume.set(int(value or 0))
            except (TypeError, ValueError):
                pass
            return
        if name not in ("play", "pause", "next", "previous", "seek"):
            return
        if self.track is None:
            self.server.broadcast({"type": "toast", "text": "Nothing is playing."})
            return
        if not self.media.control(name, value):
            app = self.track.get("app") or "This app"
            self.server.broadcast({"type": "toast", "text": f"{app} didn't accept that."})

    def _apply_settings(self, patch: dict):
        if "always_on_top" in patch:
            try:
                self.display.on_top = bool(patch["always_on_top"])
            except Exception:
                pass

    def _action(self, name: str):
        if name == "close":
            self.display.hide()
            self._display_visible = False
        elif name == "minimize":
            self.display.minimize()
            self._display_visible = False
        elif name == "fullscreen":
            self.display.toggle_fullscreen()
        elif name == "quit":
            self.quit()

def main():
    from . import singleton
    if not singleton.acquire():
        singleton.notify_already_running()
        return
    start_hidden = "--tray" in sys.argv
    Aurora(start_hidden=start_hidden).run()
