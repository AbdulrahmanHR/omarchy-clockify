pragma Singleton
import QtQuick
QtObject {
  property var detached: []
  property var screens: []
  function execDetached(c) { detached = detached.concat([c]) }
  function env(n) { return n === "OMARCHY_PATH" ? "/usr/share/omarchy" : "/nonexistent" }
}
