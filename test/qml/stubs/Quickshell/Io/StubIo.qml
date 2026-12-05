pragma Singleton
import QtQuick

// Records every Process the code under test starts, so a test can finish it.
QtObject {
  property var started: []
  function reset() { started = [] }
}
