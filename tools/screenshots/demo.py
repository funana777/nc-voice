# SPDX-License-Identifier: AGPL-3.0-or-later
"""NC Voice with a pretend server, microphone and speaker, for screenshots.

The window, texts, icons and stages are the real app. Only the edges are replaced, with
the project's own test server (tests/fake_server.py). It reads commands from stdin.
"""
import dataclasses, io, os, sys, wave
from pathlib import Path

REPO = Path(os.environ["REPO"])
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
os.environ["NC_VOICE_DATA_DIR"] = str(REPO / "data")
os.environ["NC_VOICE_LAUNCHER"] = str(REPO / "scripts/nc-voice")

import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1"); gi.require_version("Gst", "1.0")
from gi.repository import Adw, Gio, GLib, Gst
from fake_server import FakeNextcloud
from nc_voice import app as A, audio, hotkey
from nc_voice.settings import SettingsStore
from nc_voice.types import Settings, WakeWordStatus

def silence(seconds):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", "")); w.writeframes(bytes(int(32000 * seconds)))
    return out.getvalue()

def turn(question, answer, seconds=6.0, **more):
    return {"transcript": question, "answer": answer, "audio": silence(seconds), "audio_mime": "audio/wav", **more}

# ---- the demo conversation: edit the texts here ---------------------------
EVENT = [{"name": "schedule_event", "args": {"title": "Lunch with Bob", "start": "Tomorrow, 12:30"}}]
TURNS = [
    turn("What is on my calendar tomorrow?",
         "You have two meetings tomorrow: the design review at 10:00 and a call with Bob at 15:00."),
    turn("Add lunch with Bob at half past twelve.", "I can add the event “Lunch with Bob” for you.", 1.0,
         pending_actions=EVENT),
    turn("", "Done. “Lunch with Bob” is in your calendar for tomorrow, 12:30."),
]
# ---------------------------------------------------------------------------

SHOWN_SERVER = "https://cloud.example.com"  # the pictures show this address
LOGGED_IN = os.environ.get("LOGGED_IN", "1") == "1"
nc = FakeNextcloud(turn_script=TURNS, polls_before_done=3).__enter__()
SettingsStore().save(Settings(
    SHOWN_SERVER if LOGGED_IN else None, nc.login_name if LOGGED_IN else None, nc.user_id if LOGGED_IN else None,
    wake_word_enabled=os.environ.get("WAKE", "1") == "1", say_phrases=False))

class Keyring:
    def lookup(self, _server, _login, done): done(nc.app_password, None)
    def store(self, *args): args[-1](None)
    def clear(self, *args): args[-1](None)

class WakeWord(A.WakeWordService):
    """Listens for show: the real status texts, no download and no microphone."""
    def enable(self, *, paused=False):
        self._set_status(WakeWordStatus.PAUSED if paused else WakeWordStatus.LISTENING); return self.status
    def pause(self):
        if self.status is WakeWordStatus.LISTENING: self._set_status(WakeWordStatus.PAUSED)
    def resume(self):
        if self.status is WakeWordStatus.PAUSED: self._set_status(WakeWordStatus.LISTENING)
    def disable(self): self._set_status(WakeWordStatus.OFF)

def sink():
    s = Gst.ElementFactory.make("fakesink", None); s.set_property("sync", True); return s

RealAudio = audio.GstAudioBackend
backend = None
def make_audio():
    global backend
    backend = RealAudio(mic_source_desc="audiotestsrc is-live=true freq=440 ! volume name=talk mute=true",
                        audio_sink_factory=sink, earcon_sink_desc="fakesink sync=true")
    return backend

RealClient = A.NCClient
A.NCClient = lambda creds, **kw: RealClient(dataclasses.replace(creds, server=nc.url), **kw)
# Both shortcuts are shown as set up; nothing is changed in any settings.
hotkey.available = lambda: True
hotkey.current = lambda shortcut=hotkey.TOGGLE: shortcut.bindings[0]
A.Keyring, A.GstAudioBackend, A.WakeWordService = Keyring, make_audio, WakeWord
if os.environ.get("SCHEME") == "dark": Adw.init(); Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.PREFER_DARK)
app = A.NCVoiceApp()

def talk(on):
    backend._recorder._pipeline.get_by_name("talk").set_property("mute", not on)

def command(channel, _condition):
    line = channel.readline().strip()
    if line == "show": app._window.present()
    elif line == "hide": app._window.close()
    elif line == "toggle": app._tray_toggle()
    elif line == "mute": app.activate_action("mute", None)
    elif line == "talk": talk(True)
    elif line == "quiet": talk(False)
    elif line == "confirm": app._window.activate_action("win.confirm", None)
    elif line == "settings": app.activate_action("preferences", None)
    elif line == "close-settings": app._preferences.force_close()
    elif line == "quit": app.activate_action("quit", None)
    print("DEMO", line, "->", app._stage.value, "muted" if app._muted else "", flush=True)
    return line != "quit"

GLib.io_add_watch(sys.stdin, GLib.PRIORITY_DEFAULT, GLib.IO_IN, command)
sys.exit(app.run(["nc-voice", "--background"]))
