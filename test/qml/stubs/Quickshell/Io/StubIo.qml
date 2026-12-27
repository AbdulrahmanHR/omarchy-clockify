pragma Singleton
import QtQuick

// Records every Process the code under test starts, so a test can finish it.
QtObject {
  property var started: []
  property var commands: [] // each as it was then; a Process is started many times
  function reset() { started = []; commands = [] }
}
