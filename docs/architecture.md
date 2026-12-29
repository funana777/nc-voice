# NC Voice: architecture for version 1

Status: the design of version 1, updated to match the code after integration. Section 13
overrides everything above it. Five work packages (WP1–WP5) built it in parallel (section 11).
Inputs:

- `docs/requirements.md` (requirements)
- `docs/api-contract.md` (server API contract, Assistant commit `d41f5eb`; "contract §n" below)
- research results for audio, desktop and account (experiments, not part of the repo)

Already written, and shared by every package: `src/nc_voice/types.py` (all shared
dataclasses, enums, events, effects, exceptions and interfaces),
`src/nc_voice/__init__.py` (`__version__ = "0.3.0"`), and `tests/conftest.py`
(sys.path, isolated XDG dirs, skip markers). **Code against `types.py` exactly.**
If a type is missing or wrong, ask the architect. Do not add a parallel definition.

Citations: `file:line` with no repo prefix refers to
https://github.com/nextcloud/assistant at commit `d41f5eb`. "server
master" means https://github.com/nextcloud/server at `44203b7`. **UNVERIFIED** marks anything not
checked against code or by experiment.

---

## 1. Decisions, and how conflicts between the inputs were resolved

| # | Topic | Conflict | Decision | Why |
|---|---|---|---|---|
| D1 | Upload format | Audio research recommends Ogg/Opus at 24 kbps. The contract (§9) recommends WAV. | **WAV, S16LE, 16 kHz, mono** (`config.RECORDING_FORMAT = AudioFormat.WAV`). Ogg/Opus and WebM/Opus stay available as a one-line config switch. | The web UI uploads WAV (`src/components/fields/AudioRecorderWrapper.vue:147`, `src/components/ChattyLLM/InputArea.vue:319`). Whether STT providers accept Opus is UNVERIFIED. Size does not matter here: the 30 s maximum utterance is 0.96 MB of WAV. |
| D2 | Deleting spoken answers | Requirements: "Voice messages and spoken answers ... the app deletes its own files" after 48 h. Contract §8.2 and the account research: answer audio is a task output file in app data, which no client can reach. | **v1 deletes only its own uploads (recordings) after 48 h.** Answer audio is kept in memory or in a temp file and deleted locally right after playback. On the server, answer audio is removed by core task cleanup (about 6 months = `60*60*24*31*6` s on server master, `Manager.php:128`, `RemoveOldTasksBackgroundJob.php:32,41`). **Never** call `DELETE /ocs/v2.php/taskprocessing/task/{id}`: it deletes only the task row and orphans the file (server master `Manager.php:1210-1213`, `:2091-2113`). The README must say this plainly. | No server changes in v1. **Requirements text needs a product decision**; see section 12. |
| D3 | Detecting the Context Agent | Contract §11.3: it is UNVERIFIED whether `GET /ocs/v2.php/taskprocessing/tasktypes` lists internal task types. | **Resolved: it does.** `taskTypes()` returns `getTaskTypesInternal()` (server master `core/Controller/TaskProcessingApiController.php:142-148`), which maps `Manager::getAvailableTaskTypes()` with no filter (`:66-133`). `getAvailableTaskTypes` includes every type that has a provider and only *marks* internal ones with `isInternal` (server master `lib/private/TaskProcessing/Manager.php:959-1023`, `'isInternal' => ... instanceof IInternalTaskType` at `:1008`). So the parts check uses that endpoint. Note: the server caches the list for 60 s (`:1021`). | Read on server master. Nextcloud 35/36 release branches were not checked (UNVERIFIED), but this is the same code path. |
| D4 | Default hotkey | The first requirements gave Super+Space as an example. Desktop research: Super+Space is GNOME's input-source switcher (`org.gnome.desktop.wm.keybindings switch-input-source`). | **Super+Alt+Space** (`<Super><Alt>space`); the alternative offered is Ctrl+Super+Space. | Tested free in GNOME 46, mutter, Ubuntu Dock and Tiling Assistant (desktop research `test_hotkey.py`). |
| D5 | Global hotkey mechanism | — | GNOME custom keybinding running `<absolute launcher> --toggle`, installed only on consent from Preferences. Single-instance `Adw.Application` with `HANDLES_COMMAND_LINE`. No XDG GlobalShortcuts portal. | xdg-desktop-portal-gnome 46 does not implement GlobalShortcuts (desktop research §1a). |
| D6 | Agency confirmation | Contract §5.2: a spoken "yes" cannot confirm (a new voice message rejects the pending actions). | **Confirm / Cancel buttons** (Enter / Esc). Confirm sends `new_message` with empty content, then `generate?agencyConfirm=1`. **Cancel and Esc end the conversation without any request.** The session is abandoned, and pending actions run only when `generate` is called with `agencyConfirm != 0` on that session (`lib/Service/ChatService.php:772-806`). A 60 s timeout also ends the conversation. | This keeps Esc meaning "stop and end" in every state. It needs no extra round trip and no unverified agent behaviour. |
| D7 | Session title | The brief suggests "NC Voice <date>". Contract §1.1 suggests leaving the title out, so the server titles the session from the first transcript. | Send `title = strftime("NC Voice %Y-%m-%d %H:%M")` (`config.CONVERSATION.session_title_format`). Setting the value to `None` gives the server behaviour. | Voice sessions are easy to recognise in the web UI. It is a one-line change if the product prefers transcript titles. |
| D8 | Keyring schema name | Account research used `com.nextcloud.NCVoice.AppPassword`. | `io.github.funana777.NCVoice.AppPassword` (`config.KEYRING_SCHEMA`), attributes `server`, `loginName`. | Matches the app id. A third-party app should not use the `com.nextcloud` namespace. |
| D9 | Server errors spoken out loud | The brief says "speak/show short error". | **Show** the short error text and play the `ERROR` earcon. Nothing is spoken. | v1 has no on-device TTS (requirements, Scope). A server TTS call during an error would often fail for the same reason. |
| D10 | Answer audio format | The contract says it depends on the provider (§9). | Save the bytes with an extension derived from the sniffed `Content-Type` and play them with `playbin`, which detects the format itself. | — |
| D11 | Mic source | — | `pulsesrc` (with `media.role=phone`, client name "NC Voice"); fall back to `autoaudiosrc`. | Audio research §1. On Ubuntu noble `pulsesrc` is in gstreamer1.0-plugins-good (checked with `dpkg -S` in this container). |
| D12 | Trash bin | WebDAV DELETE moves files to the trash when files_trashbin is enabled. | **Replaced by F2:** every DELETE asks the server to skip the trash bin. | Recordings are really gone after 48 h. |
| D13 | Wake word | Requirements: optional "Hey Nextcloud", off by default, using Vosk. | `wakeword.py` (WP3). The grammar is `["hey next cloud", "[unk]"]`. It triggers only on the tokens `hey next cloud` in a row. A final result comes 660–980 ms after the phrase, and this grammar alone also accepts many similar sentences. So when a **partial** result has shown the phrase for a moment, the last 3 s are decoded again with a grammar that also knows common neighbour words, and only that second look decides (section 4.10). Checked with the first grammar: "hey next cloud" matched; "next cloud [unk]", "hey next [unk]" and "[unk]" did not. The model zip has sha256 `30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498` (checked against the download URL). | — |
| D14 | appsink/appsrc without GstApp typelib | The `GstApp` typelib (gir1.2-gst-plugins-base-1.0) is not installed in the container and is not in the apt list. | Use action signals only: `appsrc.emit("push-buffer", buf)`, `appsink.emit("pull-sample")` in a `new-sample` handler. | Checked in this container: appsink with `emit-signals=true` delivered 20 buffers through `emit("pull-sample")`, on a streaming thread (`Dummy-1`). |

---

## 2. Package layout

```
nc-voice/
├── LICENSE                         AGPL-3.0-or-later full text            (WP5)
├── README.md                                                              (WP5)
├── pyproject.toml                  metadata + pytest config, no pip deps  (WP5)
├── .gitignore                                                             (WP5)
├── docs/
│   ├── requirements.md, api-contract.md (existing)
│   └── architecture.md             this file                              (architect)
├── scripts/
│   ├── nc-voice                    launcher (bash)                        (WP5)
│   ├── install.sh                  user-local install / --uninstall      (WP5)
│   ├── install-wakeword.sh         only where the app has no download: venv + vosk (WP5)
│   └── run-tests.sh                dbus-run-session + xvfb-run + pytest  (WP5)
├── data/                                                                  (WP4)
│   ├── io.github.funana777.NCVoice.desktop
│   ├── io.github.funana777.NCVoice.metainfo.xml        (optional)
│   └── icons/hicolor/
│       ├── scalable/apps/io.github.funana777.NCVoice.svg
│       └── symbolic/apps/io.github.funana777.NCVoice-symbolic.svg
│                            io.github.funana777.NCVoice-listening-symbolic.svg
│                            io.github.funana777.NCVoice-muted-symbolic.svg
│                            io.github.funana777.NCVoice-wakeword-symbolic.svg
├── src/nc_voice/
│   ├── __init__.py          version                                  (architect, done)
│   ├── __main__.py          `python -m nc_voice`                     (WP4)
│   ├── types.py             shared types                             (architect, done)
│   ├── config.py            ALL behaviour values + paths + messages  (WP1)
│   ├── plaintext.py         Markdown -> plain text, to read or speak (WP1)
│   ├── phrases.py           spoken phrases while the user waits      (added in 0.2.0)
│   ├── settings.py          settings.json (non-secret)               (WP1)
│   ├── worker.py            thread pool -> GLib.idle_add; scheduler  (WP1)
│   ├── conversation.py      pure state machine                       (WP1)
│   ├── controller.py        executes effects; glue, no Gtk           (WP1)
│   ├── cleanup.py           ledger + 48 h deletion                   (WP1)
│   ├── api.py               Nextcloud HTTP client (Assistant+WebDAV) (WP2)
│   ├── account.py           Login Flow v2, keyring, logout           (WP2)
│   ├── audio.py             VAD, recorder, player, earcons           (WP3)
│   ├── wakeword.py          Vosk wake word + download                (WP3)
│   ├── vosk_engine.py       import vosk; try it in a child process
│   ├── tray.py              StatusNotifierItem + dbusmenu (Gio)      (WP4)
│   ├── hotkey.py            GNOME custom shortcut                    (WP4)
│   ├── autostart.py         ~/.config/autostart entry                (WP4)
│   ├── screenlock.py        GNOME screen lock                        (WP4)
│   ├── app.py               Adw.Application, composition root        (WP4)
│   └── ui/
│       ├── __init__.py                                               (WP4)
│       ├── window.py        conversation window                      (WP4)
│       ├── login.py         login page widget                        (WP4)
│       ├── a11y.py          screen reader helpers                    (WP4)
│       └── preferences.py   Adw.PreferencesDialog                    (WP4)
└── tests/                   see section 10
```

### Running and installing (system Python: 3.12 on Ubuntu 24.04, 3.14 on 26.04; apt only)

apt line for the README (Ubuntu 24.04 and 26.04):

```
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gstreamer-1.0 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gir1.2-secret-1 \
  python3-requests gnome-keyring
# only for scripts/install-wakeword.sh: sudo apt install python3-venv
# only for running the tests:        sudo apt install python3-pytest xvfb dbus-daemon espeak-ng
```

(`pulsesrc`, `level`, `wavenc` and `mpg123audiodec` come from gstreamer1.0-plugins-good.
`playbin`, `appsrc`, `appsink`, `opusenc` and `oggmux` come from plugins-base. Checked
with `dpkg -S`. `dbus-daemon` provides `dbus-run-session`.)

- `scripts/nc-voice` (bash): `REPO=$(dirname "$(dirname "$(readlink -f "$0")")")`.
  It exports `PYTHONPATH="$REPO/src${PYTHONPATH:+:$PYTHONPATH}"`,
  `NC_VOICE_LAUNCHER="$(readlink -f "$0")"` and `NC_VOICE_DATA_DIR="$REPO/data"`. It
  picks `PY="${XDG_DATA_HOME:-$HOME/.local/share}/nc-voice/venv/bin/python"` if that is
  executable, else `/usr/bin/python3.12`, else `/usr/bin/python3`. Then it runs `exec "$PY" -P -m nc_voice "$@"`.
- `scripts/install.sh` (no sudo):
  - Links `~/.local/bin/nc-voice` to `$REPO/scripts/nc-voice`.
  - Installs the desktop file to `~/.local/share/applications/` and rewrites `Exec=` to the
    absolute launcher path.
  - Copies the icons to `~/.local/share/icons/hicolor/...`.
  - Runs `update-desktop-database ~/.local/share/applications` if it exists.
  - Never creates an icon cache in `~/.local/share/icons/hicolor`, and removes one that an
    older version made: other installers do not refresh it, so their icons would stay hidden.
    A cache that is not ours is refreshed. The folder is touched, so that GTK reads it again.
  - Prints the apt line if `python3 -c 'import gi; gi.require_version("Gtk","4.0"); gi.require_version("Adw","1"); gi.require_version("Gst","1.0"); gi.require_version("Secret","1"); import requests'` fails.
  - `--uninstall` reverses everything. It does not delete settings, the keyring entry or
    models; it prints where they are.
- `scripts/install-wakeword.sh` is only for computers without a download in the app (F18), and
  for people who used it earlier. It runs
  `python3 -m venv --system-site-packages "$VENV"` (the same path the launcher checks),
  then `"$VENV/bin/pip" install "vosk==0.3.45"`, then checks that
  `"$VENV/bin/python" -c "import gi, vosk"` works. This handles PEP 668: nothing is
  installed into system Python. It does **not** download the model; the app does that on
  consent.
- `scripts/run-tests.sh`: `cd "$REPO" && dbus-run-session -- xvfb-run -a /usr/bin/python3 -m pytest -q "$@"`.
  If the venv exists, use its python so the vosk tests can run.
- `pyproject.toml`:
  - `[project] name="nc-voice" version="0.3.0" requires-python=">=3.12" license="AGPL-3.0-or-later"`
    with **no** `dependencies`. They come from apt; listing them would make pip try PyPI
    builds of PyGObject.
  - `[project.optional-dependencies] wakeword=["vosk==0.3.45"]`
  - `[project.scripts] nc-voice="nc_voice.app:main"`
  - `[tool.setuptools.packages.find] where=["src"]`
  - `[tool.pytest.ini_options] testpaths=["tests"]`

---

## 3. Dependency graph and threading rules

### 3.1 Allowed imports (acyclic; arrows mean "may import")

```
types      -> (stdlib only)
config     -> types                                  (stdlib only, no gi)
settings   -> types, config                          (stdlib only)
plaintext  -> config                                 (stdlib only)
conversation -> types, config, plaintext             (stdlib only)  ← unit-testable without gi
cleanup    -> types, config                          (stdlib only; CleanupService takes TaskRunner/Scheduler by injection)
phrases    -> types, config                          (stdlib only; takes a TaskRunner by injection)
worker     -> types            + gi: GLib
controller -> types, config, conversation, cleanup   + gi: none (GLib only via injected worker objects)
api        -> types, config, plaintext    + requests  (no gi)
account    -> types, config, api, settings + gi: GLib, Secret   (no Gtk)
audio      -> types, config    + gi: GLib, Gst
vosk_engine -> (nothing)                             (stdlib only; also runs as a script; vosk lazy, inside functions)
wakeword   -> types, config, vosk_engine, worker (default scheduler)    + gi: GLib, Gst; requests
hotkey     -> config           + gi: Gio, Gtk (accelerator_parse only)
autostart  -> config           + gi: GLib, Gio
screenlock -> (nothing)        + gi: Gio, GLib
tray       -> types, config    + gi: Gio, GLib
ui.a11y    -> (nothing)                                     + Gtk, Gio
ui.login   -> types, config, account, ui.a11y               + Gtk, Adw
ui.window  -> types, config, plaintext, ui.login, ui.a11y            + Gtk, Adw
ui.preferences -> types, config, settings, account, hotkey, autostart, wakeword + Gtk, Adw
app        -> everything above
__main__   -> app
```

Forbidden: any module importing `app`. `conversation`, `config`, `settings`,
`cleanup` and `types` importing `gi` or `requests`. `api` importing `gi`. Any
non-UI module importing `Gtk`/`Adw` (`hotkey` may import Gtk only for
`Gtk.accelerator_parse`).

