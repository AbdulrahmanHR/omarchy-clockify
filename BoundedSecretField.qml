import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// The plugin's API-key field: BoundedTextField's look (padding, border, fill,
// placeholder, focus and hover states) on SecretEdit, which keeps the key out
// of every Qt text control and accessible text. See SecretEdit.qml. Set
// maximumLength per field and read the key with secret().
SecretEdit {
  id: field

  property color accent: Commons.Color.accent
  property real horizontalPadding: Style.spacing.controlPaddingX
  property real verticalPadding: Style.spacing.inputPaddingY
  // Panel-cursor flag, as on the shell's TextField.
  property bool hasCursor: false
  readonly property bool hovered: hover.hovered

  readonly property bool _focused: activeFocus
  readonly property bool _hot: hovered || hasCursor
  readonly property var _borderSpec: Border.controlSpec(_focused ? "focus" : (_hot ? "hover-cursor" : "normal"), field.foreground, field.accent)

  foreground: Commons.Color.foreground
  fontFamily: Style.font.family
  fontPixelSize: Style.font.body

  baseLeftPadding: horizontalPadding + Border.left(_borderSpec)
  baseRightPadding: horizontalPadding + Border.right(_borderSpec)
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
}
