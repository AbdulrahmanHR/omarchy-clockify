import QtQuick
import QtQuick.Window
import "ctl" as Ctl
import "plugin" as P

// Accessibility probe (see run_atspi.sh): the control is v1.3.22's password field
// (a TextEdit drawn transparent), the other is the current BoundedSecretField.
// run_atspi.sh types the same secret into each in turn, then reads the whole
// AT-SPI tree of this app.
Window {
  id: w
  visible: true
  width: 400
  height: 200
  Ctl.SingleLineEdit {
    id: control
    objectName: "control"
    width: 300
    height: 30
    password: true
    maximumLength: 64
    font.pixelSize: 14
  }
  P.BoundedSecretField {
    id: fresh
    objectName: "fresh"
    y: 60
    width: 300
    maximumLength: 64
    placeholderText: "Paste key"
  }
  Timer { interval: 1000; running: true; onTriggered: { control.forceActiveFocus(); console.warn("PROBE focus=control " + control.activeFocus) } }
  Timer { interval: 600000; running: true; onTriggered: Qt.quit() }
  Connections {
    target: control
    function onLengthChanged() {
      console.warn("PROBE lens control=" + control.length + " fresh=" + fresh.length)
      // The first secret is 16 characters; then focus moves to the new field.
      if (control.length >= 16) fresh.forceActiveFocus()
    }
  }
  Connections {
    target: fresh
    function onLengthChanged() { console.warn("PROBE lens control=" + control.length + " fresh=" + fresh.length) }
  }
}
