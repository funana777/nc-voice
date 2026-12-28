#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Install NC Voice for the current user only. Never uses sudo.
#
# Everything this script creates is written down in a manifest first, and
# --uninstall removes only what is in the manifest and still unchanged.
set -euo pipefail

APP_ID="io.github.funana777.NCVoice"
APT_LINE="sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gstreamer-1.0 gstreamer1.0-plugins-base gstreamer1.0-plugins-good gir1.2-secret-1 python3-requests gnome-keyring"

usage() {
    cat <<'EOF'
Usage: scripts/install.sh [--dry-run] [--uninstall] [--help]

  (no option)   install or update NC Voice for your user
  --uninstall   remove what this script installed, and nothing else
  --dry-run     only show what would happen; change nothing
EOF
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

DRY_RUN=0
MODE=install
while (($#)); do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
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

SELF="$(readlink -f -- "${BASH_SOURCE[0]}")"
REPO="$(dirname -- "$(dirname -- "$SELF")")"
LAUNCHER="$REPO/scripts/nc-voice"

[[ -n "${HOME:-}" ]] || die "HOME is not set."
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
STATE_HOME="${XDG_STATE_HOME:-$HOME/.local/state}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
for dir in "$REPO" "$HOME" "$DATA_HOME"; do
    [[ "$dir" == /* ]] || die "not an absolute path: $dir"
    # The manifest is one entry per line with tab-separated fields.
    [[ "$dir" != *[$'\t\n\r']* ]] || die "the path contains a tab or a line break: $dir"
done

BIN_LINK="$HOME/.local/bin/nc-voice"
APPS_DIR="$DATA_HOME/applications"
ICONS_DIR="$DATA_HOME/icons/hicolor"
DESKTOP_FILE="$APPS_DIR/$APP_ID.desktop"
ICON_CACHE="$ICONS_DIR/icon-theme.cache"
DESKTOP_CACHE="$APPS_DIR/mimeinfo.cache"
APP_DATA="$DATA_HOME/nc-voice"
MANIFEST="$APP_DATA/install-manifest"

WORK="$(mktemp -d)"
PENDING=""
cleanup() {
    rm -rf -- "$WORK"
    if [[ -n "$PENDING" ]]; then
        rm -f -- "$PENDING"
    fi
}
trap cleanup EXIT

# --- manifest ---------------------------------------------------------------
# Lines: link<TAB>path<TAB>target | file<TAB>path<TAB>sha256 | cache<TAB>path<TAB>- | dir<TAB>path<TAB>-

in_manifest() { # kind path value
    [[ -f "$MANIFEST" ]] && grep -Fxq -- "$1"$'\t'"$2"$'\t'"$3" "$MANIFEST"
}

record() { # kind path value
    if ! in_manifest "$@"; then
        printf '%s\t%s\t%s\n' "$@" >>"$MANIFEST"
    fi
}

sha() {
    # Read from stdin: with a file name, sha256sum escapes unusual characters.
    local out
    out="$(sha256sum <"$1")"
    printf '%s' "${out%% *}"
}

exists() { [[ -e "$1" || -L "$1" ]]; }

is_ours() { # path: did this script create it, and is it still unchanged?
    if [[ -L "$1" ]]; then
        in_manifest link "$1" "$(readlink -- "$1")"
    elif [[ -f "$1" ]]; then
        in_manifest file "$1" "$(sha "$1")"
    else
        return 1
    fi
}

# --- install ----------------------------------------------------------------

make_dir() { # create missing directories one by one, so each can be recorded
    local dir="$1"
    [[ -d "$dir" ]] && return 0
    make_dir "$(dirname -- "$dir")"
    # The manifest's own directory cannot be recorded before it exists.
    if [[ -d "$APP_DATA" ]]; then
        record dir "$dir" -
    else
        NEW_DIRS+=("$dir")
    fi
    mkdir -- "$dir"
}

put_file() { # source target
    make_dir "$(dirname -- "$2")"
    record file "$2" "$(sha "$1")"
    PENDING="$(mktemp -- "$(dirname -- "$2")/.nc-voice.XXXXXX")"
    cat -- "$1" >"$PENDING"
    chmod 644 -- "$PENDING"
    mv -fT -- "$PENDING" "$2"
    PENDING=""
}

desktop_exec_path() { # quote a path for Exec=, see the Desktop Entry Specification
    local p="$1" bs='\'
    p="${p//"$bs"/"$bs$bs"}"
    p="${p//\"/"$bs\""}"
    p="${p//\`/"$bs\`"}"
    p="${p//\$/"$bs\$"}"
    p="${p//"$bs"/"$bs$bs"}" # string values are unescaped once more
    p="${p//%/%%}"
    printf '"%s"' "$p"
}

render_desktop_file() { # source target
    local line quoted count=0
    quoted="$(desktop_exec_path "$BIN_LINK")"
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            Exec=nc-voice | "Exec=nc-voice "*)
                line="Exec=$quoted${line#Exec=nc-voice}"
                count=$((count + 1))
                ;;
            Exec=*) die "unexpected line in $1: $line" ;;
            TryExec=*) continue ;; # the absolute Exec path makes it pointless
        esac
        printf '%s\n' "$line"
    done <"$1" >"$2"
    ((count > 0)) || die "no Exec=nc-voice line in $1"
}

refresh_cache() { # cache-file command...
    local cache="$1"
    shift
    command -v "$1" >/dev/null 2>&1 || return 0
    exists "$cache" || record cache "$cache" -
    "$@" >/dev/null 2>&1 || printf 'Note: %s failed. This is harmless.\n' "$1"
}

# No new icon cache: other installers do not refresh it, and then their icons do not
# show up. Without one, the desktop reads the folders.
refresh_icons() {
    if in_manifest cache "$ICON_CACHE" -; then # made by an older version of this script
        rm -f -- "$ICON_CACHE"
        grep -Fxv -- "cache"$'\t'"$ICON_CACHE"$'\t'"-" "$MANIFEST" >"$WORK/manifest"
        cat -- "$WORK/manifest" >"$MANIFEST"
    fi
    if [[ -f "$ICON_CACHE" ]] && command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "$ICONS_DIR" >/dev/null 2>&1 || true
    fi
    touch -c -- "$ICONS_DIR" # tells the desktop to read the folder again
}

refresh_caches() {
    refresh_icons
    refresh_cache "$DESKTOP_CACHE" update-desktop-database "$APPS_DIR"
}

app_python() { # the same choice as scripts/nc-voice
    local py
    for py in "$APP_DATA/venv/bin/python" /usr/bin/python3.12 /usr/bin/python3; do
        if [[ -x "$py" ]]; then
            printf '%s' "$py"
            return 0
        fi
    done
    return 1
}

system_packages_ok() {
    local py
    py="$(app_python)" || return 1
    # GStreamer writes its plugin registry on first use; keep that out of HOME.
    GST_REGISTRY="$WORK/gst-registry" "$py" -B -P - >/dev/null 2>&1 <<'EOF'
import gi

for name, version in (("Gtk", "4.0"), ("Adw", "1"), ("Gst", "1.0"), ("Secret", "1")):
    gi.require_version(name, version)
import requests
from gi.repository import Gst

Gst.init(None)
needed = ("pulsesrc", "level", "wavenc", "playbin", "appsrc", "appsink")
raise SystemExit(0 if all(Gst.ElementFactory.find(n) for n in needed) else 1)
EOF
}

do_install() {
    local sources=() targets=() i src target
    [[ -x "$LAUNCHER" ]] || die "$LAUNCHER is missing or not executable."
    [[ -f "$REPO/data/$APP_ID.desktop" ]] || die "$REPO/data/$APP_ID.desktop is missing."
    [[ -d "$REPO/data/icons/hicolor" ]] || die "$REPO/data/icons/hicolor is missing."

    render_desktop_file "$REPO/data/$APP_ID.desktop" "$WORK/desktop"
    sources+=("$WORK/desktop")
    targets+=("$DESKTOP_FILE")
    while IFS= read -r -d '' src; do
        sources+=("$src")
        targets+=("$ICONS_DIR/${src#"$REPO/data/icons/hicolor/"}")
    done < <(find "$REPO/data/icons/hicolor" -type f -name "$APP_ID*.svg" -print0 | sort -z)
    ((${#sources[@]} > 1)) || die "no icons found in $REPO/data/icons/hicolor."

    # Look at every target before changing anything.
    if exists "$BIN_LINK" && ! is_ours "$BIN_LINK" \
        && [[ ! -L "$BIN_LINK" || "$(readlink -- "$BIN_LINK")" != "$LAUNCHER" ]]; then
        die "$BIN_LINK exists and was not made by this installer. Move it away, then run this again. Nothing was changed."
    fi
    for i in "${!targets[@]}"; do
        target="${targets[i]}"
        if exists "$target" && ! is_ours "$target" \
            && { [[ -L "$target" || ! -f "$target" ]] || ! cmp -s -- "${sources[i]}" "$target"; }; then
            die "$target exists and was not made by this installer, or was edited. Move it away, then run this again. Nothing was changed."
        fi
    done

    if ((DRY_RUN)); then
        echo "Dry run: nothing is changed. These would be installed:"
        printf '  %s -> %s\n' "$BIN_LINK" "$LAUNCHER"
        printf '  %s\n' "${targets[@]}"
        printf '  %s\n' "$MANIFEST"
        return 0
    fi

    NEW_DIRS=()
    make_dir "$APP_DATA"
    for target in "${NEW_DIRS[@]}"; do
        record dir "$target" -
    done

    # An identical target that is not in the manifest is not ours: leave it be.
    if ! exists "$BIN_LINK" || is_ours "$BIN_LINK"; then
        make_dir "$(dirname -- "$BIN_LINK")"
        record link "$BIN_LINK" "$LAUNCHER"
        ln -sfnT -- "$LAUNCHER" "$BIN_LINK"
    fi
    for i in "${!targets[@]}"; do
        target="${targets[i]}"
        if ! exists "$target" || is_ours "$target"; then
            put_file "${sources[i]}" "$target"
        fi
    done
    refresh_caches

    echo "NC Voice is installed."
    echo "Start it from the app grid, or run:"
    printf '  %s\n' "$BIN_LINK"
    echo "Keep this folder. The app runs from it:"
    printf '  %s\n' "$REPO"
    if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
        echo "The short command nc-voice works after you log out of Ubuntu and in again."
    fi
    if ! system_packages_ok; then
        echo
        echo "ONE STEP LEFT: some system packages are missing. Run:"
        printf '  %s\n' "$APT_LINE"
    fi
}

# --- uninstall --------------------------------------------------------------

remove() { # path
    if ((DRY_RUN)); then
        printf 'Would remove %s\n' "$1"
    else
        rm -f -- "$1"
        printf 'Removed %s\n' "$1"
    fi
}

print_leftovers() {
    local path found=0
    for path in "$CONFIG_HOME/nc-voice" "$STATE_HOME/nc-voice" "$CACHE_HOME/nc-voice" \
        "$APP_DATA/engine" "$APP_DATA/models" "$APP_DATA/venv" "$CONFIG_HOME/autostart/$APP_ID.desktop"; do
        # A cancelled download may leave an empty folder.
        if exists "$path" && ! { [[ -d "$path" ]] && [[ -z "$(ls -A -- "$path")" ]]; }; then
            ((found)) || echo "Kept (your data, or made by the app). Delete by hand if you want:"
            found=1
            printf '  %s\n' "$path"
        fi
    done
    echo "Also kept, if you did not remove them in the app first:"
    echo "  the login in your keyring (app \"Passwords and Keys\")"
    echo "  the keyboard shortcuts named \"NC Voice: ...\" (Settings > Keyboard > Custom Shortcuts)"
}

do_uninstall() {
    local kind path value i lines=() seen=$'\n'
    if [[ ! -f "$MANIFEST" ]]; then
        echo "Nothing to remove: NC Voice was not installed by this script."
        print_leftovers
        return 0
    fi
    mapfile -t lines <"$MANIFEST"

    for i in "${!lines[@]}"; do
        IFS=$'\t' read -r kind path value <<<"${lines[i]}"
        [[ "$kind" == link || "$kind" == file ]] || continue
        [[ "$seen" != *$'\n'"$path"$'\n'* ]] || continue # several versions of one file
        seen+="$path"$'\n'
        exists "$path" || continue
        if is_ours "$path"; then
            remove "$path"
        else
            printf 'Kept %s (changed since it was installed)\n' "$path"
        fi
    done

    # Caches: delete one we created if nothing else needs it, else refresh it.
    if [[ -f "$ICON_CACHE" ]]; then
        if in_manifest cache "$ICON_CACHE" -; then # made by an older version of this script
            remove "$ICON_CACHE"
        elif ((!DRY_RUN)) && command -v gtk-update-icon-cache >/dev/null 2>&1; then
            gtk-update-icon-cache -f -t "$ICONS_DIR" >/dev/null 2>&1 || true
        fi
    fi
    if [[ -f "$DESKTOP_CACHE" ]]; then
        if in_manifest cache "$DESKTOP_CACHE" - \
            && ! find "$APPS_DIR" -type f ! -name mimeinfo.cache ! -name "$APP_ID.desktop" -print -quit | grep -q .; then
            remove "$DESKTOP_CACHE"
        elif ((!DRY_RUN)) && command -v update-desktop-database >/dev/null 2>&1; then
            update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
        fi
    fi

    if ((DRY_RUN)); then
        echo "Dry run: nothing was changed."
        return 0
    fi
    rm -f -- "$MANIFEST"
    # Newest first, so children go before parents. Only empty ones are removed.
    for ((i = ${#lines[@]} - 1; i >= 0; i--)); do
        IFS=$'\t' read -r kind path value <<<"${lines[i]}"
        if [[ "$kind" == dir && -d "$path" && ! -L "$path" ]]; then
            rmdir --ignore-fail-on-non-empty -- "$path"
        fi
    done
    # The app's own folder may have been made by install-wakeword.sh instead. A cancelled
    # download may have left empty folders in it.
    for path in "$APP_DATA/engine" "$APP_DATA/models" "$APP_DATA"; do
        if [[ -d "$path" && ! -L "$path" ]]; then
            rmdir --ignore-fail-on-non-empty -- "$path"
        fi
    done
    echo "NC Voice is uninstalled."
    print_leftovers
}

"do_$MODE"
