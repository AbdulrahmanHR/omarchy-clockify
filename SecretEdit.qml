import QtQuick
import QtQuick.Controls as QQC

// A secret (API key) input that is not a text control.
//
// A masked TextEdit/TextInput still holds the real text in its document, and
// Qt's accessibility bridge (AT-SPI) hands that document to local assistive
// clients, whatever the paint colour. This is a plain Item: the key lives only
// in _secret, the dots are drawn here, and no Qt text document, text or
// displayText property, undo stack or input-method item ever sees it (a plain
// Item does not accept input methods, so IMEs get no surrounding text). It
// exposes the accessible role/password flag with the label only; read the key
// with secret().
//
// Input: printable ASCII without spaces, typed or pasted. Nothing can be
// selected, copied or cut. Paste is the bounded, asynchronous one from
// BoundedPaste.qml (Ctrl+V, Shift+Insert, middle-click, right-click menu).
// JS strings cannot be wiped; clear() drops the only reference.
Item {
  id: edit

  property int maximumLength: 512
  property color foreground: "black"
  property string placeholderText: ""
  property string fontFamily: "monospace"
  property real fontPixelSize: 12
  property real baseLeftPadding: 0
  property real baseRightPadding: 0
  property real topPadding: 0
  property real bottomPadding: 0
  // The members of TextEdit that BoundedPaste uses on its target.
  property bool readOnly: false
  readonly property int length: edit._secret.length
  property int cursorPosition: 0
  readonly property int selectionStart: edit.cursorPosition
  readonly property int selectionEnd: edit.cursorPosition

  property string _secret: ""
  property real _scroll: 0
  property bool _caretOn: true
  readonly property real _cell: Math.max(6, Math.round(edit.fontPixelSize * 0.8))
  readonly property real _view: edit.width - edit.baseLeftPadding - edit.baseRightPadding

  signal accepted()
  signal editingFinished()

  implicitHeight: Math.ceil(edit.fontPixelSize * 1.4) + edit.topPadding + edit.bottomPadding
  implicitWidth: 200
  activeFocusOnTab: true
  clip: true

  Accessible.role: Accessible.EditableText
  Accessible.name: edit.placeholderText
  Accessible.passwordEdit: true
  Accessible.focusable: true

  function secret() { return edit._secret }

  function clear() {
    edit._secret = ""
    edit.cursorPosition = 0
    edit._scroll = 0
  }

  function deselect() {}

  function positionAt(x, y) {
    var i = Math.round((x - edit.baseLeftPadding + edit._scroll) / edit._cell)
    return Math.max(0, Math.min(edit._secret.length, i))
  }

  function _clean(s) { return String(s).replace(/[^\x21-\x7e]/g, "") }

  function insert(pos, s) {
    var add = edit._clean(s)
    var room = Math.max(0, edit.maximumLength - edit._secret.length)
    if (add.length > room) add = add.substring(0, room)
    if (add === "") return
    var p = Math.max(0, Math.min(edit._secret.length, pos))
    edit._secret = edit._secret.substring(0, p) + add + edit._secret.substring(p)
    if (p <= edit.cursorPosition) edit.cursorPosition += add.length
  }

  function remove(a, b) {
    var s = Math.max(0, Math.min(a, b))
    var e = Math.min(edit._secret.length, Math.max(a, b))
    if (e <= s) return
    edit._secret = edit._secret.substring(0, s) + edit._secret.substring(e)
    if (edit.cursorPosition > e) edit.cursorPosition -= e - s
    else if (edit.cursorPosition > s) edit.cursorPosition = s
  }

  onMaximumLengthChanged: if (edit._secret.length > Math.max(0, edit.maximumLength)) edit.remove(Math.max(0, edit.maximumLength), edit._secret.length)

  function _moveCursor(p) {
    edit.cursorPosition = Math.max(0, Math.min(edit._secret.length, p))
  }

  onActiveFocusChanged: { edit._caretOn = true; if (!edit.activeFocus) edit.editingFinished() }

  Keys.onPressed: function(event) {
    if (paster.handleKey(event)) return
    edit._caretOn = true
    var ctrl = (event.modifiers & Qt.ControlModifier) !== 0
    switch (event.key) {
    case Qt.Key_Return:
    case Qt.Key_Enter:
      event.accepted = true
      edit.accepted()
      edit.editingFinished()
      return
    case Qt.Key_Tab:
    case Qt.Key_Backtab:
      event.accepted = true
      var next = edit.nextItemInFocusChain(event.key === Qt.Key_Tab && !(event.modifiers & Qt.ShiftModifier))
      if (next && next !== edit) next.forceActiveFocus(Qt.TabFocusReason)
      return
    case Qt.Key_Backspace:
      event.accepted = true
      if (ctrl) edit.remove(0, edit.cursorPosition)
      else edit.remove(edit.cursorPosition - 1, edit.cursorPosition)
      return
    case Qt.Key_Delete:
      event.accepted = true
      if (ctrl) edit.remove(edit.cursorPosition, edit._secret.length)
      else edit.remove(edit.cursorPosition, edit.cursorPosition + 1)
      return
    case Qt.Key_Left:
      event.accepted = true
      edit._moveCursor(ctrl ? 0 : edit.cursorPosition - 1)
      return
    case Qt.Key_Right:
      event.accepted = true
      edit._moveCursor(ctrl ? edit._secret.length : edit.cursorPosition + 1)
      return
    case Qt.Key_Home:
      event.accepted = true
      edit._moveCursor(0)
      return
    case Qt.Key_End:
      event.accepted = true
      edit._moveCursor(edit._secret.length)
      return
    }
    if (event.matches(StandardKey.Copy) || event.matches(StandardKey.Cut)
        || event.matches(StandardKey.SelectAll) || event.matches(StandardKey.Undo)
        || event.matches(StandardKey.Redo)) {
      event.accepted = true
      return
    }
    if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) return
    if (event.text !== "") {
      event.accepted = true
      edit.insert(edit.cursorPosition, event.text)
    }
  }

  // Keep the cursor inside the visible width.
  function _keepCursorVisible() {
    var view = edit._view
    if (view <= 0) { edit._scroll = 0; return }
    var cx = edit.cursorPosition * edit._cell
    var s = edit._scroll
    if (cx - s < 0) s = cx
    else if (cx - s > view - 1) s = cx - view + 1
    edit._scroll = Math.max(0, Math.min(s, Math.max(0, edit._secret.length * edit._cell - view + 1)))
  }
  onCursorPositionChanged: edit._keepCursorVisible()
  onLengthChanged: edit._keepCursorVisible()
  onWidthChanged: edit._keepCursorVisible()
  onBaseLeftPaddingChanged: edit._keepCursorVisible()
  onBaseRightPaddingChanged: edit._keepCursorVisible()

  Item {
    x: edit.baseLeftPadding
    y: edit.topPadding
    width: Math.max(0, edit._view)
    height: Math.max(0, edit.height - edit.topPadding - edit.bottomPadding)
    clip: true

    Repeater {
      model: edit.length
      delegate: Rectangle {
        required property int index
        width: Math.max(4, Math.round(edit.fontPixelSize * 0.42))
        height: width
        radius: width / 2
        color: edit.foreground
        x: (index + 0.5) * edit._cell - edit._scroll - width / 2
        y: parent.height / 2 - height / 2
      }
    }

    Rectangle {
      visible: edit.activeFocus && edit._caretOn
      width: 1
      height: Math.ceil(edit.fontPixelSize * 1.2)
      color: edit.foreground
      x: edit.cursorPosition * edit._cell - edit._scroll
      y: parent.height / 2 - height / 2
    }

    Text {
      anchors.fill: parent
      visible: edit.length === 0
      text: edit.placeholderText
      textFormat: Text.PlainText
      font.family: edit.fontFamily
      font.pixelSize: edit.fontPixelSize
      color: Qt.darker(edit.foreground, 1.6)
      verticalAlignment: Text.AlignVCenter
      elide: Text.ElideRight
    }
  }

  Timer {
    interval: 530
    repeat: true
    running: edit.activeFocus
    onTriggered: edit._caretOn = !edit._caretOn
  }

  MouseArea {
    anchors.fill: parent
    acceptedButtons: Qt.LeftButton | Qt.RightButton
    cursorShape: Qt.IBeamCursor
    onPressed: function(mouse) {
      edit.forceActiveFocus()
      if (mouse.button === Qt.RightButton) {
        menu.popup(mouse.x, mouse.y)
      } else {
        edit._moveCursor(edit.positionAt(mouse.x, mouse.y))
      }
    }
  }

  QQC.Menu {
    id: menu
    popupType: QQC.Popup.Item

    QQC.MenuItem {
      text: "Paste"
      enabled: !edit.readOnly && !paster.pending
      onTriggered: paster.request(false)
    }
    QQC.MenuItem {
      text: "Clear"
      enabled: edit.length > 0
      onTriggered: edit.clear()
    }
  }

  BoundedPaste { id: paster }
}
