"""Volume for the app that is playing, through the Windows volume mixer.

The slider changes that program's own level in the mixer (the same as
dragging its slider in Windows' volume mixer), so other sounds are left
alone. When the program cannot be matched to an audio session (some store
apps, or a player that has not made a sound yet) it falls back to the system
volume.

All COM work happens on one dedicated thread.
"""
import queue
import sys
import threading


class Volume:
    def __init__(self):
        self.exe = ""                 # program to follow, e.g. "spotify.exe"
        self.level = None             # 0-100, or None before the first read
        self.target = "none"          # "app" | "system" | "none"
        self._q = queue.Queue()
        threading.Thread(target=self._thread, daemon=True, name="volume").start()

    def follow(self, exe: str):
        exe = (exe or "").lower()
        if exe != self.exe:
            self.exe = exe
            self._q.put(("read", None))

    def set(self, percent: int):
        self._q.put(("set", max(0, min(100, int(percent)))))

    # ---- COM thread -----------------------------------------------------

    def _thread(self):
        # Multithreaded apartment, so COM objects made here can be released
        # from any thread when the garbage collector frees them. comtypes
        # initialises COM on the thread that first imports it, using
        # sys.coinit_flags, so the flag must be set before that import.
        sys.coinit_flags = 0
        try:
            import comtypes
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            except OSError:
                pass
        except Exception:
            self.target = "none"
            return
        while True:
            try:
                op, value = self._q.get(timeout=1.0)
                pending = [(op, value)]
                while not self._q.empty():      # a slider drag sends a burst
                    pending.append(self._q.get_nowait())
                sets = [v for o, v in pending if o == "set"]
                if sets:
                    self._apply(sets[-1])
            except queue.Empty:
                pass
            except Exception:
                pass
            try:
                self._read()
            except Exception:
                self.target, self.level = "none", None

    def _sessions(self):
        from pycaw.pycaw import AudioUtilities
        if not self.exe:
            return []
        found = []
        for s in AudioUtilities.GetAllSessions():
            try:
                if s.Process is not None and s.Process.name().lower() == self.exe:
                    found.append(s)
            except Exception:
                continue
        return found

    def _endpoint(self):
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        dev = AudioUtilities.GetSpeakers()
        if hasattr(dev, "EndpointVolume"):
            return dev.EndpointVolume
        # QueryInterface takes its own reference. Never ctypes.cast a comtypes
        # pointer: both copies would Release() and corrupt memory.
        return dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None) \
                  .QueryInterface(IAudioEndpointVolume)

    def _read(self):
        sessions = self._sessions()
        if sessions:
            self.level = round(sessions[0].SimpleAudioVolume.GetMasterVolume() * 100)
            self.target = "app"
        else:
            self.level = round(self._endpoint().GetMasterVolumeLevelScalar() * 100)
            self.target = "system"

    def _apply(self, percent: int):
        scalar = percent / 100
        sessions = self._sessions()
        if sessions:
            # Browsers run one audio session per process; move them together.
            for s in sessions:
                s.SimpleAudioVolume.SetMasterVolume(scalar, None)
        else:
            self._endpoint().SetMasterVolumeLevelScalar(scalar, None)
