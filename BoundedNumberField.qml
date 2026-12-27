import QtQuick
import QtQuick.Controls as QQC
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Copy of the Omarchy shell's Ui/NumberField.qml (MIT) for io.github.abdulrahmanhr.clockify.
// Two changes: the SpinBox's editable input is a SingleLineEdit (a TextEdit) instead of
// a TextInput, so it never reads the clipboard on its own, and its pastes are bounded; and
// `decimals` allows fractions. value, from, to, stepSize and modified(value) are always in
// real units; the int-only SpinBox inside (`field`) counts units of 10^-decimals.

Column {
  id: root

  property string label: ""
  property int decimals: 0
  property real value: 0
  property real from: 0
  property real to: 100
  property real stepSize: 1
  property color foreground: Commons.Color.foreground
  property color accent: Commons.Color.accent
  property string fontFamily: Style.font.family
  property real fontSize: Style.font.body
  property real fieldWidth: Style.spacing.numberFieldWidth
  property bool hasCursor: false
  property bool _hovered: false
  property alias field: spin
  readonly property bool inputFocused: spin.activeFocus || numberEdit.activeFocus

  readonly property int _factor: Math.pow(10, Math.max(0, root.decimals))
  readonly property int _scaledValue: root._scale(root.value)
  // Typing a value replaces the SpinBox's own binding, so later changes are pushed here.
  on_ScaledValueChanged: if (spin.value !== root._scaledValue) spin.value = root._scaledValue

  function _scale(v) { return Math.round(v * root._factor) }
  // Dividing by the power of ten gives the double closest to the decimal (81 / 10 is 8.1).
  function _unscale(n) { return n / root._factor }

  // The point as the locale writes it, when typing it back is accepted; otherwise ".".
  function _format(n, locale) {
    if (root.decimals <= 0) return Number(n).toLocaleString(locale, "f", 0) // Qt's own default
    var text = String(root._unscale(n))
    return locale.decimalPoint === "," ? text.replace(".", ",") : text
  }

  // Scaled value of typed text, NaN when it is not a number. "." and "," are both the point.
  function _parse(text) {
    if (root.decimals <= 0) return parseInt(text, 10)
    var m = /^\s*(-?)(\d*)(?:[.,](\d*))?\s*$/.exec(text)
    if (!m || (m[2] + (m[3] || "")) === "") return NaN
    return root._scale(Number(m[1] + (m[2] || "0") + "." + (m[3] || "0")))
  }

  signal modified(real value)
  signal hovered(bool on)

  spacing: Style.spacing.md

  Text {
    textFormat: Text.PlainText
    visible: root.label !== ""
    text: root.label
    color: Qt.darker(root.foreground, 1.4)
    font.family: root.fontFamily
    font.pixelSize: Style.font.bodySmall
  }

  QQC.SpinBox {
    id: spin
    width: root.fieldWidth
    implicitHeight: Math.max(Style.spacing.controlHeight, root.fontSize + Style.spacing.controlPaddingY * 2)
    from: root._scale(root.from)
    to: root._scale(root.to)
    stepSize: Math.max(1, root._scale(root.stepSize))
    value: root._scaledValue
    textFromValue: function(n, locale) { return root._format(n, locale) }
    valueFromText: function(text, locale) {
      if (root.decimals <= 0) return Number.fromLocaleString(locale, text) // Qt's own default
      var n = root._parse(text)
      return isNaN(n) ? spin.value : n
    }
    editable: true
    font.family: root.fontFamily
    font.pixelSize: root.fontSize

    readonly property bool _focused: spin.activeFocus
    readonly property bool _hot: root._hovered || root.hasCursor
    readonly property var _borderSpec: Border.controlSpec(_focused ? "focus" : (_hot ? "hover-cursor" : "normal"), root.foreground, root.accent)

    leftPadding: Border.left(_borderSpec) + Style.spacing.controlPaddingX
    rightPadding: Border.right(_borderSpec) + Style.spacing.controlPaddingX
    topPadding: Border.top(_borderSpec)
    bottomPadding: Border.bottom(_borderSpec)

    onValueModified: root.modified(root._unscale(value))

    background: BorderSurface {
      color: Style.controlFill(spin._focused, spin._hot, root.foreground, root.accent)
      borderSpec: spin._borderSpec
      radius: Style.cornerRadius

      HoverHandler {
        onHoveredChanged: {
          root._hovered = hovered
          root.hovered(hovered)
        }
      }
    }

    // A SingleLineEdit (TextEdit) instead of the shell's TextInput: a writable
    // TextInput reads the whole clipboard offer on every clipboard change on
    // Qt 6.11/6.12.0. Only digits (with "-" when negative values are allowed,
    // "." and "," when decimals are) are accepted; Enter or leaving the field commits the clamped value.
    contentItem: SingleLineEdit {
      id: numberEdit
      font: spin.font
      foreground: root.foreground
      selectionColor: Style.selectionFillFor(root.foreground, root.accent)
      horizontalAlignment: Qt.AlignHCenter
      readOnly: !spin.editable
      inputMethodHints: Qt.ImhFormattedNumbersOnly
      maximumLength: 9
      rejectPattern: root.decimals > 0
        ? (root.from < 0 ? /[^0-9.,-]/ : /[^0-9.,]/)
        : (root.from < 0 ? /[^0-9-]/ : /[^0-9]/)

      function commit() {
        var v = root._parse(numberEdit.text)
        if (isNaN(v)) {
          numberEdit.text = spin.displayText
          return
        }
        v = Math.max(spin.from, Math.min(spin.to, v))
        if (v !== spin.value) {
          spin.value = v
          root.modified(root._unscale(v))
        }
        if (numberEdit.text !== spin.displayText) numberEdit.text = spin.displayText
      }
      function stepBy(up) {
        numberEdit.commit()
        var before = spin.value
        if (up) spin.increase()
        else spin.decrease()
        if (spin.value !== before) root.modified(root._unscale(spin.value))
      }

      Component.onCompleted: numberEdit.text = spin.displayText
      Connections {
        target: spin
        function onDisplayTextChanged() {
          if (numberEdit.text !== spin.displayText) numberEdit.text = spin.displayText
        }
      }
      onAccepted: numberEdit.commit()
      onActiveFocusChanged: if (!activeFocus) numberEdit.commit()
      Keys.onUpPressed: function(event) { event.accepted = true; numberEdit.stepBy(true) }
      Keys.onDownPressed: function(event) { event.accepted = true; numberEdit.stepBy(false) }
    }
  }
}
