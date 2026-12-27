pragma Singleton
import QtQuick

// Test stand-in for the Quickshell singleton: records detached commands, runs nothing.
QtObject {
  property var detached: []
  function execDetached(command) { detached = detached.concat([command]) }
}
