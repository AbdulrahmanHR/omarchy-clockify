import QtQuick
import QtTest
import Quickshell.Io
import "../.."

// Headless check of BoundedMultiSelect with static options: selection label,
// search, keyboard toggling, and that opening it starts no process.
// Run: QT_QPA_PLATFORM=offscreen qmltestrunner -import test/qml/stubs -input test/qml/tst_multi_select.qml
Item {
  id: top
  width: 500
  height: 500

  BoundedMultiSelect {
    id: tags
    width: 220
    noSelectionText: "No tags"
    options: [{ value: "a", label: "Alpha" }, { value: "b", label: "Beta", description: "second" },
              { value: "a", label: "Duplicate" }, "gamma"]
    property var got: []
    onChanged: function(v) { got = got.concat([v]) }
  }

  TestCase {
    name: "MultiSelect"
    when: windowShown

    function init() {
      StubIo.reset()
      tags.values = []
      tags.got = []
    }
    function cleanup() { tags.close(); tryCompare(tags, "popupOpen", false) }

    function open() {
      tags.open()
      tryCompare(tags, "popupOpen", true)
      wait(20) // the search field takes focus with Qt.callLater
    }

    function test_options_are_normalized_and_follow_the_list() {
      compare(tags.resolvedOptions.map(function(o) { return o.value + ":" + o.label }), ["a:Alpha", "b:Beta", "gamma:gamma"])
      var before = tags.options
      tags.options = ["x"]
      compare(tags.resolvedOptions.length, 1)
      compare(tags.filtered.length, 1)
      tags.options = before
      compare(tags.filtered.length, 3)
    }

    function test_selection_label() {
      compare(tags.selectionLabel(), "")
      tags.values = ["b", "gone"]
      compare(tags.selectionLabel(), "Beta, gone")
    }

    function test_search_and_toggle_from_the_keyboard() {
      open()
      keyClick("s"); keyClick("e"); keyClick("c")
      compare(tags.filtered.length, 1, "descriptions are searched")
      keyClick(Qt.Key_Return)
      compare(tags.got, [["b"]])
      verify(tags.isSelected("b"))
      keyClick(Qt.Key_Backspace); keyClick(Qt.Key_Backspace); keyClick(Qt.Key_Backspace)
      compare(tags.filtered.length, 3)
      keyClick(Qt.Key_Down)
      keyClick(Qt.Key_Space)
      compare(tags.got, [["b"], ["b", "a"]])
      keyClick(Qt.Key_Space)
      compare(tags.values, ["b"])
      keyClick(Qt.Key_Escape)
      tryCompare(tags, "popupOpen", false)
    }

    function test_opening_runs_no_command() {
      open()
      compare(StubIo.started.length, 0)
      verify(!("optionsCommand" in tags))
    }
  }
}
