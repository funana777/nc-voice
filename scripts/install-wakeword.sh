#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Most people do not need this script: the app downloads the speech engine itself
# when the wake word is switched on. The script is for computers where the app says
# that it is not supported (another Python version or processor), and it repairs or
# removes what it installed earlier.
#
# It installs the Python package "vosk" for the current user. Never uses sudo.
# Ubuntu 24.04 does not allow pip to install into the system Python (PEP 668), so
# vosk goes into a virtual environment that can also see the system packages. The
# speech model is not downloaded here: the app asks first.
set -euo pipefail

VOSK_VERSION="0.3.45" # keep in step with WAKE_WORD.vosk_version in config.py

usage() {
    cat <<'EOF'
Usage: scripts/install-wakeword.sh [--uninstall] [--help]

Only needed if NC Voice says that your computer is not supported when you
switch on "Hey Nextcloud". Otherwise the app downloads what it needs.

  (no option)   install or repair the wake-word support
  --uninstall   remove the wake-word support
EOF
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

MODE=install
while (($#)); do
    case "$1" in
        --uninstall) MODE=uninstall ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            die "unknown option: $1"
            ;;
    esac
    shift
done

if [[ -n "${SUDO_USER:-}" && "$EUID" -eq 0 ]]; then
    die "please run this without sudo. It installs only for your own user."
fi
[[ -n "${HOME:-}" ]] || die "HOME is not set."

APP_DATA="${XDG_DATA_HOME:-$HOME/.local/share}/nc-voice"
[[ "$APP_DATA" == /* ]] || die "not an absolute path: $APP_DATA"
VENV="$APP_DATA/venv"
MARKER="$VENV/.created-by-nc-voice"

if [[ -L "$VENV" ]] || { [[ -e "$VENV" ]] && [[ ! -f "$MARKER" ]]; }; then
    die "$VENV exists but was not made by this script. Nothing was changed."
fi

has_files() { # folder: a cancelled download may leave an empty one
    [[ -d "$1" && -n "$(ls -A -- "$1")" ]]
}

remove_empty_downloads() {
    local dir
    for dir in "$APP_DATA/engine" "$APP_DATA/models"; do
        if [[ -d "$dir" && ! -L "$dir" ]]; then
            rmdir --ignore-fail-on-non-empty -- "$dir"
        fi
    done
}

if [[ "$MODE" == uninstall ]]; then
    if [[ -d "$VENV" ]]; then
        rm -rf -- "$VENV"
        echo "Removed $VENV"
        remove_empty_downloads
        # Remove our folder too, but only if nothing is left in it.
        rmdir --ignore-fail-on-non-empty -- "$APP_DATA"
    else
        echo "Nothing to remove: this script has installed nothing."
    fi
    if has_files "$APP_DATA/engine"; then
        echo "Kept the speech engine that the app downloaded. Delete it by hand if you want:"
        echo "  $APP_DATA/engine"
    fi
    if has_files "$APP_DATA/models"; then
        echo "Kept the speech model. Delete it by hand if you want:"
        echo "  $APP_DATA/models"
    fi
    exit 0
fi

PY=/usr/bin/python3.12
[[ -x "$PY" ]] || PY=/usr/bin/python3
[[ -x "$PY" ]] || die "Python 3 is missing."
if ! "$PY" -I -c 'import ensurepip, venv' >/dev/null 2>&1; then
    die "a system package is missing. Run this first, then try again:
  sudo apt install python3-venv"
fi

# The marker goes in first, so an interrupted run can be repaired or removed.
mkdir -p -- "$VENV"
: >"$MARKER"
echo "Preparing $VENV"
"$PY" -m venv --system-site-packages "$VENV"
echo "Downloading vosk $VOSK_VERSION from PyPI"
"$VENV/bin/python" -m pip install --disable-pip-version-check --no-input "vosk==$VOSK_VERSION" \
    || die "vosk could not be installed. NC Voice still works without the wake word."
"$VENV/bin/python" -P -c 'import gi, vosk' \
    || die "vosk was installed but does not load. NC Voice still works without the wake word."

echo
echo "The wake-word support is installed."
echo "Now quit NC Voice (tray icon > Quit), start it again,"
echo "and switch on \"Listen for “Hey Nextcloud”\" in its settings."
