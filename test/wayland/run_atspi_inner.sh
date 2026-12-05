#!/bin/bash
# Runs inside the private D-Bus session started by run_atspi.sh.
set -u
work=$WORK; here=$HERE; plugin=$PLUGIN
: > "$work/pids"
sock=clockify-atspi-$$
printf 'output HEADLESS-1 resolution 1280x800\n' > "$work/sway.conf"
env -u DISPLAY -u WAYLAND_DISPLAY WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 WLR_RENDERER=pixman \
  SWAYSOCK="$work/sway.sock" sway -d -c "$work/sway.conf" > "$work/sway.log" 2>&1 &
echo $! >> "$work/pids"
for _ in $(seq 50); do
  disp=$(sed -n "s/.*Running compositor on wayland display '\(.*\)'.*/\1/p" "$work/sway.log")
  [ -n "$disp" ] && break
  sleep 0.1
done
[ -n "$disp" ] || { echo "sway did not start"; exit 2; }

/usr/lib/at-spi-bus-launcher --launch-immediately > "$work/atspi.log" 2>&1 &
echo $! >> "$work/pids"
sleep 1
# Started by hand: D-Bus activation would need a systemd user unit.
/usr/lib/at-spi2-registryd --use-gnome-session > "$work/registryd.log" 2>&1 &
echo $! >> "$work/pids"
sleep 1

# The qml tool runs the probe; stubs stand in for the shell modules the field imports.
QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 QT_ACCESSIBILITY=1 WAYLAND_DISPLAY=$disp QT_QPA_PLATFORM=wayland \
  QT_FORCE_STDERR_LOGGING=1 /usr/lib/qt6/bin/qml -I "$plugin/test/qml/stubs" \
  "$work/probe_atspi.qml" > "$work/probe.out" 2>&1 &
echo $! >> "$work/pids"
for _ in $(seq 60); do
  grep -q "PROBE focus=control true" "$work/probe.out" && break
  sleep 0.2
done
grep -q "PROBE focus=control true" "$work/probe.out" || { cat "$work/probe.out"; echo "probe failed"; exit 3; }

secretA=CTLKEYa1b2c3D4E5
secretB=NEWKEYq9w8e7R6T5
export WAYLAND_DISPLAY=$disp
sleep 0.5
wtype -s 400 -d 20 "$secretA"
sleep 0.3
sleep 0.5
wtype -s 400 -d 20 "$secretB"
for _ in $(seq 30); do
  grep -q "PROBE lens control=16 fresh=${#secretB}$" "$work/probe.out" && break
  sleep 0.2
done
sleep 0.5
echo "typed $(sed -n 's/.*PROBE lens \(control=[0-9]* fresh=[0-9]*\).*/\1/p' "$work/probe.out" | tail -1)"
env -u DISPLAY python3 -I "$here/atspi_walk.py" "Qml Runtime" "control=$secretA" "fresh=$secretB"
