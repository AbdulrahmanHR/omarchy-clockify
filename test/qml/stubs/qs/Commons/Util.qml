pragma Singleton
import QtQuick

// Test stand-in for the shell's qs.Commons Util.
QtObject {
  function alpha(color, a) { return Qt.rgba(color.r, color.g, color.b, a) }
}
