import QtQuick
QtObject {
  property string path: ""
  property bool watchChanges: false
  property bool printErrors: false
  property bool preload: true
  property bool blockAllReads: false
  property bool blockLoading: false
  signal loaded()
  signal loadFailed()
  signal fileChanged()
  function reload() {}
  function text() {
    if (path.indexOf("i18n") === -1) return ""
    var x = new XMLHttpRequest(); x.open("GET", "file://" + path, false)
    try { x.send(); return x.responseText } catch (e) { return "" }
  }
}
