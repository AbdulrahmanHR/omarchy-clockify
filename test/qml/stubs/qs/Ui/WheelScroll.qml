import QtQuick

// Test stand-in for the shell's qs.Ui WheelScroll.
WheelHandler {
  property Flickable flickable: null
  property real stepHeight: 0
  property PointerMoveGate gate: null
}
