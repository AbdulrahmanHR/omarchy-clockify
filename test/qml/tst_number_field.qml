import QtQuick
import QtTest
import "../.."

// Headless check of BoundedNumberField: integer fields (decimals: 0), fractions
// (decimals: 2), inputFocused, and that a changed `value` always shows.
// Run: QT_QPA_PLATFORM=offscreen qmltestrunner -import test/qml/stubs -input test/qml/tst_number_field.qml
// Set LC_ALL (e.g. de_DE.UTF-8) to run it with another decimal point.
Item {
  id: top
  width: 500
  height: 400

  // As in the panel: the owner takes the new value, and may set another one later.
  property int minutes: 30
  property int limit: 1200
  property real hours: 8.1
  property var got: []
  // How a fraction must be shown: the locale's point when it can be typed back, else ".".
  readonly property string point: Qt.locale().decimalPoint === "," ? "," : "."

  function take(key, v) { top.got = top.got.concat([v]); top[key] = v }

  BoundedNumberField {
    id: whole
    from: 5; to: 500; stepSize: 5
    value: top.minutes
    onModified: function(v) { top.take("minutes", v) }
  }

  BoundedNumberField {
    id: large
    y: 60
    from: 0; to: 5000; stepSize: 5
    value: top.limit
    onModified: function(v) { top.take("limit", v) }
  }

  BoundedNumberField {
    id: fraction
    y: 120
    decimals: 2
    from: 0; to: 24; stepSize: 0.25
    value: top.hours
    onModified: function(v) { top.take("hours", v) }
  }

  BoundedNumberField {
    id: signed
    y: 180
    decimals: 1
    from: -2.5; to: 2.5; stepSize: 0.5
    property var last: null
    onModified: function(v) { last = v }
  }

  BoundedTextField { id: other; y: 240; width: 100 }

  TestCase {
    name: "NumberField"
    when: windowShown

    function init() {
      other.forceActiveFocus()
      top.minutes = 30
      top.limit = 1200
      top.hours = 8.1
      top.got = []
    }

    function edit(f) {
      f.field.contentItem.forceActiveFocus()
      f.field.contentItem.selectAll()
      return f.field.contentItem
    }

    function type(f, text) {
      var e = edit(f)
      keyClick(Qt.Key_Backspace)
      for (var i = 0; i < text.length; i++) keyClick(text[i])
      return e
    }

    // ---- decimals: 0 (each expected value is what v1.3.24 did)

    function test_whole_typing_stepping_and_clamping() {
      var e = type(whole, "7")
      compare(top.got, [], "nothing is reported while typing")
      keyClick(Qt.Key_Up)
      compare(top.got, [7, 12], "a step commits the typed value first")
      type(whole, "")
      keyClick(Qt.Key_Return)
      compare(e.text, "12", "empty text goes back")
      type(whole, "42")
      other.forceActiveFocus()
      compare(whole.field.value, 42, "leaving the field commits")
      type(whole, "999999999999")
      compare(e.text, "999999999")
      keyClick(Qt.Key_Return)
      compare(e.text, "500")
      type(whole, "2.,-5")
      compare(e.text, "25", "digits only")
      keyClick(Qt.Key_Return)
      keyClick(Qt.Key_Down)
      compare(top.got, [7, 12, 42, 500, 25, 20])
      mouseClick(whole.field.up.indicator)
      compare(top.got, [7, 12, 42, 500, 25, 20, 25])
    }

    function test_whole_group_separator_is_only_in_the_display_text() {
      var e = edit(large)
      compare(large.field.displayText, Number(1200).toLocaleString(Qt.locale(), "f", 0))
      compare(e.text, "1200")
      keyClick(Qt.Key_Return)
      compare(top.got, [], "an untouched value is not reported")
      keyClick(Qt.Key_Up)
      compare(top.got, [1205])
    }

    function test_changed_value_shows_even_after_typing() {
      type(whole, "42")
      keyClick(Qt.Key_Return)
      compare(top.minutes, 42)
      top.minutes = 30 // e.g. the save failed, or a payload brought another value
      compare(whole.field.value, 30)
      compare(whole.field.contentItem.text, "30")
      type(fraction, "9.5")
      keyClick(Qt.Key_Return)
      compare(top.hours, 9.5)
      top.hours = 7.25
      compare(fraction.field.contentItem.text, "7" + top.point + "25")
    }

    // ---- decimals: 2

    function test_fraction_shown_without_float_noise() {
      var e = fraction.field.contentItem
      var cases = [[8.1, "8.1"], [8, "8"], [7.25, "7.25"], [0.07, "0.07"], [16.4, "16.4"], [23.99, "23.99"], [0.1 + 0.2, "0.3"], [0, "0"]]
      for (var i = 0; i < cases.length; i++) {
        top.hours = cases[i][0]
        compare(e.text, cases[i][1].replace(".", top.point))
      }
      compare(top.got, [], "showing a value never reports one")
    }

    function test_every_two_place_value_is_reported_exactly() {
      for (var n = 1; n <= 2400; n++) {
        var shown = fraction._format(n, Qt.locale())
        verify(fraction._parse(shown) === n, shown)
        verify(String(fraction._unscale(n)) === String(Number((n / 100).toFixed(2))), shown)
      }
    }

    function test_fraction_accepts_both_separators_data() {
      return [
        { tag: "point", text: "8.1", value: 8.1 },
        { tag: "comma", text: "8,1", value: 8.1 },
        { tag: "trailing point", text: "8.", value: 8 },
        { tag: "leading comma", text: ",5", value: 0.5 },
        { tag: "rounded", text: "7.256", value: 7.26 },
        { tag: "letters dropped", text: "7h.5", value: 7.5 },
        { tag: "above to", text: "99.5", value: 24 }
      ]
    }
    function test_fraction_accepts_both_separators(row) {
      top.hours = 1
      type(fraction, row.text)
      keyClick(Qt.Key_Return)
      compare(top.got, [row.value])
      verify(top.got[0] === row.value)
      compare(fraction.field.contentItem.text, String(row.value).replace(".", top.point))
      top.got = []
      top.hours = 1
      type(fraction, row.text)
      other.forceActiveFocus()
      compare(top.got, [row.value], "the same when leaving the field")
      compare(top.hours, row.value)
    }

    function test_not_a_number_goes_back() {
      var texts = ["", ".", ",", "1.2.3", "1,234.5"]
      for (var i = 0; i < texts.length; i++) {
        type(fraction, texts[i])
        keyClick(Qt.Key_Return)
        compare(fraction.field.contentItem.text, "8" + top.point + "1", texts[i])
        type(fraction, texts[i])
        other.forceActiveFocus()
        compare(fraction.field.value, 810, texts[i])
      }
      compare(top.got, [])
    }

    function test_fraction_steps() {
      type(fraction, "8,")
      keyClick(Qt.Key_Up)
      compare(top.got, [8, 8.25], "a step from a half-typed value commits it first")
      keyClick(Qt.Key_Down)
      keyClick(Qt.Key_Down)
      compare(top.hours, 7.75)
      type(fraction, "23.9")
      keyClick(Qt.Key_Up)
      compare(top.hours, 24, "a step stops at the limit")
      top.got = []
      keyClick(Qt.Key_Up)
      compare(top.got, [])
      mouseClick(fraction.field.down.indicator)
      compare(top.got, [23.75], "the buttons report real units too")
    }

    function test_negative_fractions() {
      type(signed, "-1,5")
      keyClick(Qt.Key_Return)
      compare(signed.last, -1.5)
      type(signed, "-9")
      keyClick(Qt.Key_Return)
      compare(signed.last, -2.5)
      type(signed, "-0.5")
      keyClick(Qt.Key_Return)
      compare(signed.last, -0.5)
    }

    // ---- inputFocused

    function test_input_focused() {
      verify(!whole.inputFocused)
      edit(whole)
      verify(whole.inputFocused)
      verify(!fraction.inputFocused)
      edit(fraction)
      verify(!whole.inputFocused)
      verify(fraction.inputFocused)
      other.forceActiveFocus()
      verify(!fraction.inputFocused)
      fraction.field.forceActiveFocus()
      verify(fraction.inputFocused, "the SpinBox itself counts")
    }
  }
}
