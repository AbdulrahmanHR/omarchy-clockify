import QtQuick
import QtQuick.Controls

// Test stand-in for the shell's qs.Ui TextField: the same Qt Quick Controls
// base type (with its stock context menu) plus the shell's extra properties.
TextField {
  property color foreground: "black"
  property color accent: "blue"
  property bool password: false
}
