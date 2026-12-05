import QtQuick
import QtQuick.Window

// Control probe: a plain focused TextInput (what every Controls TextField and SpinBox
// input is built on). A 20 ms ticker records the longest gap in the GUI thread while
// another client offers a slow clipboard.
Window {
  id: w
  visible: true
  width: 400
  height: 200
  property real last: Date.now()
  property real maxGap: 0
  TextInput { id: field; width: 300; height: 30 }
  Timer { interval: 20; repeat: true; running: true; onTriggered: { var n = Date.now(); w.maxGap = Math.max(w.maxGap, n - w.last); w.last = n } }
  Timer { interval: 1500; running: true; onTriggered: { w.maxGap = 0; w.last = Date.now(); console.warn("PROBE armed focus=" + field.activeFocus) } }
  Timer { interval: 10000; running: true; onTriggered: { console.warn("PROBE maxGapMs=" + w.maxGap); Qt.quit() } }
  Component.onCompleted: field.forceActiveFocus()
}
