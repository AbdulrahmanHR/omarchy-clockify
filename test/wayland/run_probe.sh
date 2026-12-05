#!/bin/bash
# Usage: run_probe.sh <probe.qml>
# Starts a private headless sway, runs the probe on it with Qt's `qml` tool, offers a
# slow clipboard (wl-copy + fakecat/cat) 3 s later, and prints two lines:
#   maxGapMs=<longest GUI-thread gap in the probe>   reads=<times the offer was read>
# QT_ROOT=<extracted Qt prefix> runs the probe on another Qt build (e.g. 6.12.0).
set -u
here=$(cd "$(dirname "$0")" && pwd)
probe=$1
work=$(mktemp -d)
trap 'kill $sway_pid 2>/dev/null; rm -rf "$work"' EXIT
sock=clockify-probe-$$
printf 'output HEADLESS-1 resolution 1280x800\n' > "$work/sway.conf"
env -u DISPLAY -u WAYLAND_DISPLAY WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 WLR_RENDERER=pixman \
  SWAYSOCK="$work/sway.sock" sway -d -c "$work/sway.conf" > "$work/sway.log" 2>&1 &
sway_pid=$!
for _ in $(seq 50); do
  disp=$(sed -n "s/.*Running compositor on wayland display '\(.*\)'.*/\1/p" "$work/sway.log")
  [ -n "$disp" ] && break
  sleep 0.1
done
[ -n "$disp" ] || { echo "sway did not start"; exit 2; }
qmlbin=/usr/lib/qt6/bin/qml
extra=()
if [ -n "${QT_ROOT:-}" ]; then
  qmlbin=$QT_ROOT/usr/lib/qt6/bin/qml
  extra=(LD_LIBRARY_PATH=$QT_ROOT/usr/lib QT_PLUGIN_PATH=$QT_ROOT/usr/lib/qt6/plugins QML_IMPORT_PATH=$QT_ROOT/usr/lib/qt6/qml)
fi
env "${extra[@]}" WAYLAND_DISPLAY=$disp QT_QPA_PLATFORM=wayland QT_FORCE_STDERR_LOGGING=1 \
  "$qmlbin" -I "$here/../qml/stubs" "$probe" > "$work/probe.out" 2>&1 &
probe_pid=$!
sleep 3
echo text | WAYLAND_DISPLAY=$disp SOURCE_LOG="$work/source.log" TRICKLE_SEC=6 PATH="$here/fakecat:$PATH" \
  wl-copy --type 'text/plain;charset=utf-8'
wait $probe_pid
WAYLAND_DISPLAY=$disp wl-copy --clear 2>/dev/null
grep -q "PROBE armed focus=true" "$work/probe.out" || { cat "$work/probe.out"; echo "probe failed"; exit 3; }
sed -n 's/.*PROBE \(maxGapMs=[0-9]*\).*/\1/p' "$work/probe.out"
echo "reads=$(grep -c read-requested "$work/source.log" 2>/dev/null || echo 0)"
