# NC Voice: requirements for version 1

NC Voice (working title) is a small Linux desktop app for hands-free voice
conversations with Nextcloud Assistant. You talk, it answers out loud, and you
keep talking without touching anything.

Version 1 needs no server changes. It uses the Nextcloud Assistant app's
existing chat API (server code: https://github.com/nextcloud/assistant).

## The experience

1. Press the hotkey (Super+Alt+Space). A small window opens and listens.
2. Speak. The app notices when you stop talking.
3. The Assistant answers out loud. The text also shows in the window.
4. The app listens again. You just keep talking.
5. Stay silent, or press Esc, and the conversation ends.

By default the microphone is on only during a conversation. The one exception is
the optional wake word (see Decisions). The app always shows when it is listening.

## Decisions

- **Speed.** A short wait is fine: people run this on their own server, even
  air-gapped. The app says a short phrase the moment you stop talking, for
  example "Let me check.", so silence never feels like an error. If the answer
  takes long, it speaks again after 15, 30 and 60 seconds, for example
  "Still working on it." The phrases are in
  the voice of your own server, which speaks them once, beforehand; they are
  English in this version. A switch in Settings replaces them with a soft sound,
  which also plays when no phrase is there yet. The window shows the current
  stage: Listening, Thinking, Speaking. It has no "the server is taking longer
  than usual" message.
- **Server setup.** Version 1 requires four server parts: speech to text, a chat
  model, text to speech, and Context Agent (for tools such as calendar, Talk,
  files). If a part is missing, the app names it (for example "Text to speech is
  not set up on your server") and does not fall back to a weaker mode.
- **Interrupting.** Lean version: the microphone is off while the Assistant
  speaks; Esc or the hotkey stops it. No voice interrupting in version 1.
- **Recordings.** Voice messages are audio files in the user's Assistant folder.
  Version 1 keeps them for 48 hours, then the app deletes its own files (at start
  and while it runs), bypassing the trash bin. No setting in version 1. Spoken
  answers are different: the server stores them in internal app data that no
  client can delete, so the server's own task cleanup removes them (about 6
  months). The app deletes its local copy right after playback.
- **Wake word "Hey Nextcloud" (optional, off by default).** A switch in
  Settings: "Listen for 'Hey Nextcloud'". When on, the app listens for that one
  phrase **on the device only**, with Vosk (offline, small English model, a fixed
  grammar of ["hey next cloud", "[unk]"], no training). The grammar must spell it
  as three words: "nextcloud" is not in the model's vocabulary, so Vosk silently
  drops it and the phrase would never match (tested). Trigger only on the full
  phrase "hey next cloud", never on "next cloud" or "hey next" alone. Nothing is sent to the
  server until the phrase is heard; then the normal conversation starts, as if the hotkey was pressed.
  One difference: a soft "plop" says when the user can speak, because they may not be looking
  at the screen. It plays right before the microphone opens for the first time. While wake-word listening is on, the app shows a
  clear microphone indicator (tray icon state and the window when open). Wake-word
  listening pauses during a conversation, while muted and while the screen is locked, and
  resumes after it. The hotkey also works with the wake word switched off. Vosk is the only runtime dependency that is not an Ubuntu apt package.
  Vosk and the model (vosk-model-small-en-us-0.15) are downloaded together on first
  enable (about 49 MB), after one question, into engine/ and models/ in
  GLib.get_user_data_dir()/nc-voice/. No Terminal, no password and no restart. If
  the download fails or is cancelled, the switch goes back to off and says why. On a
  computer without a matching download it says so. With the switch off (the
  default), the microphone is on only during a conversation.
- **Mute.** The user can mute the microphone for NC Voice only; other apps still hear it.
  It closes the microphone at once, also for the wake word, and only the user opens it again.
  A conversation waits, and the window shows the stage Muted. Mute is not saved.
- **Screen lock.** While the screen is locked, the microphone is off, also for the wake word.
  Locking ends a conversation.
- **Listen at once.** The microphone opens as soon as a conversation starts, not when the server has answered.
  So a command right after "Hey Nextcloud" is not lost. It is sent only when the server is ready.
- **Nothing heard.** If the user is not heard at all in a conversation, the app says so after 8 seconds and
  asks to check the microphone. After at least one question, silence is the normal end.
- **Confirming an action.** The app asks before the Assistant does something that needs a
  confirmation. The user confirms with Enter or a click, not by voice.
- **One design.** The behaviour (sounds, stages, silence timeout, way to stop)
  should be easy to share with the Apple client later. Keep these values in one
  place in the code.

## Scope

| In version 1 | Not in version 1 |
| --- | --- |
| Hands-free loop: listen, answer, listen again | Wake words other than "Hey Nextcloud", other languages |
| Optional wake word "Hey Nextcloud" (off by default, on-device) | |
| Hotkey, tray icon and mute | Interrupting the Assistant while it speaks |
| Login with the browser (Nextcloud Login Flow v2); app password kept in the GNOME keyring | Transcribing speech on the device (only the wake phrase is detected locally) |
| Answers spoken and shown as text | Store release (Snap or Flathub) |
| Assistant tools through the existing agent | Desktops other than Ubuntu with GNOME |

## Technical frame

- Python 3.12 with PyGObject, GTK 4 and libadwaita (Ubuntu 24.04 packages:
  python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1).
- Audio with GStreamer (gir1.2-gstreamer-1.0), keyring with libsecret
  (gir1.2-secret-1), HTTP with python3-requests. Only dependencies that Ubuntu
  24.04 ships as apt packages; no pip-only dependencies at runtime,
  except the optional Vosk package for the wake word. Everything else must work
  without Vosk installed (import it lazily).
- Ubuntu 24.04 blocks `pip install` into the system Python (PEP 668). So the app
  unpacks Vosk into its own folder. A virtual environment made earlier by
  `scripts/install-wakeword.sh` keeps working.
- Wake-word tests need Vosk and the model (NC_VOICE_VOSK_SITE, NC_VOICE_VOSK_MODEL)
  and espeak-ng for synthetic speech. They skip when these are absent.
- Target: Ubuntu 24.04 (GNOME 46, Python 3.12) and 26.04 (Python 3.14), Wayland and X11.
- The app talks to one Nextcloud server per user account.
