import QtQuick

// Test stand-in for Quickshell.Io StdioCollector.
QtObject {
  signal streamFinished()
  property string text: ""
  property bool waitForEnd: false
}
