import QtQuick
import QtQuick.Controls as QQC

// A single-line text input built on TextEdit, never on TextInput.
//
// Every writable Qt Quick TextInput (and so every Controls TextField or
// SpinBox input) connects to QClipboard::dataChanged. On Qt 6.11.x and 6.12.0
// its handler calls mimeData()->text(), a full synchronous read of whatever
// another client offers, on the shell's GUI thread, each time the clipboard
// changes. TextEdit's handler only asks hasText(), which checks the offered
// MIME types and reads nothing. Input methods (text-input-v3) work as usual.
//
// Native clipboard reads are replaced by the bounded, asynchronous paste in
// BoundedPaste.qml:
//   - Ctrl+V / Shift+Insert / the Paste key: caught in Keys.onPressed;
//   - right-click menu: this item's own menu, whose Paste is bounded;
//   - middle-click (primary selection): caught by BoundedPaste's MouseArea.
// TextEdit accepts no drag-and-drop.
//
// Single-line behaviour: Return/Enter emits accepted() and never inserts a
// line break; any line break or tab that arrives (input method, undo) becomes
// a space; maximumLength caps typed, input-method and pasted text; the view
// scrolls horizontally to keep the cursor visible.
//
// password: the text is drawn transparent and a dot is drawn over each
// character; selection is disabled, so nothing can be copied, cut or put on
// the primary selection; input methods are told the text is hidden and
// sensitive.
TextEdit {
  id: field

  property int maximumLength: 256
  property bool password: false
  property color foreground: "black"
  // Characters to drop from any input (e.g. /[^0-9-]/g for a number field).
  property var rejectPattern: null
  // Space kept free at each side of the text; the view scrolls inside it.
  property real baseLeftPadding: 0
  property real baseRightPadding: 0
  property real _scroll: 0
  property bool _fixing: false

  signal accepted()
  // editingFinished() is TextEdit's own (emitted on focus loss); Return emits it too.

  textFormat: TextEdit.PlainText
  wrapMode: TextEdit.NoWrap
  verticalAlignment: TextEdit.AlignVCenter
  activeFocusOnTab: true
  selectByMouse: !password
  persistentSelection: false
  color: password ? "transparent" : foreground
  selectedTextColor: password ? "transparent" : foreground
  inputMethodHints: password
    ? (Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText | Qt.ImhNoAutoUppercase)
    : Qt.ImhNone
  rightPadding: baseRightPadding
  // leftPadding is set (not bound) by _keepCursorVisible: baseLeftPadding - _scroll.

  cursorDelegate: Rectangle {
    width: 1
    color: field.foreground
  }

  // For callers that declare their own Keys.onPressed (it runs after this one).
  function handlePasteKey(event) { return paster.handleKey(event) }

  Keys.onPressed: function(event) {
    if (paster.handleKey(event)) return
    if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
      event.accepted = true
      field.accepted()
      field.editingFinished()
      return
    }
    if (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab) {
      event.accepted = true
      var next = field.nextItemInFocusChain(event.key === Qt.Key_Tab && !(event.modifiers & Qt.ShiftModifier))
      if (next && next !== field) next.forceActiveFocus(Qt.TabFocusReason)
      return
    }
    if (field.password && (event.matches(StandardKey.Copy) || event.matches(StandardKey.Cut)
                           || event.matches(StandardKey.SelectAll))) {
      event.accepted = true
    }
  }

  // A password field never holds a selection, so its text can never reach the
  // clipboard or the primary selection. Runs before the edit control publishes
  // a selection.
  onSelectionStartChanged: field._dropPasswordSelection()
  onSelectionEndChanged: field._dropPasswordSelection()
  onPasswordChanged: field._dropPasswordSelection()
  function _dropPasswordSelection() {
    if (field.password && field.selectionStart !== field.selectionEnd) field.deselect()
  }

  onTextChanged: field._enforce()
  onMaximumLengthChanged: field._enforce()
  function _enforce() {
    if (field._fixing) return
    field._fixing = true
    var t = field.text
    var i = t.search(/[\r\n\t\v\f\u0085\u2028\u2029]/)
    while (i !== -1) {
      field.remove(i, i + 1)
      field.insert(i, " ")
      t = field.text
      i = t.search(/[\r\n\t\v\f\u0085\u2028\u2029]/)
    }
    if (field.rejectPattern) {
      var re = new RegExp(field.rejectPattern.source)
      var m = re.exec(field.text)
      while (m) {
        field.remove(m.index, m.index + m[0].length)
        m = re.exec(field.text)
      }
    }
    var max = Math.max(0, field.maximumLength)
    if (field.length > max) {
      // Drop what was just added before the cursor; otherwise cut the end.
      var excess = field.length - max
      var end = field.cursorPosition
      if (end >= excess) field.remove(end - excess, end)
      else field.remove(max, field.length)
    }
    field._fixing = false
  }

  onCursorRectangleChanged: field._keepCursorVisible()
  onWidthChanged: field._keepCursorVisible()
  onContentWidthChanged: field._keepCursorVisible()
  onBaseLeftPaddingChanged: field._keepCursorVisible()
  onBaseRightPaddingChanged: field._keepCursorVisible()
  Component.onCompleted: field._keepCursorVisible()
  function _keepCursorVisible() {
    var view = field.width - field.baseLeftPadding - field.baseRightPadding
    if (view <= 0) {
      field._scroll = 0
      if (field.leftPadding !== field.baseLeftPadding) field.leftPadding = field.baseLeftPadding
      return
    }
    var cx = field.cursorRectangle.x - field.leftPadding // cursor x in the text's own coordinates
    var s = field._scroll
    if (cx - s < 0) s = cx
    else if (cx - s > view - 1) s = cx - view + 1
    s = Math.max(0, Math.min(s, Math.max(0, field.contentWidth - view + 1)))
    field._scroll = s
    var pad = field.baseLeftPadding - s
    if (field.leftPadding !== pad) field.leftPadding = pad
  }

  // Password dots, one per character, centred on that character's cell.
  Repeater {
    model: field.password ? field.length : 0
    delegate: Rectangle {
      required property int index
      readonly property rect cell: { field.text; field.leftPadding; field.width; return field.positionToRectangle(index) }
      readonly property rect nextCell: { field.text; field.leftPadding; field.width; return field.positionToRectangle(index + 1) }
      width: Math.max(4, Math.round(field.font.pixelSize * 0.42))
      height: width
      radius: width / 2
      color: field.foreground
      x: (cell.x + nextCell.x) / 2 - width / 2
      y: cell.y + cell.height / 2 - height / 2
    }
  }

  readonly property alias editMenu: editMenu
  QQC.ContextMenu.menu: editMenu

  QQC.Menu {
    id: editMenu
    popupType: QQC.Popup.Item

    QQC.MenuItem {
      text: "Undo"
      enabled: !field.readOnly && field.canUndo
      onTriggered: field.undo()
    }
    QQC.MenuItem {
      text: "Redo"
      enabled: !field.readOnly && field.canRedo
      onTriggered: field.redo()
    }
    QQC.MenuSeparator {}
    QQC.MenuItem {
      text: "Cut"
      enabled: !field.readOnly && !field.password && field.selectedText.length > 0
      onTriggered: field.cut()
    }
    QQC.MenuItem {
      text: "Copy"
      enabled: !field.password && field.selectedText.length > 0
      onTriggered: field.copy()
    }
    QQC.MenuItem {
      text: "Paste"
      enabled: !field.readOnly && !paster.pending
      onTriggered: paster.request(false)
    }
    QQC.MenuItem {
      text: "Delete"
      enabled: !field.readOnly && field.selectedText.length > 0
      onTriggered: field.remove(field.selectionStart, field.selectionEnd)
    }
    QQC.MenuSeparator {}
    QQC.MenuItem {
      text: "Select All"
      enabled: !field.password && field.length > 0
      onTriggered: field.selectAll()
    }
  }

  BoundedPaste { id: paster }
}
