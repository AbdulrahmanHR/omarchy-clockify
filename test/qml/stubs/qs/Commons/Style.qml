pragma Singleton
import QtQuick

// Test stand-in for the shell's qs.Commons Style (only what the plugin's fields use).
QtObject {
  readonly property int cornerRadius: 0
  readonly property QtObject spacing: QtObject {
    readonly property int controlPaddingX: 10
    readonly property int inputPaddingY: 7
    readonly property int controlPaddingY: 6
    readonly property int controlHeight: 28
    readonly property int numberFieldWidth: 120
    readonly property int md: 6
  }
  readonly property QtObject font: QtObject {
    readonly property string family: "monospace"
    readonly property int body: 12
    readonly property int bodySmall: 11
  }
  function selectionFillFor(foreground, accent) { return "#8080ff" }
  function controlFill(focused, hot, foreground, accent) { return "white" }
}