### 3.2 Threading rules (all packages)

1. **Main thread** = the GTK main loop (default GLib main context). All GTK, all
   GStreamer state changes, `bus.add_signal_watch()`, libsecret async calls,
   `Controller.handle()` and every observer callback run here.
2. **Network is never on the main thread.** `api.py` and the sync helpers in `account.py`
   block. They are called only inside `worker.Worker.submit(fn, on_done, on_error)`, which
   runs `fn` in a `concurrent.futures.ThreadPoolExecutor(max_workers=4,
   thread_name_prefix="ncv-worker")` and delivers `on_done(result)` /
   `on_error(exc)` with `GLib.idle_add` on the main thread. The controller has its own
   Worker with 16 threads: a stopped job can wait up to two minutes for a slow upload, and
   must not block the next conversation. Each wake-word download has a Worker of its own,
   for the same reason. The phrases have a Worker with one thread, so a server
   that does not answer never delays login or the removal of the app password.
3. **GStreamer**: bus messages are read with `bus.add_signal_watch()`, called on the main
   thread, so handlers run on the main thread. Never use `bus.set_sync_handler` for logic.
   The one streaming-thread callback allowed is `wakeword`'s appsink `new-sample` handler.
   It may only feed Vosk and must hand detections over with `GLib.idle_add`.
4. Callbacks that cross threads (`on_uploaded` and `on_answer` of the turns, called on a
   worker thread) must touch only thread-safe objects (`cleanup.Ledger` is thread-safe), or
   use `runner.post(fn)`, which runs `fn` on the main thread before the job's result.
5. **Cancellation**: every network job gets a `threading.Event`. `api.py` checks it between
   HTTP calls and sleeps with `cancel.wait(interval)` while polling. In-flight HTTP calls
   are not interrupted; their results are dropped by token (section 5).
6. **Blocking sync libsecret calls** are allowed only in worker threads. The app uses
   async calls on the main thread (an unlock or create prompt can block).

---

## 4. Module specifications

Signatures are binding; private helpers are free. Every public function has a docstring.
Use `logging.getLogger(__name__)`. **Never log** app passwords, poll tokens,
`Authorization` headers or audio bytes.

### 4.1 `config.py` (WP1): the ONE place for behaviour values

Stdlib only. Implement **exactly these names and values** (other packages already code
against them):

```python
from pathlib import Path
import os, time
from .types import (AudioFormat, ConversationDesign, Earcon, EarconDesign, EarconSpec, ErrorKind,
                    NetworkDesign, RetentionDesign, ServerPart, Stage, StageInfo, TrayState,
                    VoiceDesign, WakeWordDesign, AppError, NCError)
from . import __version__

APP_ID = "io.github.funana777.NCVoice"
APP_NAME = "NC Voice"
DIR_NAME = "nc-voice"
KEYRING_SCHEMA = "io.github.funana777.NCVoice.AppPassword"

# steady_*, speech_above_noise_db: how background noise is told from speech (section 4.9)
VOICE = VoiceDesign(level_interval_ms=50, speech_start_db=-38.0, speech_keep_db=-45.0,
    noise_margin_db=12.0, calibration_ms=300, noise_floor_max_db=-35.0, min_speech_ms=200,
    end_silence_ms=1200, max_utterance_ms=30_000, no_speech_timeout_ms=8_000,
    steady_range_db=6.0, steady_noise_ms=3_000, speech_above_noise_db=6.0,
    sample_rate=16_000, opus_bitrate=24_000)
RECORDING_FORMAT = AudioFormat.WAV
# extension, MIME type of an upload in each format
AUDIO_FORMAT_FILES = {AudioFormat.WAV: ("wav", "audio/wav"),
                      AudioFormat.OGG_OPUS: ("ogg", "audio/ogg"),
                      AudioFormat.WEBM_OPUS: ("webm", "audio/webm")}
# Content-Type of a downloaded answer -> file extension (unknown -> "bin"; playbin sniffs anyway)
ANSWER_MIME_EXT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav", "audio/x-wav": "wav",
                   "audio/wave": "wav", "audio/ogg": "ogg", "audio/opus": "ogg", "audio/webm": "webm",
                   "audio/flac": "flac", "audio/x-flac": "flac", "audio/aac": "aac", "audio/mp4": "m4a"}

EARCONS = EarconDesign(sample_rate=48_000, volume_dbfs=-18.0, attack_ms=8, second_harmonic=0.15,
    tail_ms=30, sounds={
        Earcon.GOT_IT:    EarconSpec(((660.0, 90), (880.0, 130))),               # rising
        Earcon.GOODBYE:   EarconSpec(((880.0, 110), (660.0, 110), (494.0, 220))), # falling
        Earcon.ATTENTION: EarconSpec(((880.0, 120), (0.0, 70), (880.0, 120))),    # two equal beeps
        Earcon.LISTENING: EarconSpec(((988.0, 80),)),                             # one short high beep
        Earcon.AWAKE:     EarconSpec(((380.0, 100),), glide=2.4),                 # a soft plop (F20)
        Earcon.ERROR:     EarconSpec(((440.0, 160), (330.0, 260))),               # low falling
    })
EARCON_SETTLE_MS = 250   # an earcon counts as playing for its length plus this time (F9)

CONVERSATION = ConversationDesign(confirm_timeout_ms=60_000,
                                  session_title_format="NC Voice %Y-%m-%d %H:%M",
                                  long_waits_ms=(15_000, 30_000, 60_000))
# F14: spoken by the user's own server beforehand. English only in this version.
PHRASES = PhraseDesign(texts={Phrase.GOT_IT: ("Okay, one moment.", "Let me check.", "I'm on it."),
                              Phrase.STILL_WORKING: ("Still working on it.", "This takes a bit longer.", "I'm still on it.")},
                       max_play_ms=5_000, max_age_s=30 * 24 * 3600)

NETWORK = NetworkDesign(user_agent="NC Voice (Linux)", connect_timeout_s=10.0, read_timeout_s=30.0,
    upload_read_timeout_s=120.0, poll_interval_s=1.0, generation_timeout_s=600.0,
    login_poll_interval_s=2.0, login_timeout_s=1200.0, login_network_error_wait_s=10.0,
    retry_total=3, retry_connect=3, retry_read=2, retry_status=2, retry_backoff_factor=0.5,
    retry_status_forcelist=(502, 503, 504),
    retry_methods=("GET", "HEAD", "PROPFIND", "DELETE", "OPTIONS", "SEARCH"),
    retry_after_max_s=5.0,        # longest wait for a Retry-After header
    server_check_max_age_s=600.0,
    undelivered_answer_wait_s=120.0,  # "finished" without an answer: also normal during text to speech
    speech_timeout_s=30.0,            # F11: requesting the speech for an answer without audio
    revoke_timeout_s=5.0)             # logging out does not wait longer for the server

SPEECH_MAX_CHARS = 4000               # common speech services accept 4096 characters

RETENTION = RetentionDesign(retention_s=48 * 3600, cleanup_interval_s=30 * 60,
                            upload_name_prefix="nc-voice-",
                            auth_retry_s=4 * 3600)    # next clean-up after a 401

WAKE_WORD = WakeWordDesign(grammar=("hey next cloud", "[unk]"), phrase=("hey", "next", "cloud"),
    neighbour_words=("week", "year", ...),  # 21 words, see config.py
    check_after_chunks=(3, 5), check_window_ms=3_000, max_word_gap_ms=200,
    model_name="vosk-model-small-en-us-0.15",
    model=Download("https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip", sha256, size),
    engine={"cpython-312-x86_64-linux-gnu": (vosk, cffi, tqdm, srt),   # one Download each: url, sha256,
            ...},  # exact size in bytes (F18); Python 3.12, 3.13 and 3.14, each on x86_64 and aarch64
    vosk_version="0.3.45", sample_rate=16_000, chunk_ms=100, cooldown_ms=1500,
    mic_retry_s=(5, 15, 60))  # waits after microphone errors; the last one repeats

HOTKEY_DEFAULT = "<Super><Alt>space"
HOTKEY_ALTERNATIVE = "<Control><Super>space"
HOTKEY_NAME = "NC Voice: start or stop conversation"
HOTKEY_DCONF_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/nc-voice/"
# and the same four as MUTE_HOTKEY_*: <Super><Alt>m, <Control><Super>m, .../nc-voice-mute/ (F19)
MUTE_REPEAT_S = 1.0  # GNOME repeats a custom shortcut while the keys are held (F19)

REQUIRED_PARTS = (ServerPart.SPEECH_TO_TEXT, ServerPart.CHAT_MODEL, ServerPart.TEXT_TO_SPEECH,
                  ServerPart.CONTEXT_AGENT, ServerPart.CONTEXT_AGENT_AUDIO)

STAGES = {
    Stage.IDLE:       StageInfo("Ready", "Press the shortcut to start talking.", "io.github.funana777.NCVoice-symbolic", False),
    Stage.STARTING:   StageInfo("Starting", "One moment…", "network-transmit-receive-symbolic", False),
    Stage.LISTENING:  StageInfo("Listening", "Speak now. Press Esc to stop.", "audio-input-microphone-symbolic", True),
    Stage.MUTED:      StageInfo("Muted", "Unmute to go on talking. Press Esc to stop.", "io.github.funana777.NCVoice-muted-symbolic", False),
    Stage.THINKING:   StageInfo("Thinking", "Got it. The Assistant is working on it.", "content-loading-symbolic", False),
    Stage.SPEAKING:   StageInfo("Speaking", "Press Esc to stop.", "audio-speakers-symbolic", False),
    Stage.CONFIRMING: StageInfo("Confirm", "Press Enter to confirm or Esc to cancel.", "dialog-question-symbolic", False),
    Stage.ERROR:      StageInfo("Stopped", "", "dialog-error-symbolic", False),
}
# (icon name, SNI Status, tooltip)
TRAY = {
    TrayState.IDLE:      ("io.github.funana777.NCVoice-symbolic", "Active", "NC Voice"),
    TrayState.WAKE_WORD: ("io.github.funana777.NCVoice-wakeword-symbolic", "Active", "NC Voice – listening for “Hey Nextcloud” (on this device)"),
    TrayState.MIC_ON:    ("io.github.funana777.NCVoice-listening-symbolic", "NeedsAttention", "NC Voice – microphone on"),
    TrayState.BUSY:      ("io.github.funana777.NCVoice-symbolic", "Active", "NC Voice – conversation running"),
    TrayState.MUTED:     ("io.github.funana777.NCVoice-muted-symbolic", "Active", "NC Voice – microphone muted"),
}

MISSING_PART_MESSAGES = {
    ServerPart.SPEECH_TO_TEXT: "Speech to text is not set up on your server.",
    ServerPart.CHAT_MODEL: "The chat model is not set up on your server.",
    ServerPart.TEXT_TO_SPEECH: "Text to speech is not set up on your server.",
    ServerPart.CONTEXT_AGENT: "Context Agent is not set up on your server.",
    ServerPart.CONTEXT_AGENT_AUDIO: "Your Nextcloud server is too old for voice chat.",
}
ERROR_MESSAGES = {
    ErrorKind.NOT_LOGGED_IN: "Log in to your Nextcloud first.",
    ErrorKind.AUTH: "Your login is no longer valid. Please log in again.",
    ErrorKind.TLS: "The certificate of your server is not trusted.",
    ErrorKind.NETWORK: "Cannot reach your Nextcloud server.",
    ErrorKind.TIMEOUT: "The Assistant did not answer.",
    ErrorKind.ANSWER_LOST: "The answer could not be delivered. The Assistant may already have done what you asked. "
                           "Check in Nextcloud before you ask again.",
    ErrorKind.WRONG_ADDRESS: "No Nextcloud found at this address. Please check the server address.",
    ErrorKind.SERVER: "Your Nextcloud server reported an error.",
    ErrorKind.SERVER_BUSY: "The Assistant is still busy with an earlier request.",
    ErrorKind.TASK_FAILED: "The Assistant could not answer.",
    ErrorKind.MISSING_PARTS: "Your server is not ready for voice chat.",
    ErrorKind.ASSISTANT_DISABLED: "The Assistant is turned off for your account on your server.",
    ErrorKind.ASSISTANT_NOT_INSTALLED: "The Assistant app is not installed on your server.",
    ErrorKind.MIC_UNAVAILABLE: "Microphone not available.",
    ErrorKind.NOTHING_HEARD: (
        "I did not hear anything. Is the right microphone selected, and is it loud enough?"
    ),
    ErrorKind.KEYRING: "Could not use the keyring.",
    ErrorKind.PROTOCOL: "Unexpected answer from your server.",
    ErrorKind.LOGIN_EXPIRED: "The login took too long. Please try again.",
    ErrorKind.INTERNAL: "Something went wrong.",
}
TEXT_EMPTY_ANSWER = "The Assistant gave no answer."
TEXT_VOICE_MESSAGE = "(voice message)"          # shown when the transcript is unavailable
TEXT_CONFIRMED_ACTION = "You already confirmed the action. It may still be carried out."
TEXT_KEYRING_LOCKED = "Your keyring is locked. Unlock it to use NC Voice."
CONFIRM_PROMPT = "The Assistant wants to: {actions}. Confirm?"   # actions joined with "; "
CONFIRM_ACTION_FALLBACK = "do an action"         # if an action has an empty name
```

Functions (also in `config.py`):

```python
def user_config_dir() -> Path: """$XDG_CONFIG_HOME or ~/.config, + /nc-voice (not created)."""
def user_state_dir() -> Path:  """$XDG_STATE_HOME or ~/.local/state, + /nc-voice."""
def user_cache_dir() -> Path:  """$XDG_CACHE_HOME or ~/.cache, + /nc-voice."""
def user_data_dir() -> Path:   """$XDG_DATA_HOME or ~/.local/share, + /nc-voice."""
def settings_path() -> Path:   """user_config_dir()/settings.json"""
def ledger_path() -> Path:     """user_state_dir()/ledger.json"""
def recordings_dir() -> Path:  """user_cache_dir()/recordings  (created 0700 on first call)"""
def answers_dir() -> Path:     """user_cache_dir()/answers     (created 0700 on first call)"""
def phrases_dir() -> Path:     """user_cache_dir()/phrases     (not created)"""
def models_dir() -> Path:      """user_data_dir()/models       (not created)"""
def engine_dir() -> Path:      """user_data_dir()/engine       (not created)"""
def venv_dir() -> Path:        """user_data_dir()/venv  (the launcher and install-wakeword.sh use the same path)"""
def data_dir() -> Path | None:
    """Return $NC_VOICE_DATA_DIR if set and existing, else <repo>/data if
    Path(__file__).parents[2]/'data' exists, else /usr/share/nc-voice if it exists, else None."""
def session_title(now: float | None = None) -> str | None:
    """time.strftime(CONVERSATION.session_title_format, localtime(now)), or None if the format is None."""
def missing_parts_message(parts: tuple[ServerPart, ...]) -> str:
    """Join MISSING_PART_MESSAGES of each part with a space, in REQUIRED_PARTS order."""
def make_app_error(exc: BaseException) -> AppError:
    """Map any exception to an AppError:
    MissingPartsError -> kind MISSING_PARTS, message missing_parts_message(exc.missing), missing=exc.missing
    TaskFailedError   -> message exc.user_message or ERROR_MESSAGES[TASK_FAILED]
    other NCError     -> ERROR_MESSAGES[exc.kind], detail=exc.detail
    anything else     -> INTERNAL, detail=repr(exc) (must not contain secrets)."""
def ensure_private_dir(path: Path) -> Path: """Create the directory with mode 0700 if it is missing."""
def ensure_private_dirs(path: Path) -> Path: """The same, and a missing parent is private too."""
def write_private_file(path: Path, content: str | bytes) -> None: """Atomic replace, mode 0600 (settings, ledger, phrases)."""
def user_agent() -> str: """NETWORK.user_agent (the version is NOT appended: the UA is the app password's name)."""
```

The "XDG" functions read environment variables (same rules as GLib), so
`conftest.xdg_dirs` isolates tests and no gi is needed.

### 4.2 `settings.py` (WP1)

