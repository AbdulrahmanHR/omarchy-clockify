import QtQuick

// Test stand-in for the shell's qs.Ui BorderSurface.
Rectangle {
  property var borderSpec: null
  readonly property real borderLeft: borderSpec ? borderSpec.widths.left : 0
  readonly property real borderRight: borderSpec ? borderSpec.widths.right : 0
}
