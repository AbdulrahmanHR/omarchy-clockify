#!/bin/bash
# Usage: run_atspi.sh
# Empirical accessibility check on a private headless sway with a private D-Bus
# session and AT-SPI bus. probe_atspi.qml shows v1.3.22's password field (control) and
# the current BoundedSecretField; a different secret is typed into each with wtype, then
# atspi_walk.py reads every node of the app's AT-SPI tree. Prints, on success:
#   typed control=<n> fresh=<n>
#   NODE ... lines, LEAK <label> ... lines, RESULT leaks=<n> nodes=<n>
# The caller asserts that only the control leaks, and that the control and the new
# field both received the typed characters (so a clean new field is not vacuous).
set -u
here=$(cd "$(dirname "$0")" && pwd)
plugin=$(cd "$here/../.." && pwd)
work=$(mktemp -d)
export WORK=$work HERE=$here PLUGIN=$plugin
trap 'kill $(cat "$work/pids" 2>/dev/null) 2>/dev/null; rm -rf "$work"' EXIT

# The control: v1.3.22's SingleLineEdit with its password mode.
mkdir "$work/ctl"
git -C "$plugin" show 873953a:SingleLineEdit.qml > "$work/ctl/SingleLineEdit.qml" || { echo "git show failed"; exit 2; }
cp "$plugin/BoundedPaste.qml" "$plugin/Model.js" "$plugin/clipboard.py" "$work/ctl/"
ln -s "$plugin" "$work/plugin"
cp "$here/probe_atspi.qml" "$work/probe_atspi.qml"

# A private runtime dir keeps the a11y bus socket (and everything else) off the real session.
mkdir -m 700 "$work/run"
export XDG_RUNTIME_DIR=$work/run
unset DBUS_SESSION_BUS_ADDRESS
dbus-run-session -- bash "$here/run_atspi_inner.sh"