```python
class SettingsStore:
    def __init__(self, path: Path | None = None) -> None: """Default: config.settings_path()."""
    def load(self) -> Settings:
        """Read JSON. Missing or corrupt file -> Settings() (log a warning on corrupt input).
        Unknown keys are ignored. JSON keys: server, loginName, userId, caFile, wakeWordEnabled,
        sayPhrases (missing in files of version 0.1.0: true)."""
    def save(self, settings: Settings) -> None:
        """Atomic (tempfile in the same dir + os.replace), mode 0600, dir created 0700.
        Asserts that no key named appPassword/app_password is ever written."""
    def update(self, **changes: object) -> Settings:
        """load(), dataclasses.replace(**changes), save(), return the new value. Thread-safe (lock)."""
    def clear_account(self) -> Settings:
        """Set server/login_name/user_id to None; keep the other settings."""
```

### 4.3 `worker.py` (WP1)

```python
class Worker:  # implements types.TaskRunner
    def __init__(self, max_workers: int = 4) -> None
    def submit(self, fn: Callable[[], T], on_done: Callable[[T], None],
               on_error: Callable[[BaseException], None]) -> None:
        """Run fn in the pool; call on_done/on_error on the main loop via GLib.idle_add
        (the idle callback returns False). Exceptions raised by callbacks are logged, never swallowed silently."""
    def post(self, fn: Callable[[], None]) -> None:
        """Run fn on the main loop. From a job: before on_done/on_error of that job."""
    def shutdown(self) -> None: """executor.shutdown(wait=False, cancel_futures=True)."""

class GLibScheduler:  # implements types.Scheduler
    def call_later(self, ms: int, fn: Callable[[], None]) -> int: """GLib.timeout_add; fires once."""
    def cancel(self, handle: int) -> None: """GLib.source_remove if still pending; unknown handles are ignored."""
    def call_every(self, seconds: int, fn: Callable[[], None]) -> int: """GLib.timeout_add_seconds, repeating."""

def run_on_main(fn: Callable[..., None], *args: object) -> None:
    """GLib.idle_add wrapper for one-shot callbacks from other threads."""
```

### 4.4 `conversation.py` (WP1): pure state machine

No gi, no I/O, no clock. Implements section 5 exactly.

```python
class Conversation:
    def __init__(self, design: ConversationDesign = config.CONVERSATION) -> None
    @property
    def state(self) -> ConvState
    @property
    def session_id(self) -> int | None
    @property
    def token(self) -> int: """Current operation token (starts at 0)."""
    @property
    def active(self) -> bool: """state != IDLE."""
    def handle(self, event: Event) -> list[Effect]:
        """Apply one event; return effects in the order they must run. Never raises
        for valid events; ignores (returns []) events not expected in the current state
        or carrying a stale token."""

def confirmation_prompt(actions: Sequence[PendingAction]) -> str:
    """config.CONFIRM_PROMPT.format(actions="; ".join(a.name.strip() or CONFIRM_ACTION_FALLBACK ...))"""
```

### 4.5 `controller.py` (WP1): runs effects, owns temp files

No Gtk. All collaborators are injected, so tests use `tests/fakes.py`.

```python
class Controller:
    def __init__(self, *, audio: AudioBackend, runner: TaskRunner, scheduler: Scheduler,
                 ledger: Ledger, machine: Conversation | None = None,
                 recordings_dir: Path | None = None, answers_dir: Path | None = None,
                 network: NetworkDesign = config.NETWORK, recording_format: AudioFormat = config.RECORDING_FORMAT,
                 clock: Callable[[], float] = time.time,
                 earcons: EarconDesign = config.EARCONS,
                 listening_cue: Callable[[], bool] = lambda: False,
                 phrases: PhraseSource | None = None,   # None: always the soft sound
                 max_phrase_ms: int = config.PHRASES.max_play_ms) -> None
        # listening_cue: with a screen reader, Earcon.LISTENING plays before the microphone
        # opens, because a spoken "Listening" would be recorded (F9 applies to it too).
        # After the wake word, Earcon.AWAKE plays there instead, once (F20)
    def add_observer(self, observer: ConversationObserver) -> None
    def set_backend(self, backend: AssistantBackend | None, *, server: str | None = None,
                    user_id: str | None = None) -> None:
        """Called after login/logout; the only way to set the backend. Drops the cached
        ServerCheck. server/user_id are stored in ledger entries, so a backend without them
        is refused (ValueError). A running conversation, or a phrase that outlasts it, is stopped first
        (StopSource.LOGOUT) if the backend becomes None or the account changes."""
    def handle(self, event: Event) -> None:
        """MAIN THREAD. Queue the event; if not already dispatching, loop: pop, run
        machine.handle(), execute the effects in order. Re-entrant calls (e.g. a synchronous
        mic error inside start_recording) are queued, not nested."""
    @property
    def state(self) -> ConvState
    @property
    def active(self) -> bool
    def set_muted(self, muted: bool) -> None:
        """Close the microphone before this returns, and keep it closed until unmuted (F19)."""
    def invalidate_server_check(self) -> None
    @property
    def quiet(self) -> bool: """No earcon and no phrase is playing."""
    def when_quiet(self, fn: Callable[[], None]) -> None:
        """Run fn now, or when the last playing sound has finished (F9, for the wake word)."""
    def shutdown(self) -> None:
        """Stop(QUIT), audio.shutdown(), then delete all local audio, also of jobs that still run."""
```

Effect execution (binding):

| Effect | Controller action |
|---|---|
| `ConversationStarted(src)` | `observer.conversation_started(src)` for all (app.py pauses the wake word **synchronously** here and presents the window). |
| `SetStage(s, sd)` | `observer.stage_changed(s, sd)`. Exception: `LISTENING` is announced by `StartRecording`, at the moment the microphone really opens. While muted, `StartRecording` announces `MUTED` instead and waits (F19). |
| `PrepareConversation(tok)` | `runner.submit(self._prepare, ok -> handle(PrepareDone(tok, sid)), err -> handle(PrepareFailed(tok, config.make_app_error(err))))`. `_prepare` (worker thread): backend is None -> raise `NotLoggedInError`. Stopped already -> `OperationCancelled` (also after the check). Reuse the cached `ServerCheck` if younger than `network.server_check_max_age_s` and `ok`; otherwise call `backend.check_server()` and cache it under a lock. If `not assistant_enabled`, raise `AssistantDisabledError`. If `missing`, raise `MissingPartsError(missing)`. Return `backend.create_session(config.session_title())`. |
| `StartRecording(tok)` | Wait until no phrase and no earcon plays (its length plus `EARCON_SETTLE_MS`, F9) and the previous recorder has reported `on_done`. After the wake word play `AWAKE` first (once, F20), else with `listening_cue()` play `LISTENING`, and wait for its end. Then `observer.stage_changed(LISTENING, False)`; `config.ensure_private_dirs(recordings_dir)` (a cleaning tool may have removed the cache); `path = recordings_dir / f"{uuid4().hex}.{ext}"`; `audio.start_recording(path, lambda: handle(SpeechStarted(tok)), lambda r, p: handle(RecordingFinished(tok, r, p)))`. |
| `CancelRecording()` | `audio.cancel_recording()`. |
| `SubmitTurn(tok, sid, path)` | `self._cancel = threading.Event()`; `runner.submit(lambda: backend.run_voice_turn(sid, path, answers_dir, cancel, self._on_uploaded, on_answer), ...)`. `on_answer(transcript, text)` posts `handle(AnswerReceived(tok, transcript, text))`. Both callbacks first `path.unlink(missing_ok=True)` (the recording is never kept locally), then `handle(TurnDone(tok, r))` / `handle(TurnFailed(tok, make_app_error(e)))`. `OperationCancelled` is delivered as `TurnFailed` too (the token is already stale, so it is ignored). |
| `SubmitConfirmation(tok, sid, c)` | Same, with `backend.run_confirmation_turn(sid, c, answers_dir, cancel, on_answer)`. |
| `_on_uploaded(uf)` (worker thread) | Delete the local recording (the answer can take minutes), then `ledger.add(LedgerEntry(LedgerKind.INPUT, uf.file_id, uf.file_path, uf.uploaded_at, server, user_id))`. |
| `PlayAnswer(tok, p)` | `audio.play_file(p, lambda r: (p.unlink(missing_ok=True), handle(PlaybackFinished(tok, r))))`. |
| After `TurnDone` was handled | If `result.answer_audio_path` is set and the returned effects contain no `PlayAnswer` with that path (stale token, or the conversation was stopped), unlink it now. |
| `StopPlayback()` | Forget the phrase and a sound that waits for it (delete a waiting answer), then `audio.stop_playback()`. |
| `SayPhrase(p)` | `phrases.pick(p)` gives a local file: `audio.play_file`, with a time limit of `max_phrase_ms`. While it plays, `PlayAnswer` and `PlayEarcon` wait (only the newest; `HideConfirmation` drops it). At its end the waiting sound starts, and the microphone follows as in F9. No file: `PlayEarcon(GOT_IT)` for `GOT_IT`, nothing for `STILL_WORKING`. A file that fails is discarded (F16), and the same rule applies if nothing waits (F15). |
| `CancelNetwork()` | `self._cancel.set()` if a job is running. |
| `PlayEarcon(e)` | `audio.play_earcon(e)`. |
| `ShowUserText` / `ShowAssistantText` / `ShowConfirmation` / `HideConfirmation` / `ShowError` | The matching observer method. |
| `StartTimer(kind, ms, tok)` | `scheduler.call_later(ms, lambda: handle(TimerFired(kind, tok)))`; store the handle per kind. |
| `CancelTimer(kind)` | `scheduler.cancel(handle)`. |
| `ConversationEnded(reason, err)` | Cancel all timers. Delete files in `recordings_dir` and `answers_dir` that no running operation uses. Then `observer.conversation_ended(reason, err)` (app.py resumes the wake word). If `err.kind == AUTH`, call `invalidate_server_check()`. |

At construction, the controller deletes every leftover file in `recordings_dir` and
`answers_dir` (a crash may have left some).

### 4.6 `cleanup.py` (WP1): ledger and 48 h deletion

```python
class Ledger:
    """JSON at config.ledger_path(): {"version": 1, "entries": [ {kind, fileId, filePath,
    createdAt, server, userId}, ... ]}. Atomic writes, mode 0600, dir 0700. Thread-safe:
    one threading.Lock around every read-modify-write; NO lock is held during network calls.
    A corrupt file is renamed to ledger.json.corrupt-<ts> and treated as empty (log a warning)."""
    def __init__(self, path: Path | None = None) -> None
    def add(self, entry: LedgerEntry) -> None
    def entries(self) -> list[LedgerEntry]
    def remove(self, file_ids: Iterable[int], server: str, user_id: str) -> None
    def update_path(self, file_id: int, server: str, user_id: str, new_path: str) -> None
    def update_created_at(self, file_id: int, server: str, user_id: str, created_at: float) -> None

def run_cleanup(ledger: Ledger, store: FileStore, *, server: str, user_id: str,
                now: float, retention: RetentionDesign = config.RETENTION,
                scan_folder: bool = False) -> CleanupReport:
    """BLOCKING (worker thread). Steps:
    1. For each ledger entry with this server+user_id and createdAt <= now - retention_s:
       store.delete_node_path(entry.file_path) -> DELETED/GONE.
       On GONE: try store.find_node(entry.file_id) (the user may have moved it). Delete it there
       only if it is a file and its name has the same "nc-voice-<32 hex>" as the entry: after a
       restored backup the server gives old ids to other files. Else forget the entry and delete
       nothing. ledger.update_path() before deleting.
       An entry with created_at > now (the clock was ahead) gets created_at = now.
       Remove the entry on DELETED or GONE. NetworkError/ServerError: keep it (kept_for_retry).
       AuthError: stop at once, set aborted_auth=True, return.
       Entries of other accounts are left untouched.
    2. If scan_folder: folder = store.assistant_folder_path(); for f in store.list_folder(folder):
       delete if not f.is_dir and basename matches ORPHAN_RE and f.last_modified <= now - retention_s
       (orphans_deleted). ORPHAN_RE = r"^\\d{4}-\\d{2}-\\d{2}_\\d{2}\\.\\d{2}\\.\\d{2} " +
       re.escape(retention.upload_name_prefix) + r"[0-9a-f]{32}\\.(wav|ogg|webm)$"
       (server naming: contract §2). Errors in this step are logged and ignored, except AuthError.
    Re-reads the ledger before every write (entries added concurrently are not lost)."""

class CleanupService:
    def __init__(self, ledger: Ledger, runner: TaskRunner, scheduler: Scheduler,
                 retention: RetentionDesign = config.RETENTION, clock: Callable[[], float] = time.time) -> None
    def start(self, store: FileStore, server: str, user_id: str,
              on_auth_error: Callable[[], None] | None = None) -> None:
        """Run now and then every retention.cleanup_interval_s, always with scan_folder=True.
        Never runs two jobs at once (skip a tick while one is running). After a 401: call
        on_auth_error once and run only every auth_retry_s, until a run works again."""
    def stop(self) -> None
    def run_now(self) -> None
```

### 4.6a `phrases.py`: spoken phrases (F14 to F16)

```python
class PhraseCache:  # implements types.PhraseSource; main thread, its network work goes to the TaskRunner
    def __init__(self, runner: TaskRunner, *, design: PhraseDesign = config.PHRASES,
                 clock: Callable[[], float] = time.time) -> None
    def start(self, source: SpeechMaker, server: str, user_id: str) -> None:
        """Use the phrases of this account. One background job deletes files that do not belong to
        it, then fetches missing and old phrases, one after the other."""
    def stop(self) -> None: """No phrases from now on; the files stay (quit)."""
    def forget(self) -> None: """stop() and delete all files (logout, switch off)."""
    def pick(self, phrase: Phrase) -> Path | None: """File to play now. Never asks the server."""
    def discard(self, path: Path, *, keep: bool = False) -> None:
        """Delete a file that could not be played. keep: only mark it as old, so that it is used
        until the next start replaces it."""
```

### 4.7 `api.py` (WP2): Nextcloud client

No gi. Everything blocks. Implements `AssistantBackend` and `FileStore`.

