import QtQuick
import QtQuick.Controls as QQC
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Copy of the Omarchy shell's Ui/NumberField.qml (MIT) for io.github.abdulrahmanhr.clockify.
// The only change: the SpinBox's editable input is a SingleLineEdit (a TextEdit) instead of
// a TextInput, so it never reads the clipboard on its own, and its pastes are bounded.

Column {
  id: root

  property string label: ""
  property int value: 0
  property int from: 0
  property int to: 100
  property int stepSize: 1
  property color foreground: Commons.Color.foreground
  property color accent: Commons.Color.accent
  property string fontFamily: Style.font.family
  property real fontSize: Style.font.body
  property real fieldWidth: Style.spacing.numberFieldWidth
  property bool hasCursor: false
  property bool _hovered: false
  property alias field: spin

  signal modified(int value)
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
    from: root.from
    to: root.to
    stepSize: root.stepSize
    value: root.value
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

    onValueModified: root.modified(value)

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
    // Qt 6.11/6.12.0. Only digits (and "-" when negative values are allowed)
    // are accepted; Enter or leaving the field commits the clamped value.
    contentItem: SingleLineEdit {
      id: numberEdit
      font: spin.font
      foreground: root.foreground
      selectionColor: Style.selectionFillFor(root.foreground, root.accent)
      horizontalAlignment: Qt.AlignHCenter
      readOnly: !spin.editable
      inputMethodHints: Qt.ImhFormattedNumbersOnly
      maximumLength: 9
      rejectPattern: root.from < 0 ? /[^0-9-]/ : /[^0-9]/

      function commit() {
        var v = parseInt(numberEdit.text, 10)
        if (isNaN(v)) {
          numberEdit.text = spin.displayText
          return
        }
        v = Math.max(root.from, Math.min(root.to, v))
        if (v !== spin.value) {
          spin.value = v
          root.modified(v)
        }
        if (numberEdit.text !== spin.displayText) numberEdit.text = spin.displayText
      }
      function stepBy(up) {
        numberEdit.commit()
        var before = spin.value
        if (up) spin.increase()
        else spin.decrease()
        if (spin.value !== before) root.modified(spin.value)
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
