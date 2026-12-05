import QtQuick
import QtQuick.Controls as QQC
import qs.Ui

// The shell's TextField with every native clipboard read replaced by the
// bounded, asynchronous paste in BoundedPaste.qml:
//   - Ctrl+V / Shift+Insert / the Paste key: caught in Keys.onPressed;
//   - right-click menu: the stock Qt menu (whose Paste calls the native,
//     synchronous paste()) is replaced by this one, whose Paste is bounded;
//   - middle-click (primary selection): caught by BoundedPaste's MouseArea.
// Qt Quick's TextInput accepts no drag-and-drop, so there is no drop path.
// maximumLength also caps typed and input-method text; set it per field.
TextField {
  id: field

  maximumLength: 256

  // For callers that declare their own Keys.onPressed.
  function handlePasteKey(event) { return paster.handleKey(event) }

  Keys.onPressed: function(event) { paster.handleKey(event) }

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
      enabled: !field.readOnly && field.selectedText.length > 0 && field.echoMode === TextInput.Normal
      onTriggered: field.cut()
    }
    QQC.MenuItem {
      text: "Copy"
      enabled: field.selectedText.length > 0 && field.echoMode === TextInput.Normal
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
      enabled: field.length > 0
      onTriggered: field.selectAll()
    }
  }

  BoundedPaste { id: paster }
}