```python
def normalise_server(url: str) -> str:
    """Strip spaces; add 'https://' if there is no scheme; drop a trailing '/', '/index.php',
    or '/index.php/login/v2...' suffix; keep a sub-path (e.g. https://host/nextcloud)."""

def make_http_session(design: NetworkDesign = config.NETWORK) -> requests.Session:
    """Session with User-Agent, HTTPAdapter(max_retries=urllib3 Retry(total, connect, read,
    status, other=0, backoff_factor, status_forcelist, allowed_methods=retry_methods,
    respect_retry_after_header=True, raise_on_status=False)) mounted for http:// and https://.
    Retry-After is cut to design.retry_after_max_s, because that wait cannot be cancelled."""

def request(session: requests.Session, method: str, url: str, *, verify: bool | str,
            auth: tuple[str, str] | None = None, timeout: tuple[float, float] | None = None,
            ocs: bool = True, follow_redirects: bool = True, **kw) -> requests.Response:
    """The one place that performs HTTP. ALWAYS passes verify= explicitly (REQUESTS_CA_BUNDLE /
    CURL_CA_BUNDLE would otherwise override Session.verify; bug found in account research).
    Adds 'OCS-APIRequest: true' and 'Accept: application/json' when ocs=True.
    Redirects are followed only for GET/HEAD within the same origin (follow_redirects=False:
    never), so neither the app password nor a body reaches another host.
    Maps: requests.exceptions.SSLError -> TLSError, but NetworkError if the connection was only
    lost during the handshake (EOF, reset, timeout); ConnectionError/Timeout -> NetworkError;
    status 401 -> AuthError; a redirect that is not followed -> ServerError. Other statuses are
    returned to the caller."""

class NCClient:  # AssistantBackend + FileStore
    def __init__(self, creds: Credentials, *, ca_file: str | None = None,
                 design: NetworkDesign = config.NETWORK) -> None:
        """verify = ca_file or True. One requests.Session per thread (threading.local) for reads.
        Every PUT and POST uses a new connection: they cannot be repeated safely, and a kept
        connection may have died unnoticed (another network, resume from suspend)."""
    # --- core ---
    def get_capabilities(self) -> dict: """GET /ocs/v2.php/cloud/capabilities?format=json -> ocs.data.capabilities"""
    def get_task_type_ids(self) -> frozenset[str]: """GET /ocs/v2.php/taskprocessing/tasktypes -> keys of ocs.data.types"""
    def check_server(self) -> ServerCheck:
        """'assistant' absent (app not installed) -> AssistantNotInstalledError (F6).
        assistant_enabled = caps['assistant'].get('enabled') is not False
        (enabled=false = not enabled for this user's
        groups, or switched off by admin/user, lib/Capabilities.php:66-76. The chat controllers do not
        check that switch themselves (grep: no 'assistant_enabled' in lib/Controller/ except the
        config setter), but v1 respects it as contract §7.1 says). missing = [p for p in
        config.REQUIRED_PARTS if p.value not in ids]. Does not raise for missing parts."""
    # --- chat (raw JSON responses, contract §0.2) ---
    def create_session(self, title: str | None) -> int:
        """PUT /ocs/v2.php/apps/assistant/chat/new_session json {"title": title} or {} -> session.id"""
    def add_voice_message(self, session_id: int, file_id: int) -> int:
        """PUT chat/new_message json {"sessionId", "role":"human", "content":"",
        "attachments":[{"type":"Audio","file_id":file_id}], "firstHumanMessage": false}
        (no timestamp: server clock, contract §3) -> message id"""
    def add_confirmation_message(self, session_id: int) -> int:
        """PUT chat/new_message json {"sessionId","role":"human","content":"","attachments":null,
        "firstHumanMessage":false} -> message id (contract §5.2 step 1)"""
    def generate(self, session_id: int, agency_confirm: int | None = None) -> int:
        """GET chat/generate?sessionId=..[&agencyConfirm=1] -> taskId.
        NEVER retried (no urllib3 Retry for this call, although it is a GET): it schedules a
        task, so a retry after a lost answer gives session_already_thinking or a second
        generation (contract §4.1). Use a separate session/adapter with max_retries=0.
        400 session_already_thinking -> ServerBusyError; other 400/404/5xx -> ServerError(code=error)."""
    def check_generation(self, task_id: int, session_id: int) -> ChatMessage | int:
        """GET chat/check_generation, without urllib3 retries (wait_for_generation repeats it
        and stays cancellable). 417 -> task_status (keep waiting; 0 if unknown). 200 -> ChatMessage
        with pending_actions parsed from sessionAgencyPendingActions (null -> None, list -> tuple).
        400 task_failed_or_canceled -> TaskFailedError(user_message=userFacingErrorMessage,
        task_status=...). Other 400/404 -> ServerError(code=error)."""
    def wait_for_generation(self, task_id: int, session_id: int, cancel: CancelToken) -> ChatMessage:
        """Poll check_generation, then cancel.wait(poll_interval_s), until a message arrives.
        OperationCancelled when cancel is set; GenerationTimeout after generation_timeout_s.
        Network errors and 429/502/503/504 during polling: retry until the timeout (log at INFO).
        AnswerLostError when a poll gets task_status 3 undelivered_answer_wait_s after the first
        one: the server says 3 for ever if its text to speech fails (runTtsTask throws, so the
        listener stores nothing). A failed poll never raises it: the answer may be there by now."""
    def get_message(self, session_id: int, message_id: int) -> ChatMessage:
        """GET chat/sessions/{sid}/messages/{mid} (contract §4.4)"""
    def get_pending_actions(self, session_id: int) -> tuple[PendingAction, ...]:
        """GET chat/check_session?sessionId=.. -> sessionAgencyPendingActions (null or [] -> ()).
        The authoritative value after a turn: the check_generation 200 body can carry the
        previous value (listener race, contract §4.3)."""
    # --- api/v1 (OCS envelope) ---
    def upload_input_file(self, data: bytes, filename: str, mime: str) -> UploadedFile:
        """POST api/v1/input-file multipart: files={'data': (filename, data, mime)},
        data={'filename': filename}; timeout (connect, upload_read_timeout_s); never retried.
        -> ocs.data.fileId / filePath. 400 -> ServerError(detail=ocs.data)."""
    def download_output_file(self, task_id: int, file_id: int) -> tuple[bytes, str]:
        """GET api/v1/task/{task_id}/output-file/{file_id}/download -> (bytes, content-type
        without parameters, lower-case). 404 -> ServerError."""
    def assistant_folder_path(self) -> str: """GET api/v1/assistant-folder-path -> ocs.data.path"""
    # --- core text to speech (OCS envelope, contract §6.1) ---
    def schedule_speech(self, text: str, time_left: float | None = None) -> int:
        """POST taskprocessing/schedule -> task id. Sent exactly once, like generate."""
    def check_speech(self, task_id: int, time_left: float | None = None) -> int | None:
        """GET taskprocessing/task/{id} -> file id of the speech; None = not finished.
        Failed or cancelled -> TaskFailedError."""
    def download_task_file(self, task_id: int, file_id: int, time_left=None) -> tuple[bytes, str]:
        """GET taskprocessing/tasks/{task_id}/file/{file_id} -> (bytes, content type)"""
    def make_speech(self, text: str, cancel: CancelToken) -> tuple[bytes, str]:
        """The three calls above. Network errors and 429/502/503/504 are waited out, but never for
        the schedule call. GenerationTimeout after speech_timeout_s; no single request
        gets a longer timeout than the time that is left."""
    # --- composite turns (AssistantBackend) ---
    def run_voice_turn(self, session_id, audio_path, answer_dir, cancel, on_uploaded, on_answer=None) -> TurnResult
    def run_confirmation_turn(self, session_id, confirm, answer_dir, cancel, on_answer=None) -> TurnResult
    # --- WebDAV (FileStore) ---
    def dav_url(self, file_path: str) -> str:
        """'/<uid>/files/a b/c&d.wav' -> '{server}/remote.php/dav/files/<quote(uid)>/a%20b/c%26d.wav'
        (every segment quote(seg, safe='')). ProtocolError if the prefix is not '/<self.user_id>/files/'."""
    def delete_node_path(self, file_path: str) -> DeleteOutcome: """DELETE; 200/204 DELETED, 404 GONE."""
    def find_node(self, file_id: int) -> RemoteFile | None:
        """SEARCH {server}/remote.php/dav/ basicsearch where d:eq oc:fileid (scope /files/<uid>, depth infinity)."""
    def list_folder(self, folder_path: str) -> list[RemoteFile]:
        """PROPFIND Depth: 1 with d:getlastmodified, d:resourcetype, oc:fileid; hrefs URL-decoded and
        converted back to node paths; the folder itself is excluded, and so are entries without a
        valid date (cleanup must never take them for old)."""
```

`run_voice_turn` (binding order; check `cancel` before each numbered step and raise
`OperationCancelled`):

1. `data = audio_path.read_bytes()`; `ext, mime = config.AUDIO_FORMAT_FILES[fmt]`, where
   `fmt` comes from the file suffix. `filename = f"{RETENTION.upload_name_prefix}{uuid4().hex}.{ext}"`.
   Call `upload_input_file`, then **immediately** `on_uploaded(uploaded)`.
2. `H = add_voice_message(S, uploaded.file_id)`.
3. `T = generate(S)`.
4. `M = wait_for_generation(T, S, cancel)`.
5. Transcript: `get_message(S, H).content.strip() or None`. Any `NCError` except
   `AuthError` gives `None`, with a warning in the log. If `M` has text, now call
   `on_answer(transcript, text)`: the steps below can take much longer.
6. Audio: take the first attachment with `type == "Audio"`.
   `task = a.ocp_task_id or M.ocp_task_id`, then `download_output_file(task, a.file_id)`.
   A failed download is non-fatal (`None`, logged), except `AuthError`.
7. Pending actions: `actions = get_pending_actions(S)` (after step 5, so the listener has
   finished saving the session; contract §4.3). Do **not** use `M.pending_actions`. Any
   `NCError` except `AuthError` falls back to `M.pending_actions or ()`, with a warning.
8. No audio, no actions, and text (F11): `make_speech(speakable(M.content), cancel)`. Any
   `NCError` except `AuthError` and `OperationCancelled` leaves the text alone, with a warning.
9. If `cancel` is set now, raise `OperationCancelled`. Otherwise write the audio to
   `answer_dir / f"{uuid4().hex}.{config.ANSWER_MIME_EXT.get(ct, 'bin')}"`
   (opened with `os.open(..., O_CREAT|O_EXCL|O_WRONLY, 0o600)`). A missing folder is
   created. A file that cannot be written is non-fatal, and no new speech is requested for it.
10. Return `TurnResult(T, H, M.id, transcript, M.content.strip(), path, ct, actions)`.

`run_confirmation_turn`: `H = add_confirmation_message(S)`, then
`T = generate(S, agency_confirm=1 if confirm else 0)`, then steps 4 and 6 to 10, with
`on_answer(None, text)` before step 6. The transcript is `None`. In the attachment, `ocp_task_id` is the TTS task id (contract §5.2),
which is why step 6 prefers `a.ocp_task_id`. A text-only answer is normal here, because
the multimodal agent has no TTS step (contract §5.2); step 8 makes it audible.

Parsing rules: chat routes return **raw JSON**, `api/v1` routes return the **OCS envelope**
(contract §0.2). `sources` is a string; ignore it. Attachments use `file_id` on the wire
(contract §3). Non-JSON or missing keys raise `ProtocolError`.

### 4.8 `account.py` (WP2): login, keyring, logout

```python
def login_start(server: str, *, verify: bool | str = True) -> LoginStart:
    """POST {normalise_server(server)}/index.php/login/v2, anonymous, UA = config.user_agent()
    (= the app password name shown in Settings → Security). 200 -> poll.token, poll.endpoint, login.
    No Nextcloud there (4xx, not JSON, redirect to another page): try the parent folders up to the
    root, because people paste the address of any page. WrongAddressError if all fail."""
def login_poll(start: LoginStart, cancel: CancelToken, *, verify: bool | str = True,
               design: NetworkDesign = config.NETWORK) -> LoginResult:
    """POST start.poll_endpoint form token=<poll_token> every login_poll_interval_s.
    404 -> keep polling. 200 -> LoginResult (returned only once by the server). Network error ->
    cancel.wait(login_network_error_wait_s), keep polling. LoginExpiredError after login_timeout_s;
    LoginCancelledError when cancel is set (react within 1 s)."""
def fetch_user_id(server: str, login_name: str, app_password: str, *, verify: bool | str = True) -> str:
    """GET {server}/ocs/v2.php/cloud/user?format=json (OCS headers, Basic auth) -> ocs.data.id."""
def revoke_app_password(creds: Credentials, *, verify: bool | str = True) -> bool:
    """DELETE {server}/ocs/v2.php/core/apppassword. 200 -> True; 401/403/network errors -> False
    (logged). Never raises. One try, at most revoke_timeout_s."""

class Keyring:
    """libsecret, schema config.KEYRING_SCHEMA, attributes {"server": server, "loginName": login}.
    MAIN THREAD, async API only. Never falls back to plain text."""
    def store(self, server: str, login_name: str, app_password: str,
              on_done: Callable[[AppError | None], None]) -> None
    def lookup(self, server: str, login_name: str,
               on_done: Callable[[str | None, AppError | None], None]) -> None
        # An entry that is still locked (the user closed the unlock prompt) is an error
        # (TEXT_KEYRING_LOCKED), not a missing account.
    def clear(self, server: str, login_name: str, on_done: Callable[[AppError | None], None]) -> None

class LoginHandle:
    def cancel(self) -> None

class AccountManager:
    """MAIN THREAD API; network goes through the injected TaskRunner."""
    def __init__(self, settings: SettingsStore, keyring: Keyring, runner: TaskRunner) -> None
    def load(self, on_done: Callable[[Credentials | None, AppError | None], None]) -> None:
        """settings.has_account? keyring.lookup -> Credentials, or (None, None) if there is no entry.
        A keyring error gives (None, AppError(KEYRING))."""
    def begin_login(self, server_url: str, on_open_url: Callable[[str], None],
                    on_done: Callable[[Credentials | None, AppError | None], None]) -> LoginHandle:
        """worker: login_start -> main: on_open_url(login_url) -> worker: login_poll, fetch_user_id
        -> main: keyring.store -> settings.update(server, login_name, user_id) -> on_done(creds, None).
        Uses Settings.ca_file for verify. Cancel -> on_done(None, None) at once, inside cancel().
        An app password that was issued but not saved is revoked. A login, poll or server address
        that steps down from https to http is refused (ProtocolError)."""
    def logout(self, creds: Credentials, on_done: Callable[[], None]) -> None:
        """settings.clear_account() at once; worker: revoke_app_password (best effort, nobody waits
        for it); keyring.clear (errors logged) -> on_done(). Always ends logged out (Login Flow docs: still remove
        the account on non-200)."""
    def when_idle(self, fn: Callable[[], None]) -> None:
        """Run fn now, or when no password is being removed from the keyring any more (quit)."""
    def verify(self) -> bool | str: """settings.ca_file or True"""
```

### 4.9 `audio.py` (WP3): recorder, VAD, player, earcons

Based on the audio research module `ncv_audio.py`, which passed all tests. Module level:
`gi.require_version("Gst","1.0")`, then `Gst.init(None)` (idempotent).

```python
class LevelVad:
    """Pure VAD (no Gst use). The first calibration_ms measure the room (median). Onset
    max(start_db, floor+margin), keep max(keep_db, floor+margin/2); -inf -> -120.
    - Levels that vary a lot during the calibration are a user who talks at once, not the room:
      they count as speech, and the lowest normal thresholds apply. One click is ignored.
    - A level voice during the calibration looks like a noisy room. When the real, much quieter room shows,
      what was heard since the start counts as speech (F22), unless it was steady or over with the calibration.
    - The floor follows the room down. A steady sound speech_above_noise_db below the speech counts
      as silence. A sound that is steady for steady_noise_ms is noise and is never submitted.
    - Short dips between syllables do not reset min_speech_ms."""
    def __init__(self, design: VoiceDesign = config.VOICE) -> None
    def feed(self, t_ms: float, rms_db: float) -> VadEvent | None
    noise_floor: float | None
    def onset_threshold(self) -> float
    def keep_threshold(self) -> float

def mic_source_description() -> str:
    """pulsesrc client-name="NC Voice" stream-properties="props,media.role=(string)phone,
    application.name=(string)\\"NC Voice\\"" if pulsesrc exists, else "autoaudiosrc"."""

ENCODER_FRAGMENTS: dict[AudioFormat, str]  # WAV: "wavenc"; OGG_OPUS: "opusenc bitrate={br} audio-type=voice ! oggmux"; WEBM_OPUS: "... ! webmmux"

class Recorder:
    """One utterance = one pipeline: {src} ! queue ! audioconvert ! audioresample !
    audio/x-raw,format=S16LE,rate={rate},channels=1 ! level interval=.. post-messages=true !
    {encoder} ! filesink location=..  The VAD uses running-time+duration of level messages.
    A terminal VAD event -> send EOS -> on the EOS message: remove_signal_watch, set_state(NULL)
    (mic released), drop the pipeline, then on_done. Forced close after 2 s without EOS (the WAV
    header is repaired), and ERROR after 5 s without any audio from the microphone."""
    def __init__(self, path: Path, *, fmt: AudioFormat = config.RECORDING_FORMAT,
                 design: VoiceDesign = config.VOICE, source_desc: str | None = None,
                 on_speech_started: Callable[[], None] | None = None,
                 on_done: Callable[[RecordResult, Path | None], None] | None = None) -> None
    def start(self) -> None:   """set_state failure -> on_done(ERROR, None) synchronously."""
    def stop(self) -> None:    """-> on_done(CANCELLED, None) once the mic is closed; the file is deleted."""
    @property
    def active(self) -> bool

class Player:
    """playbin uri=file://..., flags=0x2 (audio only); audio_sink default autoaudiosink."""
    def __init__(self, path: Path, on_done: Callable[[PlaybackResult], None],
                 audio_sink: "Gst.Element | None" = None) -> None
    def play(self) -> None
    def stop(self) -> None   # -> on_done(STOPPED) synchronously
    # ERROR: the file (missing, damaged, less than MIN_SOUND_MS of sound). OUTPUT_ERROR: the sound output.

def synth_earcon(spec: EarconSpec, design: EarconDesign = config.EARCONS) -> bytes:
    """S16LE mono PCM at design.sample_rate: per note sine + second_harmonic*2nd harmonic,
    attack_ms linear attack, exp(-4 t/n) decay, peak volume_dbfs; frequency 0 -> silence;
    the pitch of each note glides to spec.glide times its start;
    tail_ms silence at the end."""

class GstAudioBackend:  # implements types.AudioBackend
    def __init__(self, *, voice: VoiceDesign = config.VOICE, fmt: AudioFormat = config.RECORDING_FORMAT,
                 earcons: EarconDesign = config.EARCONS, mic_source_desc: str | None = None,
                 audio_sink_factory: Callable[[], "Gst.Element"] | None = None,
                 earcon_sink_desc: str = "autoaudiosink") -> None
```

