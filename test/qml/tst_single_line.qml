import QtQuick
import QtTest
import "../.."

// Headless check of the TextEdit-based inputs (SingleLineEdit, BoundedTextField,
// BoundedNumberField) with the shell's modules stubbed (test/qml/stubs): no
// writable TextInput anywhere in their trees, single-line rules, maximumLength,
// and the number field's filtering and commit.
// Run: QT_QPA_PLATFORM=offscreen qmltestrunner -import test/qml/stubs -input test/qml/tst_single_line.qml
Item {
  id: top
  width: 500
  height: 400

  // Reads the in-process clipboard natively (test helper only, never plugin code).
  TextInput { id: clip; visible: false }

  BoundedTextField {
    id: field
    y: 10
    width: 200
    maximumLength: 10
    property int acceptedCount: 0
    onAccepted: acceptedCount++
  }

  BoundedTextField {
    id: wide
    y: 110
    width: 120
    maximumLength: 500
  }

  BoundedNumberField {
    id: number
    y: 160
    from: 0
    to: 500
    value: 30
    property var modifiedValues: []
    onModified: function(v) { modifiedValues = modifiedValues.concat([v]) }
  }

  function textInputsIn(item) {
    var found = []
    var stack = [item]
    while (stack.length > 0) {
      var it = stack.pop()
      // QQuickTextInput (and every TextField/SpinBox input built on it) has passwordCharacter;
      // QQuickTextEdit does not.
      if (it !== clip && ("passwordCharacter" in it)) found.push(String(it))
      if ("contentItem" in it && it.contentItem) stack.push(it.contentItem)
      for (var i = 0; i < it.children.length; i++) stack.push(it.children[i])
    }
    return found
  }

  TestCase {
    name: "SingleLine"
    when: windowShown

    function init() {
      field.text = ""
      wide.text = ""
      field.acceptedCount = 0
      field.forceActiveFocus()
    }

    function test_no_text_input_in_any_field_tree() {
      compare(textInputsIn(field), [])
      compare(textInputsIn(number), [])
      verify(!("passwordCharacter" in field))
      verify("textFormat" in field && field.textFormat === TextEdit.PlainText)
      // Sanity: the walker does find a TextInput when one is there.
      compare(textInputsIn(top).length, 0)
      verify("passwordCharacter" in clip)
    }

    function test_return_accepts_without_a_line_break() {
      keyClick(Qt.Key_A)
      keyClick(Qt.Key_Return)
      keyClick(Qt.Key_Enter)
      keyClick(Qt.Key_Return, Qt.ShiftModifier)
      compare(field.text, "a")
      compare(field.acceptedCount, 3)
    }

    function test_line_breaks_and_tabs_become_spaces() {
      field.insert(0, "a\nb\tc")
      compare(field.text, "a b c")
      field.text = "x\r\ny"
      compare(field.text, "x y", "CR LF is one break")
    }

    function test_maximum_length_for_typing_and_inserts() {
      for (var i = 0; i < 14; i++) keyClick(Qt.Key_A)
      compare(field.text, "aaaaaaaaaa")
      field.cursorPosition = 3
      field.insert(3, "ZZZ")
      compare(field.text, "aaaaaaaaaa", "an insert past the limit is dropped, the rest is kept")
      field.text = "0123456789ABC"
      compare(field.text.length, 10)
    }

    function test_no_password_mode() {
      verify(!("password" in field))
    }

    function test_long_text_scrolls_to_keep_the_cursor_visible() {
      wide.forceActiveFocus()
      for (var i = 0; i < 60; i++) keyClick(Qt.Key_W)
      verify(wide.contentWidth > wide.width)
      verify(wide.cursorRectangle.x <= wide.width, "cursor at " + wide.cursorRectangle.x)
      verify(wide.cursorRectangle.x >= 0)
      keyClick(Qt.Key_Home)
      verify(wide.cursorRectangle.x >= 0 && wide.cursorRectangle.x <= wide.width)
      compare(wide.leftPadding, wide.baseLeftPadding)
    }

    function test_tab_moves_focus() {
      keyClick(Qt.Key_Tab)
      verify(!field.activeFocus)
      compare(field.text, "")
    }

    function test_number_field_filters_and_commits() {
      var edit = number.field.contentItem
      verify(!("passwordCharacter" in edit))
      compare(edit.text, "30")
      edit.forceActiveFocus()
      edit.selectAll()
      keyClick(Qt.Key_4)
      keyClick(Qt.Key_X)
      keyClick(Qt.Key_2)
      compare(edit.text, "42")
      keyClick(Qt.Key_Return)
      compare(number.field.value, 42)
      compare(number.modifiedValues, [42])
      edit.selectAll()
      keyClick(Qt.Key_9)
      keyClick(Qt.Key_9)
      keyClick(Qt.Key_9)
      keyClick(Qt.Key_Return)
      compare(number.field.value, 500, "clamped to the range")
      compare(edit.text, "500")
      keyClick(Qt.Key_Down)
      compare(number.field.value, 499)
      compare(number.modifiedValues, [42, 500, 499])
    }
  }
}
