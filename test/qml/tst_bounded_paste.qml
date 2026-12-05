import QtQuick
import QtTest
import Quickshell.Io
import "../.."

// Headless check of the real BoundedTextField.qml / BoundedPaste.qml with the
// shell's modules stubbed (test/qml/stubs): every native paste path is
// intercepted, nothing touches the clipboard synchronously, and the bounded
// reader's result is inserted at the cursor within maximumLength.
// Run: QT_QPA_PLATFORM=offscreen qmltestrunner -import test/qml/stubs -input test/qml/tst_bounded_paste.qml
Item {
  id: top
  width: 400
  height: 300

  // Puts text on the real (in-process) clipboard, so a native paste would
  // have something to insert.
  TextInput { id: source; visible: false }

  BoundedTextField {
    id: field
    y: 10
    width: 300
    height: 30
    maximumLength: 12
  }

  BoundedTextField {
    id: ownKeys
    y: 60
    width: 300
    height: 30
    property var otherKeys: []
    Keys.onPressed: function(event) {
      if (ownKeys.handlePasteKey(event)) return
      otherKeys = otherKeys.concat([event.key])
    }
  }

  TestCase {
    name: "BoundedPaste"
    when: windowShown

    function lastProcess() {
      return StubIo.started.length > 0 ? StubIo.started[StubIo.started.length - 1] : null
    }

    function init() {
      StubIo.reset()
      source.text = "NATIVE-CLIPBOARD"
      source.selectAll()
      source.copy()
      field.readOnly = false
      field.enabled = true
      field.maximumLength = 12
      field.text = ""
      field.forceActiveFocus()
    }

    function finishAll() {
      // Leave no reader pending between tests.
      for (var i = 0; i < StubIo.started.length; i++) {
        if (StubIo.started[i].running) StubIo.started[i].finish('{"ok": false, "reason": "empty"}', 0)
      }
    }

    function cleanup() {
      finishAll()
    }

    function test_ctrl_v_is_bounded_and_async() {
      keySequence(StandardKey.Paste)
      compare(field.text, "", "native paste must not run")
      compare(StubIo.started.length, 1)
      var cmd = lastProcess().command
      verify(cmd.indexOf("--max-bytes") !== -1 && cmd[cmd.indexOf("--max-bytes") + 1] === "16384")
      verify(cmd.indexOf("--timeout") !== -1 && cmd[cmd.indexOf("--timeout") + 1] === "2")
      verify(cmd.indexOf("--primary") === -1)
      verify(String(cmd[3]).match(/clipboard\.py$/))
      lastProcess().finish('{"ok": true, "text": "hello"}', 0)
      compare(field.text, "hello")
    }

    function test_ctrl_v_and_shift_insert_keys() {
      keyClick(Qt.Key_V, Qt.ControlModifier)
      compare(field.text, "")
      compare(StubIo.started.length, 1)
      lastProcess().finish('{"ok": true, "text": "a"}', 0)
      keyClick(Qt.Key_Insert, Qt.ShiftModifier)
      compare(field.text, "a")
      compare(StubIo.started.length, 2)
      lastProcess().finish('{"ok": true, "text": "b"}', 0)
      compare(field.text, "ab")
    }

    function test_replaces_selection_at_cursor() {
      field.text = "abcdef"
      field.select(1, 3)
      keySequence(StandardKey.Paste)
      lastProcess().finish('{"ok": true, "text": "XY"}', 0)
      compare(field.text, "aXYdef")
    }

    function test_cut_to_maximum_length() {
      field.text = "abcdefghij"
      field.cursorPosition = 10
      keySequence(StandardKey.Paste)
      lastProcess().finish('{"ok": true, "text": "12345"}', 0)
      compare(field.text, "abcdefghij12")
    }

    function test_refused_results_insert_nothing() {
      var reasons = ["too_large", "timeout", "not_text", "unavailable", "empty"]
      for (var i = 0; i < reasons.length; i++) {
        keySequence(StandardKey.Paste)
        lastProcess().finish('{"ok": false, "reason": "' + reasons[i] + '"}', 0)
        compare(field.text, "", reasons[i])
      }
      keySequence(StandardKey.Paste)
      lastProcess().finish("garbage", 1)
      compare(field.text, "")
    }

    function test_one_read_at_a_time() {
      keySequence(StandardKey.Paste)
      keySequence(StandardKey.Paste)
      compare(StubIo.started.length, 1)
    }

    function test_middle_click_reads_primary_selection() {
      field.text = "abc"
      mouseClick(field, 5, field.height / 2, Qt.MiddleButton)
      compare(field.text, "abc", "native primary-selection paste must not run")
      compare(StubIo.started.length, 1)
      verify(lastProcess().command.indexOf("--primary") !== -1)
      lastProcess().finish('{"ok": true, "text": "Z"}', 0)
      verify(field.text.indexOf("Z") !== -1)
      compare(field.text.length, 4)
    }

    function test_context_menu_paste_is_bounded() {
      mouseClick(field, 20, field.height / 2, Qt.RightButton)
      tryCompare(field.editMenu, "opened", true)
      var paste = null
      for (var i = 0; i < field.editMenu.count; i++) {
        var item = field.editMenu.itemAt(i)
        if (item && item.text === "Paste") paste = item
      }
      verify(paste !== null)
      paste.triggered()
      compare(field.text, "", "native paste must not run")
      compare(StubIo.started.length, 1)
      lastProcess().finish('{"ok": true, "text": "menu"}', 0)
      compare(field.text, "menu")
      field.editMenu.close()
    }

    function test_read_only_and_disabled_fields_never_read() {
      field.readOnly = true
      keySequence(StandardKey.Paste)
      mouseClick(field, 5, field.height / 2, Qt.MiddleButton)
      compare(StubIo.started.length, 0)
      field.readOnly = false
      field.enabled = false
      keySequence(StandardKey.Paste)
      compare(StubIo.started.length, 0)
    }

    function test_field_with_its_own_key_handler() {
      ownKeys.forceActiveFocus()
      keySequence(StandardKey.Paste)
      compare(ownKeys.text, "")
      compare(StubIo.started.length, 1, "one read, however many handlers saw the key")
      verify(ownKeys.otherKeys.indexOf(Qt.Key_V) === -1, "the paste key is consumed")
      lastProcess().finish('{"ok": true, "text": "k"}', 0)
      compare(ownKeys.text, "k")
      keyClick(Qt.Key_A)
      compare(ownKeys.text, "ka")
      verify(ownKeys.otherKeys.indexOf(Qt.Key_A) !== -1, "other keys still reach the field's own handler")
    }
  }
}
