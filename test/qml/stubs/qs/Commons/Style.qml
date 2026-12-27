pragma Singleton
import QtQuick

// Test stand-in for the shell's qs.Commons Style (only what the plugin's fields use).
QtObject {
  readonly property int cornerRadius: 0
  readonly property int normalBorderWidth: 1
  function space(px) { return px }
  readonly property QtObject spacing: QtObject {
    readonly property int controlPaddingX: 10
    readonly property int inputPaddingY: 7
    readonly property int controlPaddingY: 6
    readonly property int controlHeight: 28
    readonly property int numberFieldWidth: 120
    readonly property int md: 6
    readonly property int hairline: 1
    readonly property int xxs: 2
    readonly property int huge: 18
    readonly property int labelGap: 4
    readonly property int rowGap: 8
    readonly property int controlGap: 8
    readonly property int rowPaddingX: 10
    readonly property int popupRowHeight: 28
    readonly property int searchablePopupMinHeight: 120
    readonly property int searchableDropdownWidth: 220
  }
  readonly property QtObject font: QtObject {
    readonly property string family: "monospace"
    readonly property int body: 12
    readonly property int bodySmall: 11
    readonly property int caption: 10
  }
  function selectionFillFor(foreground, accent) { return "#8080ff" }
  function hoverFillFor(foreground, accent) { return "#eeeeee" }
  function selectedFillFor(foreground, accent) { return "#ddddff" }
  function hoverStateColor(foreground, accent) { return foreground }
  function selectedStateColor(foreground, accent) { return accent }
  function controlFill(focused, hot, foreground, accent) { return "white" }
}
