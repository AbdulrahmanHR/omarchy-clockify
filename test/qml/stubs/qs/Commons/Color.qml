pragma Singleton
import QtQuick

// Test stand-in for the shell's qs.Commons Color.
QtObject {
  readonly property color foreground: "black"
  readonly property color accent: "blue"
  readonly property QtObject popups: QtObject {
    readonly property color text: "black"
    readonly property color background: "white"
    readonly property color border: "gray"
  }
}
