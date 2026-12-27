import QtQuick
// Harness: content in the test window, same content size and focus-on-open as the real one.
Item {
  id: root
  property Item anchorItem
  property QtObject bar
  property var owner: null
  property int contentWidth: 280
  property int contentHeight: 200
  property bool open: false
  property Item focusTarget: null
  default property alias contentItem: holder.children
  function fittedContentWidth(w) { return Math.round(w) }
  function fittedContentHeight(h, cap) { return Math.round(Math.min(h + 30, cap)) }
  visible: open
  parent: root.owner ? root.owner.parent : null
  width: contentWidth; height: contentHeight
  onOpenChanged: if (open && focusTarget) Qt.callLater(function() { if (root.open) root.focusTarget.forceActiveFocus() })
  Item { id: holder; width: root.contentWidth - 28; height: root.contentHeight - 28; x: 14; y: 14 }
}
