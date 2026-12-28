#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# usage: tools/screenshots/shots.sh OUTPUT_FOLDER [light|dark]
# Runs a hidden GNOME desktop with throw-away settings and takes every picture. About 1 minute.
set -u
PY=/usr/bin/python3.12; [[ -x $PY ]] || PY=/usr/bin/python3  # the one that Ubuntu ships GTK for
HERE=$(cd "$(dirname "$0")" && pwd); OUT=$(realpath -m "$1"); export SCHEME=${2:-light} REPO=${REPO:-$(realpath "$HERE/../..")}
mkdir -p "$OUT"
[[ -n ${INSIDE:-} ]] || exec env INSIDE=1 dbus-run-session bash "$0" "$@"

T=$(mktemp -d); mkdir -m700 "$T/run"
export HOME=$T XDG_RUNTIME_DIR=$T/run XDG_CONFIG_HOME=$T/c XDG_DATA_HOME=$T/d XDG_STATE_HOME=$T/s XDG_CACHE_HOME=$T/k
export GSETTINGS_BACKEND=keyfile LANG=C.UTF-8 LIBGL_ALWAYS_SOFTWARE=1 GSK_RENDERER=cairo XDG_CURRENT_DESKTOP=ubuntu:GNOME XDG_SESSION_TYPE=wayland NO_AT_BRIDGE=1
dbus-daemon --session --nofork --address=unix:path="$T/run/sys" >/dev/null 2>&1 & SYS=$!
export DBUS_SYSTEM_BUS_ADDRESS=unix:path=$T/run/sys; sleep .5
gsettings set org.gnome.shell enabled-extensions "['ubuntu-appindicators@ubuntu.com']"
gsettings set org.gnome.shell welcome-dialog-last-shown-version 99
gsettings set org.gnome.shell favorite-apps "[]"
I=org.gnome.desktop.interface
gsettings set $I icon-theme Yaru; gsettings set $I cursor-theme Yaru; gsettings set $I font-name 'Ubuntu Sans 11'
gsettings set $I enable-animations false; gsettings set $I gtk-theme Yaru
[[ $SCHEME == dark ]] && gsettings set $I color-scheme prefer-dark
gsettings set org.gnome.desktop.wm.preferences button-layout ':minimize,maximize,close'
B=org.gnome.desktop.background  # a plain colour: no question about the licence of a wallpaper
gsettings set $B picture-options none; gsettings set $B color-shading-type solid; gsettings set $B primary-color '#3b5b78'
gnome-shell --headless --unsafe-mode --no-x11 --virtual-monitor 2560x1600 --wayland-display ncv >"$OUT/shell.log" 2>&1 & SHELL_PID=$!
ev(){ gdbus call --session -d org.gnome.Shell -o /org/gnome/Shell -m org.gnome.Shell.Eval "$1"; }
for _ in $(seq 60); do ev 1 >/dev/null 2>&1 && break; sleep .5; done; sleep 2
"$PY" "$HERE/scale.py"; sleep 3
# No start overview, no "logged in as root" message, no warning icon of the test mode.
ev 'Main.overview.hide(); Main.messageTray.getSources().forEach(s => s.destroy()); Main.panel.statusArea.quickSettings._unsafeMode.opacity = 0; 1' >/dev/null; sleep 1
export WAYLAND_DISPLAY=ncv
S=org.gnome.Shell.Screenshot
window(){ sleep "${2:-.7}"; gdbus call --session -d $S -o /org/gnome/Shell/Screenshot -m $S.ScreenshotWindow true false false "$OUT/$1-$SCHEME.png"; }
area(){ sleep .7; gdbus call --session -d $S -o /org/gnome/Shell/Screenshot -m $S.ScreenshotArea "$2" "$3" "$4" "$5" false "$OUT/$1-$SCHEME.png"; }
MENU='Object.keys(Main.panel.statusArea).filter(k=>k.startsWith("appindicator")).map(k=>Main.panel.statusArea[k])[0].menu'
start(){ mkfifo "$T/$1"; env "${@:2}" "$PY" -P "$HERE/demo.py" <"$T/$1" >>"$OUT/app.log" 2>&1 & exec 7>"$T/$1"; sleep 5; }
say(){ echo "$1" >&7; sleep "${2:-1}"; }

start login LOGGED_IN=0 WAKE=0; say show 2; window login; say quit 2
start main
say show 2;            window ready
say toggle 1.5; say talk .6; window listening .1
say quiet 1.5;         window thinking .3
sleep 3.2;             window answer .1          # the Assistant speaks, the question and the answer are shown
sleep 5
say mute 1;            window muted
say mute 1; say talk 1; say quiet 6;  window confirm
say confirm 5;         window done
say toggle 2; say settings 1.5;      window settings; say close-settings 1; area desktop 0 0 1280 800; say hide
ev "$MENU.open()" >/dev/null; area menu 860 0 420 270; ev "$MENU.close()" >/dev/null
say mute 1; ev "$MENU.open()" >/dev/null; area menu-muted 860 0 420 270; ev "$MENU.close()" >/dev/null
say quit 1
kill $SHELL_PID $SYS; wait $SHELL_PID 2>/dev/null
[[ $T == /tmp/* ]] && rm -rf -- "$T"
ls "$OUT"