Contract of `GstAudioBackend` (tests check it):

- Only one recorder or one player exists at a time. `start_recording` while recording
  raises `RuntimeError`.
- VAD to `RecordResult`: SPEECH_ENDED → SPEECH_ENDED with the path; MAX_LENGTH →
  MAX_LENGTH with the path; NO_SPEECH → NO_SPEECH with `None` (the file is deleted);
  pipeline error, or a source that ends before any speech → ERROR with `None`;
  `cancel_recording` closes the mic before it returns, and CANCELLED with `None` follows from
  the main loop.
- A recording requested while an earcon plays starts when the earcon has ended. An earcon
  requested while the mic is open is skipped (F9).
- `on_done` fires exactly once per start, on the main thread, after the mic has reached
  state NULL.
- Earcons use `appsrc ... ! audioconvert ! audioresample ! {earcon_sink_desc}` with a single
  `emit("push-buffer")` and then `emit("end-of-stream")`. A reference to each earcon
  pipeline is kept until EOS or ERROR. Synthesised PCM is cached per `Earcon`.
- `audio_sink_factory` / `mic_source_desc` / `earcon_sink_desc` let tests use
  `audiotestsrc`, `fakesink sync=true`, `filesink`.

### 4.10 `wakeword.py` (WP3): optional, on-device "Hey Nextcloud"

`vosk` is imported **only inside functions** (`vosk_engine.load`). The rest
of the app must work without vosk installed. Nothing leaves the device and no audio is
written to disk.

```python
def vosk_available() -> bool: """find_spec('vosk') is not None: a vosk that is not ours, e.g. in the venv"""
def engine_path() -> Path:    """config.engine_dir()/vosk_engine.abi()"""
def engine_installed() -> bool: """engine_path()/vosk/__init__.py exists."""
def model_path(design: WakeWordDesign = config.WAKE_WORD) -> Path: """config.models_dir()/design.model_name"""
def model_installed(design: WakeWordDesign = config.WAKE_WORD) -> bool:
    """model_path()/am/final.mdl and model_path()/conf/model.conf exist."""
def phrase_detected(result_text: str, phrase: tuple[str, ...] = config.WAKE_WORD.phrase) -> bool:
    """True iff result_text.split() contains phrase as a consecutive run.
    'hey next cloud' True; '[unk] hey next cloud' True; 'next cloud [unk]' False; 'hey next [unk]' False."""

class Downloader:
    installed: bool            # the last download is in its final place
    engine_failed: bool        # the last download failed because of the engine
    def __init__(self, design: WakeWordDesign = config.WAKE_WORD) -> None
    def start(self, engine: bool, model: bool, on_progress: Callable[[float], None],
              on_done: Callable[[AppError | None], None]) -> None:
        """A thread per download: for the engine and/or the model, create a hidden folder .extract-<uuid>/ next to
        the final place. Stream each Download into it (requests, verify=True, UA config.user_agent());
        more bytes than its size, or another sha256: AppError(PROTOCOL). Unpack; reject members that
        are absolute or contain '..'. Try the engine, with the model if that is new too
        (vosk_engine.check). Only then rename both into place. The hidden folders are always deleted; after a kill, the next
        start of the app deletes them. on_progress(0..1) counts all bytes, at most 10/s."""
    def cancel(self) -> None   # on_done(error) before this returns; the worker installs nothing any more.
                               # If the final renames have begun, it waits for them: all or nothing

# vosk_engine.py
def abi() -> str                                   # sysconfig SOABI: "cpython-312-x86_64-linux-gnu"
def load(folder: Path | None) -> Any               # import vosk from our folder, or from the normal places
def check(folder: Path | None, model: Path | None = None) -> None   # the same in a child process;
                                                   # EngineError: import; ModelError: anything after it

class WakeWordListener:
    """Pipeline: {src} ! queue ! audioconvert ! audioresample ! audio/x-raw,format=S16LE,
    rate=16000,channels=1 ! appsink name=sink emit-signals=true sync=false max-buffers=50 drop=true.
    new-sample (STREAMING THREAD): emit('pull-sample'), then AcceptWaveform in chunks of chunk_ms.
    First look: recogniser with design.grammar. The phrase is a candidate when it was in the partial
    result for check_after_chunks chunks in a row (3, again at 5), or in a final result.
    Second look: decode the last check_window_ms again with a recogniser that knows the phrase plus
    neighbour_words. It must hear exactly the phrase, with at most max_word_gap_ms before the last
    word. Only then Reset() and GLib.idle_add(on_detected).
    Measured with synthetic voices: median 86 ms after the phrase, 95th percentile 261 ms.
    Near-homophones ("hey next clown", "they next cloud") can still trigger."""
    def __init__(self, model: object, on_detected: Callable[[], None],
                 on_error: Callable[[AppError], None], *, design: WakeWordDesign = config.WAKE_WORD,
                 source_desc: str | None = None) -> None   # model = loaded vosk.Model
    def start(self) -> None   # new KaldiRecognizer(model, rate, json.dumps(list(grammar))) per start
    def stop(self) -> None    # set_state(NULL) synchronously: mic released before return
    @property
    def running(self) -> bool

class WakeWordService:
    """What app.py and preferences use. MAIN THREAD."""
    def __init__(self, runner: TaskRunner, on_detected: Callable[[], None], *,
                 design: WakeWordDesign = config.WAKE_WORD, source_desc: str | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 scheduler: Scheduler | None = None) -> None
    status: WakeWordStatus                      # read-only property
    def connect_status(self, cb: Callable[[WakeWordStatus], None]) -> None
    def enable(self, *, paused: bool = False) -> WakeWordStatus:
        """Engine or model missing -> NOT_DOWNLOADED (the caller asks for consent and then calls
        download), or UNSUPPORTED if there is no engine to download for this computer (F18).
        Otherwise LOADING: try the engine in a child process, then load vosk.Model in the runner,
        then start the listener -> LISTENING. The model is cached for later resumes.
        paused=True (a conversation or a sound is running): PAUSED, the mic stays closed until
        resume(). A mic error gives ERROR; the mic is tried again after mic_retry_s (5 s, 15 s,
        then every 60 s) until it works, or until pause(), disable() or download()."""
    def missing(self) -> dict[str, tuple[Download, ...]]   # what download() would fetch, by name
    def download(self, on_progress: Callable[[float], None],
                 on_done: Callable[[AppError | None], None]) -> None  # status DOWNLOADING while running
    def disable(self) -> None             # -> OFF, listener stopped
    def pause(self) -> None               # LISTENING -> PAUSED, mic released synchronously. Also valid
                                          # while the model is still loading: the listener must then
                                          # NOT start when loading finishes (status PAUSED), so the mic
                                          # is never opened during a conversation
    def resume(self) -> None              # PAUSED -> LISTENING; detections ignored for cooldown_ms
```

Status display rule: whenever the status is LISTENING, the tray shows
`TrayState.WAKE_WORD` and the window (when open) shows a pill "Listening for
'Hey Nextcloud' (on this device)" (requirements: clear microphone indicator).

### 4.11 `tray.py` (WP4)

Port of the desktop research `tray.py` (pure Gio, SNI + dbusmenu, re-registers when the
watcher reappears, no-op without a watcher).

```python
@dataclass(frozen=True)
class TrayMenuItem:
    id: int
    label: str            # "" + separator=True for a separator
    callback: Callable[[], None] | None
    separator: bool = False

class TrayIcon:
    def __init__(self, connection: "Gio.DBusConnection", *, app_id: str = config.APP_ID,
                 title: str = config.APP_NAME, icon_theme_path: str | None,
                 items: list[TrayMenuItem], on_activate: Callable[[str | None], None],
                 on_registered_changed: Callable[[bool], None] | None = None) -> None
        # on_activate(xdg_activation_token or None): double click -> toggle conversation
    def start(self) -> None
    def stop(self) -> None
    def set_state(self, state: TrayState) -> None   # uses config.TRAY: icon, Status, tooltip; emits New* signals
    def set_item_label(self, item_id: int, label: str) -> None
    registered: bool                                # a tray shows the icon
    def take_activation_token(self) -> str | None
```

Menu (in this order, ids fixed): 1 "Start conversation" / "Stop conversation" (toggle),
6 "Mute microphone" / "Unmute microphone" (F19), 2 "Show window", 3 separator, 4 "Settings",
5 "Quit".

### 4.12 `hotkey.py` and `autostart.py` (WP4)

Ports of the desktop research modules (tested there).

```python
# hotkey.py
def available() -> bool
class Shortcut(NamedTuple): path, name, option, bindings   # TOGGLE and MUTE (F19); every function defaults to TOGGLE
def find_conflicts(binding: str, shortcut=TOGGLE) -> list[str]   # human-readable "schema key 'value'" strings
def current(shortcut=TOGGLE) -> str | None                            # our installed binding, or None
def install(command: str, binding: str | None = None, shortcut=TOGGLE) -> list[str]
    # conflicts -> returns them and changes nothing; [] = installed (delay()/apply(), path shortcut.path)
def update_command(command: str, shortcut=TOGGLE) -> None               # only if our shortcut is installed
def uninstall(shortcut=TOGGLE) -> None
# autostart.py
def is_enabled() -> bool
def set_enabled(on: bool, launcher: str) -> None       # $XDG_CONFIG_HOME/autostart/<APP_ID>.desktop, Exec="<launcher>" --background
def update_command(launcher: str) -> None              # only Exec of an existing entry; never turns it on
```

Broken paths in the user's own list of shortcuts are skipped and left as they are: GLib would
end the process for them.

`command` and `launcher` are shell-quoted command lines from `app.launcher_command()` (for the
shortcuts, Preferences adds `--toggle` or `--toggle-mute`): `$NC_VOICE_LAUNCHER`, else `shutil.which("nc-voice")`, else `f"{sys.executable} -m nc_voice"` (the last form works only
if nc_voice can be imported; Preferences warns in that case). If `~/.local/bin/nc-voice` is a link
to the same launcher, the link is used: it stays valid when the folder of the app moves. An installed
app also corrects the command of an existing shortcut and autostart entry at every start.

`screenlock.py`: `ScreenLock(connection, on_changed)` with `start()` and `stop()` reports the GNOME
screen lock (`org.gnome.ScreenSaver`: `ActiveChanged`, and `GetActive` once at start). Without that
service the screen counts as never locked.

### 4.13 `ui/login.py` (WP4)

```python
class LoginPage(Gtk.Box):
    def __init__(self, account: AccountManager, on_logged_in: Callable[[Credentials], None],
                 initial_server: str | None = None) -> None
```

The page has these steps:

1. A server URL entry and a "Log in with browser" button (disabled while the entry is empty).
2. While waiting: a spinner and the text "Continue in your browser…". The login URL is shown
   as a selectable label with a **Copy** button. It is always visible, because
   `Gtk.UriLauncher` failed in the test container and may fail elsewhere too. There is a
   Cancel button.
3. Errors are shown inline. For `TLS`, add: "Install your server's certificate on this
   computer, or choose a certificate file in Settings." The browser opens with
   `Gtk.UriLauncher.new(url).launch(self.get_root(), None, cb)`. If that fails, try
   `Gio.AppInfo.launch_default_for_uri`; if that fails too, keep only the URL and Copy
   button visible.

### 4.14 `ui/window.py` (WP4)

```python
class ConversationWindow(Adw.ApplicationWindow, ConversationObserver):
    def __init__(self, app: Adw.Application, *, account: AccountManager,
                 on_logged_in: Callable[[Credentials], None],
                 on_confirm: Callable[[bool], None],      # -> controller.handle(ConfirmChoice(..))
                 on_start: Callable[[], None],            # -> controller.handle(Start(WINDOW))
                 on_stop: Callable[[StopSource], None],   # -> controller.handle(Stop(..))
                 on_log_in: Callable[[], None] | None = None) -> None   # "Log in" in the banner
    def show_login(self, initial_server: str | None = None, error: AppError | None = None) -> None
    def show_busy(self, text: str) -> None              # loading the account, logging out
    def show_conversation(self) -> None
    def set_shortcut(self, binding: str | None) -> None  # the hint in Ready names the real shortcut
    def set_login_server(self, server: str) -> None
    def cancel_login(self) -> None
    logging_in: bool                                    # the user is busy in the browser
    def set_wake_word_status(self, status: WakeWordStatus) -> None
    def set_muted(self, muted: bool) -> None             # F19
    # + all ConversationObserver methods
```

- Layout follows the desktop research `window_demo.py`: Adw.ToolbarView, HeaderBar with
  Adw.WindowTitle (stage as subtitle), 380×520 default and 360×360 minimum (`Adw.PreferencesDialog` needs 360). A large stage
  icon, a title-2 label and a subtitle from `config.STAGES`. A microphone pill that is red
  (`@error_bg_color`) while `StageInfo.mic_on`. A transcript ListBox of selectable, wrapping
  bubbles (user right, assistant left) that auto-scrolls. A "Stop (Esc)" button and a
  "Start" button (visible in IDLE/ERROR).
- Mute (F19): a microphone button in the header bar, crossed out only while muted, and an
  "Unmute" button in `Stage.MUTED`. While muted, the pill says "Microphone muted".
- Window title: `f"NC Voice – {info.title}"`, plus `" (microphone on)"` while `mic_on`.
- Stage changes are announced with `ui.a11y.announce` (MEDIUM), except STARTING and LISTENING: the
  microphone would record the screen reader. A sound replaces them (`listening_cue`, 4.5).
  The login page announces "Continue in your browser…" and its errors (HIGH).
- Confirmation bar (hidden by default): the prompt label, an action list (names), a
  **Confirm** button (suggested-action, default widget) and a **Cancel** button. Cancel calls
  `on_confirm(False)`.
- Accelerators, set by app.py: `app.mute` = Ctrl+M (F19). `win.stop` = Escape, which runs `controller.handle(Stop(ESCAPE))`
  in every state. `win.confirm` = Return / KP_Enter, enabled only while the confirmation bar
  is visible.
- Errors: an Adw.Banner with the message. For `AUTH` / `NOT_LOGGED_IN` its button is
  "Log in", which calls `show_login()`. For `MISSING_PARTS` it shows
  `config.missing_parts_message(...)` without a button.
- `close-request`: if a conversation is active, run `Stop(WINDOW_CLOSE)`; hide the window;
  return True (the app stays resident).
- `conversation_started`: clear the transcript, show the conversation page and close every open
  dialog (it would cover the microphone indicator). Settings cannot be opened
  during a conversation.
- Answers are shown with `plaintext.readable` (F12), as plain text, never as Pango markup.
  Action names are shown with `plaintext.action_title` (F13).
- The confirmation bar also shows each action's arguments (each cut at 200 characters).
- Esc stops a running conversation, even under a dialog. Otherwise it closes an open menu or
  dialog first. It also dismisses an error and cancels
  a waiting login. Enter on a focused Cancel button cancels.
- `a11y.announce()` works only with a real AT-SPI context: GTK 4.14 crashes without one.

### 4.15 `ui/preferences.py` (WP4)

```python
@dataclass
class PreferencesDeps:
    settings: SettingsStore
    account: AccountManager
    wake_word: WakeWordService
    get_credentials: Callable[[], Credentials | None]
    on_logout: Callable[[], None]
    on_ca_file_changed: Callable[[str | None], None]   # app rebuilds NCClient
    launcher_command: str
    enable_wake_word: Callable[[], WakeWordStatus]    # app: never listens without an account
    on_shortcut_changed: Callable[[], None]
    on_wake_word_failed: Callable[[str], None]        # app: notification, if Settings are not open
    on_phrases_changed: Callable[[], None]     # app fetches or deletes the phrases

class PreferencesDialog(Adw.PreferencesDialog):   # Adw >= 1.5
    def __init__(self, deps: PreferencesDeps) -> None
```

