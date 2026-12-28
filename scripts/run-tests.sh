#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Run the test suite on a private D-Bus session and a virtual display, with
# throw-away user folders. Your settings, keyring and screen are not touched.
# Arguments go to pytest, for example: scripts/run-tests.sh tests/test_api.py
set -euo pipefail

SELF="$(readlink -f -- "${BASH_SOURCE[0]}")"
REPO="$(dirname -- "$(dirname -- "$SELF")")"

# Second stage: this runs inside the private session.
if [[ "${1:-}" == --inside-session ]]; then
    PY="$2"
    shift 2
    if command -v gnome-keyring-daemon >/dev/null 2>&1; then
        # A throw-away keyring in XDG_DATA_HOME, unlocked with a test password.
        # It ends together with the private session.
        printf 'nc-voice-tests' \
            | gnome-keyring-daemon --daemonize --unlock --components=secrets >/dev/null 2>&1 \
            || echo "Note: no test keyring, so the keyring tests are skipped." >&2
    fi
    exec "$PY" -m pytest -q "$@"
fi

for tool in dbus-run-session xvfb-run; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "Error: $tool is missing. Run:" >&2
        echo "  sudo apt install python3-pytest xvfb dbus-daemon espeak-ng" >&2
        exit 1
    fi
done

DATA_HOME="${XDG_DATA_HOME:-${HOME:?HOME is not set}/.local/share}"
PY="$DATA_HOME/nc-voice/venv/bin/python" # has vosk, if installed
[[ -x "$PY" ]] || PY=/usr/bin/python3.12
[[ -x "$PY" ]] || PY=/usr/bin/python3

# Look up the real engine and model before the user folders are replaced below.
ABI="$("$PY" -c 'import sysconfig; print(sysconfig.get_config_var("SOABI"))')"
export NC_VOICE_VOSK_SITE="${NC_VOICE_VOSK_SITE:-$DATA_HOME/nc-voice/engine/$ABI}"
export NC_VOICE_VOSK_MODEL="${NC_VOICE_VOSK_MODEL:-$DATA_HOME/nc-voice/models/vosk-model-small-en-us-0.15}"

TMP="$(mktemp -d)"
trap 'rm -rf -- "$TMP"' EXIT
mkdir -m 700 -- "$TMP/runtime"
mkdir -- "$TMP/config" "$TMP/data" "$TMP/state" "$TMP/cache"
export XDG_RUNTIME_DIR="$TMP/runtime"
export XDG_CONFIG_HOME="$TMP/config" XDG_DATA_HOME="$TMP/data"
export XDG_STATE_HOME="$TMP/state" XDG_CACHE_HOME="$TMP/cache"
export GSETTINGS_BACKEND=memory
# Without these, GTK would open its windows on the real Wayland desktop.
unset WAYLAND_DISPLAY WAYLAND_SOCKET
export GDK_BACKEND=x11

cd -- "$REPO"
dbus-run-session -- xvfb-run -a "$SELF" --inside-session "$PY" "$@"
