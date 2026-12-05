import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// The plugin's text field: the shell TextField's look (padding, border,
// fill, placeholder, focus and hover states) on SingleLineEdit, which is a
// TextEdit, so no writable TextInput exists in the panel. See
// SingleLineEdit.qml for why, and for the bounded paste, the single-line
// rules, maximumLength and password masking. Set maximumLength per field.
SingleLineEdit {
  id: field

  property string placeholderText: ""
  property color accent: Commons.Color.accent
  property color selectionTint: Style.selectionFillFor(foreground, accent)
  property real horizontalPadding: Style.spacing.controlPaddingX
  property real trailingPadding: 0
  property real verticalPadding: Style.spacing.inputPaddingY
  // Panel-cursor flag, as on the shell's TextField.
  property bool hasCursor: false
  readonly property bool hovered: hover.hovered

  readonly property bool _focused: activeFocus
  readonly property bool _hot: hovered || hasCursor
  readonly property var _borderSpec: Border.controlSpec(_focused ? "focus" : (_hot ? "hover-cursor" : "normal"), field.foreground, field.accent)

  foreground: Commons.Color.foreground
  font.family: Style.font.family
  font.pixelSize: Style.font.body
  selectionColor: selectionTint
  clip: true

  baseLeftPadding: horizontalPadding + Border.left(_borderSpec)
  baseRightPadding: Math.max(horizontalPadding, trailingPadding) + Border.right(_borderSpec)
  topPadding: verticalPadding + Border.top(_borderSpec)
  bottomPadding: verticalPadding + Border.bottom(_borderSpec)

  HoverHandler { id: hover }

  BorderSurface {
    z: -1
    width: field.width
    height: field.height
    color: Style.controlFill(field._focused, field._hot, field.foreground, field.accent)
    borderSpec: field._borderSpec
    radius: Style.cornerRadius
  }

  Text {
    x: field.baseLeftPadding
    y: field.topPadding
    width: Math.max(0, field.width - field.baseLeftPadding - field.baseRightPadding)
    height: Math.max(0, field.height - field.topPadding - field.bottomPadding)
    visible: field.length === 0 && field.preeditText === ""
    text: field.placeholderText
    textFormat: Text.PlainText
    font: field.font
    color: Qt.darker(field.foreground, 1.6)
    verticalAlignment: Text.AlignVCenter
    elide: Text.ElideRight
  }
}