Groups:

- **Account**: server, login name and user id, plus "Log out".
- **Keyboard Shortcut** and **Mute Shortcut** (F19): two groups that work the same way. A row
  shows `hotkey.current(shortcut)` with a "Remove" button. Below it, each offered shortcut that
  is not in use has a row with the button "Set Up", or "Use This" if another one is set up. They
  install only on click. Conflicts are shown in a subtitle. An unexpected error gives a toast.
- **Conversation**: a switch "Say a short phrase while you wait", subtitle "Off: a soft sound
  instead", saved with `settings.update(say_phrases=...)`.
- **Start at login**: a switch bound to `autostart`.
- **Wake word**: a switch titled "Listen for 'Hey Nextcloud'".
  - On enable, call `enable()`.
  - If the result is `UNSUPPORTED`, turn the switch back off and say so.
  - If the result is `NOT_DOWNLOADED`, turn the switch back off and show one Adw.AlertDialog
    for everything that is missing: what, how large in total, from which sites, and that listening
    stays on this device. Buttons Download / Cancel. Then one progress row with Cancel. When it
    is done, the switch goes on and the app listens. After an error or Cancel the switch is off
    and shows a short message until the next try. If Settings are closed by then, a
    notification says it too.
  - Persist the switch with `settings.update(wake_word_enabled=...)`.
- **Advanced**: "Certificate file…", a Gtk.FileDialog that stores `ca_file`, and a "Reset"
  button.

### 4.16 `app.py` and `__main__.py` (WP4)

```python
class NCVoiceApp(Adw.Application):
    def __init__(self) -> None   # application_id=config.APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE
def launcher_command() -> str
def main(argv: list[str] | None = None) -> int
```

- Options: `add_main_option("toggle")`, `("toggle-mute")`, `("background")`, `("version")`, `("debug")`.
  `--toggle-mute` without a running app prints "NC Voice is not running." and exits 0.
  `--version` prints `nc-voice 0.3.0` and exits 0 in `do_handle_local_options` (returns 0).
- `do_startup`:
  - Call `hold()`.
  - Create the Worker, GLibScheduler, SettingsStore, Keyring, AccountManager, Ledger,
    CleanupService, GstAudioBackend, Conversation and Controller, the window,
    and the TrayIcon on `self.get_dbus_connection()` with
    `icon_theme_path = config.data_dir()/icons/hicolor/symbolic/apps` if present. Not `icons`:
    the top bar searches only there, and without an `index.theme` it finds no icons in sub-folders.
  - Add `config.data_dir()/icons` with `Gtk.IconTheme.get_for_display(...).add_search_path`.
  - Create the WakeWordService (`on_detected = lambda: controller.handle(Start(StartSource.WAKE_WORD))`).
  - Register the actions `app.toggle`, `app.mute`, `app.show`, `app.preferences`, `app.quit`,
    `win.stop`, `win.confirm` and the accelerators.
  - Then call `account.load(...)`. On success: `NCClient(creds, ca_file=settings.ca_file)`,
    then `controller.set_backend(client, server=, user_id=)` and
    `cleanup.start(client, server, user_id, on_auth_error=...)`, then `phrases.start(client,
    server, user_id)` (or `phrases.forget()` with the switch off), and if
    `settings.wake_word_enabled` also `wake_word.enable()`. If there is no account, the
    window shows the login page.
- `do_command_line`:
  - `--toggle`: if logged in, call `controller.handle(Toggle(StartSource.HOTKEY))`, then
    present the window if the conversation is now active. If not logged in, present the
    window with the login page.
  - `--background`: do nothing visible.
  - `--toggle-mute`: like `app.mute`, without showing the window (F19).
  - No option: call `activate()`, which presents the window.
  - GTK has already applied the remote activation token (desktop research: `gtkapplication.c:300-328`).
- An app-level observer (subclass of ConversationObserver):
  - `conversation_started`: `wake_word.pause()`, present the window, tray item 1 becomes
    "Stop conversation". `inhibit(window, IDLE)` until `conversation_ended` (not in `Stage.MUTED`): GNOME reports a
    screen that turns off by itself like a lock (F10), and talking does not count as activity.
    Not for the wake word alone: the screen would never turn off.
  - `stage_changed`: tray state LISTENING → MIC_ON, any other stage while muted → MUTED,
    any other active stage → BUSY.
  - `confirmation_requested`: if the window is not active, a notification (default action
    `app.show`), withdrawn with `confirmation_hidden`.
  - `conversation_ended`: `controller.when_quiet(...)`, and then `wake_word.resume()` if it is
    still enabled, an account exists, the app is not muted, the screen is not locked, the conversation did not end with an
    `AUTH` error (the login page has no microphone indicator) and no new conversation runs (F9); tray state WAKE_WORD or IDLE;
    item 1 becomes "Start conversation". On an `AUTH` error, `window.show_login(server)`.
- On a cleanup `on_auth_error` or a conversation `AUTH` error the app does **not** log out
  by itself. It asks the user to log in again, which replaces the keyring entry. The wake word
  is paused as long as the login page asks for that, also when the user opened the page with the
  button in the banner.
- Logout: `controller.set_backend(None)`, `phrases.forget()`, `cleanup.stop()`, then
  `account.logout(creds, ...)`, then `window.show_login()`.
- While the user logs in with the browser, the shortcut and the wake word do not start a
  conversation: it would end the login.
- Without a tray and with the window hidden, a notification says that the wake word listens, or
  that NC Voice is muted (with a button "Unmute").
- Screen lock: when it starts, `Stop(SCREEN_LOCK)` and `wake_word.pause()`; nothing opens the
  microphone until it ends. Then the wake word resumes if it is on and the app is not muted.
- SIGINT, SIGTERM and SIGHUP (the terminal was closed) quit cleanly.
- Quit: `controller.shutdown()`, `phrases.stop()`, `wake_word.disable()` (without persisting), `tray.stop()`,
  `account.when_idle(...)` (at most 2 s), `shutdown()` of all three workers, `release()`, `quit()`. If a network call still runs after 2 s, the
  process ends anyway, so that a new start does not reach the old instance.
- `NC_VOICE_SMOKE=1` (test hook): after `activate`, present the window, log `SMOKE OK`
  after 1 s, then quit with exit code 0.
- `__main__.py`: `import sys; from .app import main; sys.exit(main(sys.argv))`.

### 4.17 `data/` (WP4)

- The `.desktop` file has `Exec=nc-voice`, `Icon=io.github.funana777.NCVoice`,
  `StartupNotify=true`, `SingleMainWindow=true`, `Categories=Utility;AudioVideo;`, and an
  `Actions=toggle;` entry that runs `nc-voice --toggle`. It must pass `desktop-file-validate`.
- Add the new `...-wakeword-symbolic.svg` (an ear or waveform symbol, distinct from the
  listening microphone).
- No Nextcloud logo; "Nextcloud" appears only as descriptive text.
- The autostart file is generated by `autostart.py`, so no template is shipped.

---

## 5. Conversation state machine (conversation.py)

Notation: "tok+" means increment the token and use the new value in the effects that
follow. "END(r)" is the sequence `[StopPlayback(), PlayEarcon(GOODBYE), SetStage(IDLE), ConversationEnded(r)]`.
"FAIL(e)" is `[ShowError(e), PlayEarcon(ERROR), SetStage(ERROR), ConversationEnded(ERROR, e)]`.
After END and FAIL the state is IDLE and `session_id` is None. Events with a stale token
are ignored in every state; so are events not listed for a state. `PrepareConversation` runs beside the
first recording, so its events have a token of their own, "ptok". While it runs, END and FAIL start with
`CancelNetwork()`.

| State | Event | Guard | Effects (in order) | Next |
|---|---|---|---|---|
| IDLE | `Toggle(src)` / `Start(src)` | — | tok+; `ConversationStarted(src)`, `StopPlayback()`, `SetStage(STARTING)`, `PrepareConversation(tok)`; tok+; `SetStage(LISTENING)`, `StartRecording(tok)` (F24) | LISTENING |
| IDLE | `Stop` | — | `StopPlayback()`: after an error, a phrase may still be playing | IDLE |
| LISTENING | `PrepareDone(ptok, sid)` | first recording still runs | store sid | LISTENING |
| THINKING | `PrepareDone(ptok, sid)` | the recording waits (`unsent_recording`) | store sid; `SubmitTurn(tok, sid, path)` | THINKING |
| LISTENING, THINKING | `PrepareFailed(ptok, e)` | — | `CancelRecording()` if LISTENING; tok+; FAIL(e) (missing parts: e.kind MISSING_PARTS, the message names the parts; nothing is sent) | IDLE |
| LISTENING | `SpeechStarted(tok)` | — | `SetStage(LISTENING, speech_detected=True)` | LISTENING |
| LISTENING | `RecordingFinished(tok, SPEECH_ENDED or MAX_LENGTH, path)` | path not None | tok+; `SayPhrase(GOT_IT)`, `SetStage(THINKING)`, `SubmitTurn(tok, sid, path)` (without a session yet: the recording waits for `PrepareDone`), `StartTimer(LONG_WAIT, design.long_waits_ms[0], tok)` | THINKING |
| THINKING | `TimerFired(LONG_WAIT, tok)` | — | `SayPhrase(STILL_WORKING)`, and the timer for the next of `design.long_waits_ms`, if any. The timer is never cancelled by the machine: after the turn its token is stale | THINKING |
| LISTENING | `RecordingFinished(tok, SPEECH_ENDED or MAX_LENGTH, None)` | — | same as the ERROR row (a contract violation must not leave the machine in LISTENING with the mic closed) | IDLE |
| LISTENING | `RecordingFinished(tok, NO_SPEECH, _)` | the user has spoken in this conversation | tok+; END(NO_SPEECH): silence ends the conversation with the goodbye earcon | IDLE |
| LISTENING | ↳ | not yet | tok+; FAIL(AppError(NOTHING_HEARD, ERROR_MESSAGES[NOTHING_HEARD])) (F21) | IDLE |
| LISTENING | `RecordingFinished(tok, ERROR, _)` | — | tok+; FAIL(AppError(MIC_UNAVAILABLE, ERROR_MESSAGES[MIC_UNAVAILABLE])) | IDLE |
| LISTENING | `RecordingFinished(tok, CANCELLED, _)` | — | tok+; END(USER_STOP) (should not happen with a current token; ending is safer than showing "Listening" with the mic closed) | IDLE |
| LISTENING | `Stop` / `Toggle` | — | tok+; `CancelRecording()`, END(USER_STOP) | IDLE |
| THINKING | `AnswerReceived(tok, transcript, text)` | — | The same texts as for `TurnDone`, which then does not show them again. No new token: the turn still waits for its speech | THINKING |
| THINKING | `TurnDone(tok, r)` | — | If the turn was a **voice** turn (the machine remembers whether it emitted `SubmitTurn` or `SubmitConfirmation`): `ShowUserText(r.user_transcript or TEXT_VOICE_MESSAGE)`. For a confirmation turn, no user text. Then `ShowAssistantText(r.answer_text)` if non-empty, then the first matching row below | see below |
| THINKING | ↳ | `r.answer_audio_path` set | tok+; remember `pending = r.pending_actions` (`confirm_after = bool(pending)`; row C later shows these actions); `SetStage(SPEAKING)`, `PlayAnswer(tok, path)` | SPEAKING |
| THINKING | ↳ | no audio, `r.pending_actions` | enter CONFIRMING (row C) | CONFIRMING |
| THINKING | ↳ | no audio, no actions, empty text | `ShowAssistantText(TEXT_EMPTY_ANSWER)`; `PlayEarcon(ATTENTION)` (F3); tok+; `SetStage(LISTENING)`, `StartRecording(tok)` | LISTENING |
| THINKING | ↳ | no audio, no actions, text | `PlayEarcon(ATTENTION)` (F3); tok+; `SetStage(LISTENING)`, `StartRecording(tok)` (text-only answer: the server sent no audio, and requesting it failed, F11) | LISTENING |
| THINKING | `TurnFailed(tok, e)` | — | tok+; FAIL(e) (server error: short text plus error earcon, then end) | IDLE |
| THINKING | `Stop` / `Toggle` | voice turn, or the answer is already shown | tok+; `CancelNetwork()`, END(USER_STOP) | IDLE |
| THINKING | `Stop` / `Toggle` | confirmation turn without an answer yet | tok+; `CancelNetwork()`, `ShowAssistantText(TEXT_CONFIRMED_ACTION)` (the server may already carry it out), END(USER_STOP) | IDLE |
| SPEAKING | `PlaybackFinished(tok, EOS, ERROR or OUTPUT_ERROR)` | `confirm_after` | enter CONFIRMING (row C) | CONFIRMING |
| SPEAKING | `PlaybackFinished(tok, EOS)` | not `confirm_after` | tok+; `SetStage(LISTENING)`, `StartRecording(tok)` | LISTENING |
| SPEAKING | `PlaybackFinished(tok, ERROR or OUTPUT_ERROR)` | not `confirm_after` | `PlayEarcon(ATTENTION)` (as F3: nothing was heard, the text is shown); tok+; `SetStage(LISTENING)`, `StartRecording(tok)` | LISTENING |
| SPEAKING | `PlaybackFinished(tok, STOPPED)` | — | same as EOS (`StopPlayback` always comes with tok+, so a current-token STOPPED is unexpected; never stay in SPEAKING with nothing playing) | see EOS rows |
| SPEAKING | `Stop` / `Toggle` | — | tok+; END(USER_STOP), which starts with `StopPlayback()` | IDLE |
| **C** (enter CONFIRMING) | — | — | tok+; `SetStage(CONFIRMING)`, `ShowConfirmation(confirmation_prompt(actions), actions)`, `PlayEarcon(ATTENTION)`, `StartTimer(CONFIRM_TIMEOUT, design.confirm_timeout_ms, tok)` | CONFIRMING |
| CONFIRMING | `ConfirmChoice(True)` | — | `CancelTimer(CONFIRM_TIMEOUT)`, `HideConfirmation()`; tok+; `SetStage(THINKING)`, `SubmitConfirmation(tok, sid, True)`, `StartTimer(LONG_WAIT, design.long_waits_ms[0], tok)` (remember: confirmation turn) | THINKING |
| CONFIRMING | `ConfirmChoice(False)` | — | `CancelTimer`, `HideConfirmation()`; tok+; END(CONFIRM_CANCELLED). No request is sent (D6) | IDLE |
| CONFIRMING | `Stop(ESCAPE)` / `Stop(*)` / `Toggle` | — | same as `ConfirmChoice(False)` but END(USER_STOP) | IDLE |
| CONFIRMING | `TimerFired(CONFIRM_TIMEOUT, tok)` | — | `HideConfirmation()`; tok+; END(CONFIRM_TIMEOUT) | IDLE |
| any ≠ IDLE | `Start(*)` | — | none (a wake word during a conversation is impossible anyway, because it is paused) | same |

Invariants (tested):

- The mic is open only in LISTENING. `StartRecording` is emitted only on entry to
  LISTENING, and every way out of LISTENING passes through a `RecordingFinished` or a
  `CancelRecording`. So the mic is never open during SPEAKING or CONFIRMING (lean version,
  no voice interrupting).
- Every conversation starts with `ConversationStarted` and ends with exactly one
  `ConversationEnded`.
- Esc, the hotkey and the tray all stop and end the conversation in every non-idle state.
- Nothing is sent before the server parts are checked and the chat session exists. If that fails, the
  recording is thrown away (F24).

---

## 6. API call sequence and what the user sees

Headers on every call: Basic auth `login_name:app_password`, `OCS-APIRequest: true`,
`Accept: application/json`, `User-Agent: NC Voice (Linux)`. `B = {server}/ocs/v2.php`.

**After login and then every 30 min** (worker): a `CleanupService` run, which is
`PROPFIND` of the assistant folder plus `DELETE`s (contract §8.1).

Also after login and at app start, with the switch on: the speech for every missing or old
phrase (F16), with the same three calls as in F11.

**Once per conversation, beside the first recording** (worker, `Controller._prepare`):

1. `GET B/cloud/capabilities`: check `assistant.enabled` (contract §7.1). This and step 2
   are skipped if the cached check is younger than 600 s and was OK.
