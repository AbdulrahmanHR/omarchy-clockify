import QtQuick
import Quickshell.Io
import qs.Ui
import "Model.js" as Model

// Bounded, asynchronous paste for one text field (a TextInput or a Qt Quick
// Controls TextField). Qt's native paste reads the whole clipboard
// synchronously on the shell's GUI thread, so a huge or slow clipboard source
// could stall the desktop shell. This reads it in a separate process instead
// (clipboard.py: at most Model.PASTE_MAX_BYTES within Model.PASTE_TIMEOUT_SEC,
// the reader killed on either limit) and inserts the result at the cursor,
// replacing the selection and keeping within the field's maximumLength.
//
// Declare it as a child of the field and route the field's keys through it:
//   Keys.onPressed: function(event) { paster.handleKey(event) }
//   BoundedPaste { id: paster }
// Middle-click (primary selection) is caught by the MouseArea below, so the
// field's own synchronous primary-selection paste never runs.
Item {
  id: paster

  property Item target: parent
  property int maxBytes: Model.PASTE_MAX_BYTES
  property real timeoutSec: Model.PASTE_TIMEOUT_SEC
  property string note: ""
  property bool pending: false
  readonly property string helperPath: String(Qt.resolvedUrl("clipboard.py")).replace(/^file:\/\//, "")

  anchors.fill: parent

  function canEdit() {
    var t = paster.target
    return !!t && t.enabled && !t.readOnly
  }

  // Ctrl+V, Shift+Insert and the Paste key (every StandardKey.Paste binding):
  // accepted here, so the field's native paste never sees them.
  function handleKey(event) {
    if (!event.matches(StandardKey.Paste)) return false
    event.accepted = true
    paster.request(false)
    return true
  }

  function request(primary) {
    if (!paster.canEdit() || paster.pending || reader.running) return
    paster.pending = true
    paster.note = ""
    reader.command = ["python3", "-I", "-S", paster.helperPath,
                      "--max-bytes", String(paster.maxBytes),
                      "--timeout", String(paster.timeoutSec)].concat(primary ? ["--primary"] : [])
    reader.running = true
    watchdog.restart()
  }

  function deliver(stdoutText, exitCode) {
    watchdog.stop()
    paster.pending = false
    if (!paster.canEdit()) return
    var t = paster.target
    var selStart = t.selectionStart
    var selEnd = t.selectionEnd
    var room = t.maximumLength - (t.length - (selEnd - selStart))
    var result = Model.clipboardPasteResult(stdoutText, exitCode, room, t.maximumLength)
    if (result.insert !== "") {
      if (selEnd > selStart) t.remove(selStart, selEnd)
      t.insert(t.cursorPosition, result.insert)
    }
    paster.showNote(result.note)
  }

  function showNote(text) {
    paster.note = text
    if (text !== "") noteTimer.restart()
  }

  Process {
    id: reader
    running: false
    command: []
    stdout: StdioCollector { id: readerOut; waitForEnd: true }
    onExited: function(exitCode) {
      if (paster.pending) paster.deliver(readerOut.text, exitCode)
    }
  }

  // Backstop for the helper itself (its own deadline covers wl-paste).
  Timer {
    id: watchdog
    interval: Math.round((paster.timeoutSec + 3) * 1000)
    onTriggered: {
      if (!paster.pending) return
      paster.pending = false
      reader.running = false
      paster.showNote("The clipboard did not answer within " + paster.timeoutSec + " s. Nothing was pasted.")
    }
  }

  Timer {
    id: noteTimer
    interval: 4000
    onTriggered: paster.note = ""
  }

  MouseArea {
    anchors.fill: parent
    acceptedButtons: Qt.MiddleButton
    cursorShape: Qt.IBeamCursor
    onPressed: function(mouse) {
      if (!paster.canEdit()) return
      var t = paster.target
      t.forceActiveFocus()
      t.deselect()
      t.cursorPosition = t.positionAt(mouse.x, mouse.y)
      paster.request(true)
    }
  }

  PanelToolTip {
    visible: paster.note !== ""
    text: paster.note
    delay: 0
    y: paster.height + 4
    width: Math.min(implicitWidth, Math.max(paster.width, 240))
  }
}
