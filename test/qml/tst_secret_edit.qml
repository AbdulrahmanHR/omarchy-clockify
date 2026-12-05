import QtQuick
import QtTest
import Quickshell.Io
import "../.."

// Headless check of BoundedSecretField / SecretEdit with the shell's modules
// stubbed (test/qml/stubs): input rules, editing keys, bounded paste, and that
// the key is held nowhere a Qt text control or accessibility client could read it.
// Run: QT_QPA_PLATFORM=offscreen qmltestrunner -import test/qml/stubs -input test/qml/tst_secret_edit.qml
Item {
  id: top
  width: 400
  height: 200

  BoundedSecretField {
    id: key
    y: 10
    width: 200
    maximumLength: 10
    placeholderText: "Paste key"
    property int acceptedCount: 0
    onAccepted: acceptedCount++
    property bool sawEscape: false
    Keys.onEscapePressed: sawEscape = true
  }

  BoundedSecretField {
    id: other
    y: 60
    width: 200
  }

  TestCase {
    name: "SecretEdit"
    when: windowShown

    function init() {
      StubIo.reset()
      key.clear()
      key.maximumLength = 10
      key.acceptedCount = 0
      key.sawEscape = false
      key.forceActiveFocus()
    }

    function cleanup() {
      for (var i = 0; i < StubIo.started.length; i++)
        if (StubIo.started[i].running) StubIo.started[i].finish('{"ok": false, "reason": "empty"}', 0)
    }

    function typeText(s) {
      for (var i = 0; i < s.length; i++) keyClick(s[i])
    }

    function test_typing_ascii() {
      typeText("abC-1_")
      compare(key.secret(), "abC-1_")
      compare(key.length, 6)
      compare(key.cursorPosition, 6)
    }

    function test_non_ascii_and_space_dropped() {
      typeText("a b")
      keyClick(Qt.Key_Space)
      compare(key.secret(), "ab")
      key.insert(2, "é \n\t中c")
      compare(key.secret(), "abc")
      key.insert(0, "x y")
      compare(key.secret(), "xyabc")
    }

    function test_maximum_length() {
      typeText("0123456789ABC")
      compare(key.secret(), "0123456789")
      key.maximumLength = 4
      compare(key.secret(), "0123")
      key.insert(0, "ZZ")
      compare(key.secret(), "0123")
    }

    function test_backspace_and_delete() {
      typeText("abcdef")
      keyClick(Qt.Key_Backspace)
      compare(key.secret(), "abcde")
      keyClick(Qt.Key_Left)
      keyClick(Qt.Key_Left)
      keyClick(Qt.Key_Delete)
      compare(key.secret(), "abce")
      keyClick(Qt.Key_Backspace)
      compare(key.secret(), "abe")
      compare(key.cursorPosition, 2)
      keyClick(Qt.Key_Backspace, Qt.ControlModifier)
      compare(key.secret(), "e")
      compare(key.cursorPosition, 0)
      typeText("xyz")
      keyClick(Qt.Key_Left)
      keyClick(Qt.Key_Delete, Qt.ControlModifier)
      compare(key.secret(), "xy")
    }

    function test_cursor_keys() {
      typeText("abc")
      keyClick(Qt.Key_Home)
      compare(key.cursorPosition, 0)
      keyClick(Qt.Key_Left)
      compare(key.cursorPosition, 0)
      keyClick(Qt.Key_Right)
      compare(key.cursorPosition, 1)
      typeText("Z")
      compare(key.secret(), "aZbc")
      keyClick(Qt.Key_End)
      compare(key.cursorPosition, 4)
      keyClick(Qt.Key_Right)
      compare(key.cursorPosition, 4)
      compare(key.selectionStart, key.selectionEnd, "never a selection")
    }

    function test_return_accepts_escape_does_not() {
      typeText("k")
      keyClick(Qt.Key_Return)
      keyClick(Qt.Key_Enter)
      compare(key.acceptedCount, 2)
      compare(key.secret(), "k")
      keyClick(Qt.Key_Escape)
      verify(key.sawEscape, "Escape reaches the panel's own handler")
    }

    function test_copy_cut_select_all_undo_do_nothing() {
      typeText("abc")
      keySequence(StandardKey.SelectAll)
      keySequence(StandardKey.Copy)
      keySequence(StandardKey.Cut)
      keySequence(StandardKey.Undo)
      keySequence(StandardKey.Redo)
      compare(key.secret(), "abc")
    }

    function test_tab_moves_focus() {
      keyClick(Qt.Key_Tab)
      verify(!key.activeFocus)
      compare(key.secret(), "")
    }

    function test_paste_inserts_at_cursor_within_maximum() {
      typeText("abcd")
      keyClick(Qt.Key_Left)
      keyClick(Qt.Key_Left)
      keySequence(StandardKey.Paste)
      compare(key.secret(), "abcd", "native paste must not run")
      compare(StubIo.started.length, 1)
      StubIo.started[0].finish('{"ok": true, "text": "XY"}', 0)
      compare(key.secret(), "abXYcd")
      compare(key.cursorPosition, 4)
      keyClick(Qt.Key_V, Qt.ControlModifier)
      StubIo.started[1].finish('{"ok": true, "text": "123456"}', 0)
      compare(key.secret(), "abXY1234cd", "cut to maximumLength")
    }

    function test_middle_click_paste_is_bounded() {
      typeText("ab")
      mouseClick(key, 5, key.height / 2, Qt.MiddleButton)
      compare(StubIo.started.length, 1)
      verify(StubIo.started[0].command.indexOf("--primary") !== -1)
      StubIo.started[0].finish('{"ok": true, "text": "Q"}', 0)
      compare(key.length, 3)
    }

    function test_left_click_places_cursor() {
      typeText("abcd")
      mouseClick(key, key.baseLeftPadding + 1, key.height / 2, Qt.LeftButton)
      compare(key.cursorPosition, 0)
    }

    function test_clear() {
      typeText("abc")
      key.clear()
      compare(key.secret(), "")
      compare(key.length, 0)
      compare(key.cursorPosition, 0)
    }

    function test_disabled_never_pastes() {
      key.enabled = false
      keySequence(StandardKey.Paste)
      key.enabled = true
      compare(StubIo.started.length, 0)
    }

    function test_long_secret_scrolls_to_keep_cursor_visible() {
      key.maximumLength = 200
      typeText("wwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwww")
      var cx = key.baseLeftPadding + key.cursorPosition * key._cell - key._scroll
      verify(cx <= key.width - key.baseRightPadding, "cursor at " + cx)
      keyClick(Qt.Key_Home)
      compare(key._scroll, 0)
    }

    function test_accessible_is_a_password_edit_without_the_key() {
      verify(key.Accessible.passwordEdit)
      compare(key.Accessible.role, Accessible.EditableText)
      // Qt itself reports an empty name for a passwordEdit item, so the label is not asserted.
      verify(key.Accessible.focusable)
    }

    // No Qt text control anywhere in the tree, and no string property of any item
    // carries the secret.
    function test_key_is_nowhere_a_text_control_or_a_property_could_read() {
      var secret = "SeCr3t-KEY_value"
      key.maximumLength = 64
      typeText(secret)
      compare(key.secret(), secret)
      var seen = 0
      var stack = [key]
      while (stack.length > 0) {
        var it = stack.pop()
        seen++
        verify(!("passwordCharacter" in it), "TextInput in tree: " + it)
        verify(!("textFormat" in it && "cursorDelegate" in it), "TextEdit in tree: " + it)
        verify(!("displayText" in it), "displayText on " + it)
        verify(!("inputMask" in it), "inputMask on " + it)
        verify(!(it.inputMethodComposing !== undefined), "input method item " + it)
        for (var name in it) {
          if (name === "objectName" || (it === key && name === "_secret")) continue // _secret is private, no Qt API reads it
          var v
          try { v = it[name] } catch (e) { continue }
          if (typeof v === "string") verify(v.indexOf("SeCr3t") === -1 && v.indexOf(secret) === -1, name + " on " + it)
        }
        if ("contentItem" in it && it.contentItem) stack.push(it.contentItem)
        for (var i = 0; i < it.children.length; i++) stack.push(it.children[i])
      }
      verify(seen > 5, "walked " + seen + " items")
      // Sanity: the walk would have caught a text property carrying the key.
      verify(!("text" in key))
    }
  }
}