2. `GET B/taskprocessing/tasktypes`: all five `config.REQUIRED_PARTS` must be keys (§7.2, D3).
   Otherwise `MissingPartsError`, the window names each missing part, the recording is thrown away, and nothing is sent (F24).
3. `PUT B/apps/assistant/chat/new_session {"title":"NC Voice 2026-12-24 10:15"}` gives
   `session.id`. **One new session per conversation**; it is never reused.

**Each voice turn** (`NCClient.run_voice_turn`, contract §10 steps 5–10):

4. `POST B/apps/assistant/api/v1/input-file` multipart `data=<wav>`,
   `filename=nc-voice-<32 hex>.wav` gives `fileId`, `filePath`. These go to the ledger at once.
5. `PUT B/apps/assistant/chat/new_message` with the Audio attachment gives `H`.
6. `GET B/apps/assistant/chat/generate?sessionId=S` gives `T`.
7. `GET B/apps/assistant/chat/check_generation?taskId=T&sessionId=S` every second. 417 means
   wait; 200 gives the message `M`; 400 is an error (§4.2).
8. `GET B/apps/assistant/chat/sessions/S/messages/H` gives the user's transcript (§4.4).
9. `GET B/apps/assistant/api/v1/task/{A.ocp_task_id ?? M.ocp_task_id}/output-file/{A.file_id}/download`
   gives the answer audio (§6).
10. `GET B/apps/assistant/chat/check_session?sessionId=S` gives the pending actions
    (`sessionAgencyPendingActions`; the copy in `M` can be stale, contract §4.3).

**Confirmation turn** (Confirm button): `PUT new_message` (empty content, `attachments: null`),
then `GET generate?sessionId=S&agencyConfirm=1`, then poll, then optionally download using
the attachment's `ocp_task_id` (§5.2), then `check_session` for the pending actions.

**An answer with text, but without audio and pending actions** (F11, normal after a
confirmation): `POST B/taskprocessing/schedule` once, `GET B/taskprocessing/task/{id}` every
second, then `GET B/taskprocessing/tasks/{id}/file/{fileId}` (contract §6.1). The window
shows the text at once and stays in **Thinking** for this time, at most about 30 s.

**What the window shows per turn:**

| Moment | Window |
|---|---|
| Recording ends | A phrase, or the `GOT_IT` earcon; stage **Thinking** (no "taking longer" message in the window; after 15, 30 and 60 s a spoken one, F14) |
| Answer text received | The user's bubble with the transcript (or "(voice message)" if unavailable), then the assistant bubble with `M.content`. Both appear together, because the transcript is only written when the task finishes (`ChattyLLMTaskListener.php:208-214`). |
| Audio available | stage **Speaking** while it plays |
| Pending actions | stage **Confirm**: the prompt "The Assistant wants to: <names>. Confirm?", the action names, Confirm / Cancel, and the `ATTENTION` earcon |
| Next turn | stage **Listening** |

---

## 7. Wake word flow

1. The switch is off by default, and the mic is closed outside conversations.
2. Switching it on calls `WakeWordService.enable()`, which returns UNSUPPORTED,
   NOT_DOWNLOADED (consent dialog, download, sha256 check, extract, try out: F18), or
   LOADING, followed by LISTENING. The setting is persisted in settings.json.
3. While LISTENING: a local pulsesrc → appsink → Vosk pipeline runs, the tray icon is
   `WAKE_WORD`, and the window shows a pill. **Nothing is sent to the server.**
4. On detection: `controller.handle(Start(StartSource.WAKE_WORD))`. `ConversationStarted`
   pauses the listener synchronously (mic released) before `PrepareConversation`, so only
   one capture stream is open at a time. From here on the flow is identical to the hotkey, except for
   the `AWAKE` sound before the microphone opens (F20).
5. On `ConversationEnded`: when the goodbye or error sound has ended, `resume()`, and detections are ignored for 1.5 s.
   While muted (F19) or behind the lock screen (F10) it stays paused.
6. On app start with `wake_word_enabled` true: `enable()` runs after login. If vosk or the
   model has disappeared or is damaged, the app saves the setting as off, and Preferences
   (or a notification, if they are closed) say what is missing. The app keeps working.

---

## 8. Login and logout flow

- First start: the window shows `LoginPage`. Then `AccountManager.begin_login` runs Login
  Flow v2, opens the browser (or shows the URL with Copy), polls every 2 s for up to 20 min,
  calls `cloud/user` for the uid, stores to the keyring (async), and writes settings.json
  (no secret).
- App start: `AccountManager.load` (keyring lookup, async). If there is no entry, show login.
  A keyring error shows "Could not use the keyring." and never falls back to plain text.
- Self-signed servers: never disable verification. A TLS error shows a hint. The optional
  `ca_file` setting becomes `verify=ca_file` everywhere (api, account, but not the model
  download).
- Logout: clear the account fields at once, then the keyring entry, and revoke the app password
  in the background (best effort). So quitting right after the click also logs out.
  The ledger is kept: its entries hold server and user id, and are cleaned up if the same
  account logs in again. The README states that recordings from the last 48 h of a
  logged-out account stay on the server.

---

## 9. Retention (what v1 promises)

- **Recordings (uploads):** a ledger entry is written right after each upload. A
  48 h-old entry is deleted with WebDAV DELETE at start and every 30 min. A 404 counts as
  gone, after first searching by file id in case the file was moved. A file found that way is
  deleted only if its name still has our code, because file ids can be reused. Offline: retry later.
  401: ask once to log in, and try again every 4 h. The folder scan in every run also deletes our own uploads (strict
  filename regex) that the ledger missed. The local recording file is deleted as soon as the
  upload attempt ends, and at quit in any case.
- **Spoken answers:** the local copy is deleted right after playback, or at once if never
  played. On the server they cannot be deleted by v1 (D2).
- **Phrases** (F16): kept on this computer until logout. Their sound files on the server
  stay there like spoken answers.
- Deleted files do not go to the trash bin (F2).

---

## 10. Test plan

Run all tests with `scripts/run-tests.sh`, which uses `dbus-run-session`, `xvfb-run`, a
throw-away keyring and pytest. Markers from `tests/conftest.py` skip tests whose resources are missing
(`gtk`, `gst`, `dbus`, `keyring`, `vosk`, `espeak`). No test uses the network beyond
localhost or touches real user dirs (`xdg_dirs` is autouse).

### Shared fakes (`tests/fakes.py`, WP1; other packages may import them but not edit them)

- `ImmediateRunner`: `submit` runs `fn` synchronously and then the callback; `post` runs `fn` at once.
- `DeferredRunner`: queues jobs; `run_next()` / `run_all()`. `deliver_posts()` runs what a job
  has posted; without it that happens just before the job's result.
- `FakeScheduler`: `call_later`/`cancel`/`call_every` with `advance(ms)`.
- `FakeAudioBackend`: records calls. Test methods: `speech_started()`,
  `finish_recording(result, path=None)` (creates a small file for SPEECH_ENDED),
  `finish_playback(result)`, `fail_mic_synchronously=True`. Property `mic_open: bool`.
- `FakeAssistantBackend`: a scripted `server_check`, an incrementing `session_id`, and
  queues of `TurnResult | Exception` for voice and confirmation turns. Calls `on_uploaded`
  with a fake `UploadedFile` and records calls.
- `FakeFileStore`: a dict of node path to `(file_id, mtime)`, with modes that raise
  `NetworkError` / `AuthError`.
- `RecordingObserver(ConversationObserver)`: a list of `(method, args)`.
- `make_turn_result(**overrides) -> TurnResult`.

### Fake Nextcloud (`tests/fake_server.py`, WP2)

`class FakeNextcloud` is a context manager. It runs a `ThreadingHTTPServer` on 127.0.0.1
with a random port and serves exactly the endpoints in sections 4.7 and 4.8, with the
response styles of contract §0.2.

- Attributes: `url`, `login_name="alice@example.com"`, `user_id="alice"`, `app_password`.
- Knobs: `task_types: set[str]` (default: all REQUIRED_PARTS), `assistant_enabled=True`,
  `polls_before_done=2` (number of 417s), `turn_script: list[dict]` (per turn:
  `transcript`, `answer`, `audio: bytes | None`, `audio_mime`, `pending_actions`,
  `fail: dict | None`, `undelivered: bool` = finished, but 417 for ever), `require_ocs_header=True` (412/401 without it),
  `login_polls_before_ready=3`, `fail_next: dict[path_prefix, status]`, `tls: bool`,
  `stale_pending_in_200=False` (when True, the check_generation 200 body carries the
  session's *previous* pending actions, as in the server race of contract §4.3, while
  `check_session` returns the new ones), `drop_generate_response=False` (schedules the
  task, then closes the connection without answering: checks that `generate` is not retried),
  `drop_writes_on_used_connections=False` (a PUT or POST on a kept connection gets no answer).
- State and inspection: `requests: list[(method, path, headers, body)]`, `files: dict[node_path, (file_id, bytes, mtime)]`
  (uploads land in `/alice/files/Assistant/<Y-m-d_H.i.s> <filename>`), `sessions`, `messages`.
- Core text to speech (contract §6.1): `speech_status` (how a task ends; `STATUS_RUNNING` =
  never) and `speech = (bytes, mime)`. It also takes `polls_before_done` polls.
- WebDAV: DELETE, PROPFIND Depth 1 and SEARCH by fileid on `files`.
- `set_mtime(node_path, ts)` to age files for the cleanup tests.

The fake must check request shapes as the server does: `attachments[0].type == "Audio"`
with `file_id`; Basic auth; `OCS-APIRequest`.

### Test files

| File | Pkg | Covers |
|---|---|---|
| `tests/test_types.py` | WP1 | `Credentials`/`LoginStart`/`LoginResult` repr hides secrets; `ServerCheck.ok`; exception kinds; `Settings.has_account`. |
| `tests/test_config.py` | WP1 | All names in 4.1 exist with the stated values. Every `Stage` has a `StageInfo`, every `Earcon` a spec, every `ErrorKind` a message, every `TrayState` an entry, every `ServerPart` a missing message. XDG functions honour env vars. `make_app_error` mapping (TaskFailed with and without a user message, MissingParts, unknown exception → INTERNAL without secrets). `session_title`. No gi import (`"gi" not in sys.modules` after a fresh-interpreter import of config, conversation, settings and cleanup; run as a subprocess). |
| `tests/test_settings.py` | WP1 | Defaults when the file is missing or corrupt; round trip; mode 0600; atomic (no partial file on a simulated crash); refuses appPassword; `clear_account` keeps `wake_word_enabled`. |
| `tests/test_worker.py` | WP1 | `submit` delivers the result and the exception on the main thread (GLib.MainLoop, `threading.current_thread()` check); GLibScheduler `call_later`/`cancel`/`call_every`. |
| `tests/test_conversation.py` | WP1 | **One parametrised case per row of the section 5 table**, plus scenarios: three-turn happy path; no speech in the first turn → FAIL(NOTHING_HEARD) (F21); no speech in the third turn; Stop in each state (right cancel effect, then END); stale tokens ignored in each state; MAX_LENGTH submits; mic error → FAIL(MIC_UNAVAILABLE); missing parts end the first recording and nothing is submitted; a recording that ends before the session exists is submitted by `PrepareDone`; audio plus actions → SPEAKING then CONFIRMING; actions only → CONFIRMING; confirm → text-only answer → LISTENING; Cancel / Esc / timeout end without SubmitConfirmation; empty answer → TEXT_EMPTY_ANSWER; the invariants (mic only in LISTENING, exactly one ConversationEnded). |
| `tests/test_plaintext.py` | WP1 | F11 to F13: markers removed; names, calculations, lists, addresses, file patterns and code not damaged; text for speech (addresses, emoji, tables, cut at a sentence end); strange long text is not slow; action names. |
| `tests/test_controller.py` | WP1 | Executes effects against the fakes: observer order; synchronous mic error inside `start_recording` is queued, not nested; recording file deleted after submit success *and* failure; answer file deleted after playback, for a stale TurnDone, and for Stop during THINKING; ledger entry added when the upload succeeded but generate failed; server check cached for 600 s and re-checked after an AUTH error; `CancelNetwork` sets the job's event; leftover temp files deleted at construction; `set_backend(None)` while active → END(USER_STOP). |
| `tests/test_phrases.py` | WP1 | `PhraseCache`: fetched once, 0600/0700, order of the phrases, refresh after 30 days, failures, damaged files, logout and account switch while fetching. How phrases play (F14, F15) is in `test_controller.py`, `test_app.py` and `test_end_to_end.py`. |
| `tests/test_cleanup.py` | WP1 | Ledger: add/entries/remove, 0600, corrupt file is renamed, concurrent `add` during `run_cleanup` is not lost. `run_cleanup`: older than 48 h deleted, younger kept, GONE removed, moved file found by id and deleted, NetworkError kept, AuthError aborts, other account's entries untouched; orphan scan deletes only matching names older than 48 h (cases: user file "notes.wav", our name but 47 h old, a folder, an `nc-voice-` name without a date prefix). `CleanupService`: every run with `scan_folder=True`, interval, no overlapping runs, rare runs after a 401. |
| `tests/fake_server.py` | WP2 | (helper, see above) |
| `tests/test_api.py` | WP2 | `normalise_server` cases; headers on every request (OCS, Accept, UA, Basic); raw versus OCS parsing; `check_server` with all parts, each part missing alone, assistant disabled, capability absent; `create_session` title; upload multipart field names and filename pattern, and POST **not** retried on 503; exact `new_message` body for voice and confirmation; `generate` error mapping (session_already_thinking → ServerBusyError, pre_condition_not_met → ServerError.code); polling 417 (status 1, 2, 3) then 200; pending actions taken from `check_session` with `stale_pending_in_200=True` (actions-only turn and confirmation turn); `generate` sent exactly once with `drop_generate_response=True`; 400 task_failed → TaskFailedError with user_message; GenerationTimeout (tiny design values); cancel during polling returns within one interval; transcript fetch, and its failure is non-fatal; download prefers `attachment.ocp_task_id`; MIME → extension; download failure non-fatal; speech for an answer without audio (exact request, sent once, every failure leaves the text, time limit, cancel, 401); `on_uploaded` called before a later failure; 401 anywhere → AuthError; GET retried on 503; TLS with self-signed certificate (`openssl` generates the certificate in a tmp dir; skip if missing): refused with verify=True, accepted with ca_file, and `REQUESTS_CA_BUNDLE` in env does not override; `dav_url` encoding (Unicode, spaces, `&`, `#`); DELETE 204/404; PROPFIND and SEARCH parsing; caplog at DEBUG over a full turn and login contains no app password or poll token. |
| `tests/test_account.py` | WP2 | `login_start` UA and parsing; polling 404×3 then 200; a second poll after 200 gives 404; expiry (tiny timeout); cancel within 1 s; uid differs from login name; `revoke_app_password` returns 200/401/down without raising; `AccountManager` with a `FakeKeyring` (defined in this test file): load without an entry → (None, None); login stores the keyring entry and settings (no password in the JSON); logout clears both even when revoke fails. |
| `tests/test_keyring.py` | WP2 | marker `keyring`: real gnome-keyring async store/lookup/overwrite/clear; accounts kept apart; clear on empty → no error. |
| `tests/test_vad.py` | WP3 | The `LevelVad` cases from audio research test A: start and end times, a 700 ms pause does not end, a 100 ms click is ignored, no_speech at 8 s, max_length at 30 s, noisy room (-34 dB floor) adapts, -inf handled, calibration lock. |
| `tests/test_audio_pipelines.py` | WP3 | marker `gst`: `Recorder` with an `audiotestsrc`-based voice simulation gives SPEECH_ENDED and a valid 16 kHz mono WAV; NO_SPEECH gives `None` and the file is deleted; cancel gives CANCELLED; a failing source gives a synchronous ERROR; after every result the pipeline is None or NULL; `Player` EOS and stop with `fakesink sync=true`; `GstAudioBackend` honours the AudioBackend contract (exactly one on_done, MainThread, RuntimeError on a double start). |
| `tests/test_earcons.py` | WP3 | `synth_earcon` length = sum of notes + tail, peak ≈ -18 dBFS ±1 dB, a 0 Hz note is silent, a glide ends at its pitch; each earcon plays to `fakesink` and reaches EOS (marker `gst`). |
| `tests/test_wakeword.py` | WP3 | `phrase_detected` table (including the vt.py outputs above); `model_installed`; `Downloader` against a local HTTP server, with small Python-only packages: sha mismatch, zip-slip, full disk, cancel and a crashing engine leave nothing behind; success moves engine and model into place together; `WakeWordService.enable` → NOT_DOWNLOADED or UNSUPPORTED. Markers `vosk` + `espeak` + `gst`: espeak-ng synthesises "hey next cloud" → WAV → `source_desc` = `filesrc location=... ! wavparse` → detected; "next cloud" and "hey next" → not detected; pause releases the pipeline (NULL). |
| `tests/test_hotkey.py` | WP4 | `GSETTINGS_BACKEND=keyfile` plus `GSETTINGS_SCHEMA_DIR` with minimal schemas compiled from `tests/data/schemas/*.gschema.xml` (own minimal copies of the media-keys, custom-keybinding and wm.keybindings keys; skip if `glib-compile-schemas` is missing): conflict with Super+Space; default free; install is idempotent and keeps a user's `custom0`; uninstall restores; installing on a conflict changes nothing. |
| `tests/test_autostart.py` | WP4 | enable and disable are idempotent; Exec quoting with a space and `$`; the file passes `Gio.DesktopAppInfo.new_from_filename`. |
| `tests/test_tray.py` | WP4 | marker `dbus`: a fake StatusNotifierWatcher in-process registers the item; the dbusmenu layout has the 5 items; `Event clicked` runs the callback; `Activate` passes the token; `set_state(MIC_ON)` emits NewStatus NeedsAttention and a NewIcon; the watcher restarts → re-registered; no watcher → no error. |
| `tests/test_window.py` | WP4 | marker `gtk`: the observer methods update the stage title, the window title "(microphone on)" and the transcript bubbles; the confirmation bar appears and disappears; `win.confirm` is disabled outside CONFIRMING; Escape is bound to `win.stop`; close-request hides and stops. |
| `tests/test_smoke_app.py` | WP4 | markers `gtk` + `dbus`: `python -m nc_voice --version` prints 0.3.0; `NC_VOICE_SMOKE=1 python -m nc_voice` exits 0 within 15 s and logs `SMOKE OK` (no account, so the login page shows); importing `nc_voice.app` without vosk installed works. |
| `tests/test_gst_smoke.py` | WP3 | marker `gst`: `audiotestsrc num-buffers=50 ! level ! wavenc ! filesink` and the earcon appsrc pipeline run to EOS on the main loop (a quick environment check). |
| `tests/test_app.py` | WP4 | The wiring in `app.py` and the settings dialog, with fake audio, network, keyring and wake word. |
| `tests/test_end_to_end.py` | Integration | Real controller, client, audio pipelines and cleanup against the fake server, with a test source as microphone: two turns that end with silence; stop in every stage; every missing server part; confirm, cancel and timeout; server failures; deletion after 48 h; and the complete app with the real wake word. In every step it asks GStreamer whether a microphone element is open, and fails if one is open outside LISTENING or during a sound. |
| `tests/test_scripts.py` | WP5 | `bash -n` on all scripts; the launcher picks the venv python when present (fake venv dir with a stub `python`) and sets PYTHONPATH / NC_VOICE_LAUNCHER; `install.sh --dry-run` lists the target paths without writing outside a tmp HOME. |

