import QtQuick

// Test stand-in for the shell's qs.Ui PointerMoveGate.
QtObject {
  property Item referenceItem: null
  function reset() {}
  function moved(item, mouse) { return true }
}