---

## 11. File ownership (parallel work packages)

Only the owner edits a file. Others read it and use its interface from this document. A
change to an interface goes through the architect, who updates this file and `types.py`.

| File | Owner |
|---|---|
| `docs/architecture.md`, `src/nc_voice/types.py`, `src/nc_voice/__init__.py`, `tests/conftest.py` | Architect (done) |
| `src/nc_voice/config.py`, `plaintext.py`, `phrases.py`, `settings.py`, `worker.py`, `conversation.py`, `controller.py`, `cleanup.py` | **WP1 core** |
| `tests/fakes.py`, `tests/test_types.py`, `test_config.py`, `test_plaintext.py`, `test_settings.py`, `test_worker.py`, `test_conversation.py`, `test_controller.py`, `test_phrases.py`, `test_cleanup.py` | **WP1 core** |
| `src/nc_voice/api.py`, `account.py` | **WP2 network** |
| `tests/fake_server.py`, `test_api.py`, `test_account.py`, `test_keyring.py` | **WP2 network** |
| `src/nc_voice/audio.py`, `wakeword.py` | **WP3 audio** |
| `tests/test_vad.py`, `test_audio_pipelines.py`, `test_earcons.py`, `test_wakeword.py`, `test_gst_smoke.py` | **WP3 audio** |
| `src/nc_voice/app.py`, `__main__.py`, `tray.py`, `hotkey.py`, `autostart.py`, `ui/__init__.py`, `ui/window.py`, `ui/login.py`, `ui/preferences.py` | **WP4 desktop** |
| `data/**` (desktop file, metainfo, 5 icons), `tests/data/**` | **WP4 desktop** |
| `tests/test_hotkey.py`, `test_autostart.py`, `test_tray.py`, `test_window.py`, `test_app.py`, `test_smoke_app.py` | **WP4 desktop** |
| `tests/test_end_to_end.py` | Integration |
| `README.md`, `pyproject.toml`, `LICENSE`, `.gitignore`, `scripts/nc-voice`, `scripts/install.sh`, `scripts/install-wakeword.sh`, `scripts/run-tests.sh`, `tests/test_scripts.py` | **WP5 docs/packaging** |

Notes for parallel work:

- WP2, WP3 and WP4 import `nc_voice.config`. Until WP1 lands it, use the exact names and
  values of section 4.1. A package may put a temporary local copy in its **tests**, never
  in `src`.
- WP4's `app.py` integrates everything. Build it against the interfaces in this document;
  run the smoke test once WP1–WP3 have landed.
- WP5's README must contain: the apt line, install and run steps, the hotkey setup, the
  wake-word setup (switch, download on consent), the
  retention promise exactly as in section 9 (including F1 and F2), self-signed
  certificate options, the logout behaviour, and the "Not in v1" list.
- `LICENSE`: the verbatim GNU AGPL v3 text. gnu.org is not reachable from the build
  container; fetch it from GitHub, for example
  `https://raw.githubusercontent.com/spdx/license-list-data/main/text/AGPL-3.0-or-later.txt`
  (reachability UNVERIFIED). Every source file starts with
  `# SPDX-License-Identifier: AGPL-3.0-or-later`.

---

## 12. Open items and UNVERIFIED points

1. Decided (D2, F1): recordings are deleted after 48 h; spoken answers are removed by the
   server's task cleanup. The requirements say so.
2. Whether STT providers accept Ogg/Opus (D1 keeps WAV). UNVERIFIED.
3. `tasktypes` includes internal types on Nextcloud 35/36 releases (D3 was verified on
   server master only).
4. That the VAD levels (-38/-45 dBFS) suit other microphones and noisy rooms. They work with one
   real microphone. The only place to tune them is `config.VOICE`.
5. The conversation shortcut works on a real Ubuntu 26.04 desktop. Still UNVERIFIED: the mute
   shortcut `<Super><Alt>m` there; gsd-media-keys passing `XDG_ACTIVATION_TOKEN` (focus on
   Wayland); GNOME Settings tolerating our non-`customN` dconf path. Fallback: the next free
   `customN`.
6. Wake-word start focus: `present()` without an activation token may show "NC Voice is
   ready" instead of focusing on Wayland, so Esc needs a click first. The hotkey and the
   tray always work.
7. The wake word on aarch64: the files were downloaded and checked, but never run.
8. Whether Nextcloud 35/36 honours `X-NC-Skip-Trashbin` (F2). UNVERIFIED.
9. Context Agent behaviour for an audio message with `agencyConfirm=1` (contract §11.9);
   v1 never does it.
10. Real PipeWire behaviour of `media.role=phone` and whether two capture streams would
    conflict (v1 avoids this by pausing the wake word first).

---

## 13. Final decisions (override anything above that disagrees)

- **F1 (D2):** the app deletes its own recordings after 48 h. Spoken answers stay in the
  server's app data until core task cleanup. README and Preferences say so plainly.
- **F2 (replaces D12):** every WebDAV DELETE sends the header `X-NC-Skip-Trashbin: true`
  (server master `apps/files_trashbin/lib/Storage.php:130-132`), so recordings are really
  deleted, not moved to the trash bin. Servers without that header move them to the trash.
- **F3:** an answer that stays without audio (F11 failed too) plays `Earcon.ATTENTION` with the text, before the app
  listens again. The microphone opens only after that sound has finished. An answer that
  cannot be played counts too.
- **F4 (D6, focus):** confirming needs Enter or a click in v1. Documented in the README.
- **F5:** Esc or the hotkey while speaking ends the whole conversation.
- **F6:** a missing `assistant` capability raises `ErrorKind.ASSISTANT_NOT_INSTALLED`;
  `enabled == false` raises `ASSISTANT_DISABLED`.
- **F7:** logout pauses the wake word (microphone closed) without changing the saved
  switch; login resumes it. The wake word never listens without an account.
- **F8:** after Cancel or a timeout the pending action stays in that chat on the server
  and can still be accepted in the web UI. Documented in the README.
- **F9:** the microphone never opens while any earcon is still playing.
- **F10:** the microphone is closed while the GNOME screen lock is on, also for the wake word. A screen that
  turns off by itself counts as locked, but the app keeps it on during a conversation.
- **F11:** when a turn has answer text, no audio and no pending actions, the app requests the
  speech itself with core's public task API (`NCClient.make_speech`). The server never speaks
  the answer to a confirmation (contract §5.2). The request is sent once, can be cancelled,
  and stops after `NETWORK.speech_timeout_s`. The text is shown before the request (`AnswerReceived`),
  so a slow or stopped speech never hides it. The microphone stays closed until it has ended. If it fails, F3 applies; only a refused login is
  an error. The spoken text comes from `plaintext.speakable`: no markers, no emoji, a web
  address is the word "link", at most `SPEECH_MAX_CHARS`, cut at the end of a sentence.
  `includeWatermark` is false, as in the Assistant's answers to a voice message.
- **F12:** the window shows answers without Markdown markers, `[text](url)` as `text (url)`.
  `plaintext.py` is not a Markdown parser: when in doubt it leaves the text as it is, because
  a visible marker is better than a damaged file name, formula or code.
- **F13:** a raw tool name (only `a-z`, `0-9` and `_`) is shown as words:
  `create_public_sharing_link` is "Create public sharing link". Other names stay as they are.
- **F14 (phrases):** the answer takes 9 to 15 s, so the app speaks at once. When the user stops talking, it plays
  a short phrase from this computer instead of `Earcon.GOT_IT`, never the same one twice in a row.
  Without a phrase the earcon plays as before. A turn that is still THINKING at one of
  `CONVERSATION.long_waits_ms` (15, 30 and 60 s after its start), also after a confirmation and also when its text is already
  shown, gets the next of "Still working on it.", "This takes a bit longer." and "I'm still on it." Without that phrase, nothing plays.
- **F15 (one sound at a time):** the text of an answer never waits. Its speech and every earcon
  start only after the phrase has ended. F9 applies to phrases too, for the microphone of the wake
  word as well. Every stop silences a phrase at once, also one that outlasts a conversation that ended with an
  error. A phrase that has not ended after `PHRASES.max_play_ms` is stopped, so a player that
  never reports its end cannot hang the conversation.
- **F16 (phrase files):** the user's own server speaks the phrases beforehand (`make_speech`,
  no watermark), after login and at app start, one request after the other and at most six per
  start. The files are in `phrases_dir()`, named by a hash of server, user id and text. Failures are only logged and
  tried again at the next start. A phrase older than `PHRASES.max_age_s` is fetched again, so a
  changed voice is picked up; the old one plays until then. A file that cannot be
  decoded or has no sound in it (`PlaybackResult.ERROR`) is deleted, and fetched again at the next
  start. If the sound output fails (`OUTPUT_ERROR`) or the time limit is reached, the file may be
  good: it stays in use and counts as old, so the next start replaces it. The jobs have a worker
  thread of their own, so a slow server never delays login or logout. Logout, another account and switching the phrases off delete the files;
  the clean-up of temporary audio does not. With the switch off nothing is fetched.
- **F17:** the app asks for an answer and for speech every second (`NETWORK.poll_interval_s`).
  The login still polls every 2 s.
- **F18 (wake word download):** the wake word needs no Terminal, no pip and no restart. One question covers all that
  is missing; one progress bar shows it.
  - `config.WAKE_WORD.engine` lists, per Python version and processor (`SOABI`), the files that
    `import vosk` needs: vosk, cffi (for `_cffi_backend`), tqdm and srt. requests comes from apt.
    Each has a fixed address, exact size and sha256. srt has no wheel, so its source archive
    is used; only `srt.py` is taken and nothing is built.
  - They go to `user_data_dir()/engine/<SOABI>/`. The folder does not depend on the app version,
    so an update of the app does not download again. A new Python version does.
  - The folder is complete in itself, so removing a system package later does not break it. But it
    is searched **last**, and only while vosk is imported. It never replaces a system module.
  - A vosk that is already installed (the venv of `scripts/install-wakeword.sh`) is used if it
    really imports. Then only the model can be missing.
  - The compiled code could crash. So before each load, `vosk_engine.check` does the same steps
    in a child process (under a second). A part that fails there counts as missing, so the
    switch offers a fresh download of that part only: the engine if the import fails, else the
    model. If a fresh model fails too, it was the engine.
- **F19 (mute):** mute is one state of the app (`app.mute`: tray, window, Ctrl+M, `--toggle-mute` for a
  second GNOME shortcut). It closes the microphone before it returns, for the recording and for the
  wake word, and nothing but the user opens it again. `Conversation` does not know about it: the
  `Controller` throws the recording away, keeps the token, shows `Stage.MUTED` and starts a new
  recording for the same token after unmuting. The screen may turn off while a conversation waits
  like that; the lock then ends it (F10). Mute is not saved: the permanent choice is the wake word
  switch. `--toggle-mute` never starts the app. A held key must not flip the state back and forth: the
  window acts once per press of Ctrl+M. GNOME repeats custom shortcuts, so an unmute within
  `MUTE_REPEAT_S` after the last `--toggle-mute` is ignored; a mute never is.
- **F20 (sound after the wake word):** a conversation that the wake word started plays `Earcon.AWAKE`, a soft
  plop, right before the microphone opens for the first time. It means "you can speak now". It does not wait
  for the server (F24).
  It is a job of the `Controller`, like `listening_cue`: only the `Controller` knows when the microphone really
  opens (F9, F19). It plays once, not at later turns, and not after a shortcut or a click. With a screen reader it replaces
  the first `LISTENING`. If the app was muted in between, it plays again after unmuting. If the conversation
  cannot start, the error sound follows it.
- **F21 (nothing heard):** silence means two things. After a question it is how the user ends a conversation.
  Before the first one it usually means that the microphone is wrong or too quiet, and ending with the goodbye sound
  would hide that. So `Conversation` remembers whether a recording with speech was submitted since the
  start. If not, `NO_SPEECH` is the error `NOTHING_HEARD`: message, error sound, stage ERROR with "Try Again".
- **F22 (already talking):** people often talk already while `LevelVad` measures the room, and a level voice looks
  like a noisy room. When the real, much quieter room shows, what was heard since the start counts as speech.
  A steady noise that stops is still not speech. After `end_silence_ms` of the quiet room, the start does not
  count any more. The price: a loud noise that slowly fades at the start is more often taken for speech.
- **F23 (why nothing was heard):** the log says for each recording how it ended, how long the microphone took to
  deliver sound, the loudest level and the level at which speech started, at first and at the end. It also says
  how long after the start of the conversation the microphone opened, and why the conversation ended.
  Never what was said. A loudest level of -120 dB is digital silence: a muted or wrong input.
- **F24 (listen at once):** the microphone opens as soon as a conversation starts, and the server check
  and the chat session run beside the first recording. Before, whatever the user said until the server had
  answered was lost, which is easy to do right after "Hey Nextcloud". There is no PREPARING state any more.
  - The recording stays on this computer until the session exists. If the server is not ready, or the user stops,
    it is deleted and never sent.
  - The price: with a server that is not ready, the microphone can be open for a moment before the error shows.
  - Still not heard: what is said before the wake word is recognised and the microphone has opened again.
