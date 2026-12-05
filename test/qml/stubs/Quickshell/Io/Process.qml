import QtQuick

// Test stand-in for Quickshell.Io Process: nothing is run. Starting it is
// recorded in StubIo; the test ends it with finish(stdoutText, exitCode).
QtObject {
  id: proc
  property var command: []
  property bool running: false
  property QtObject stdout: null
  signal exited(int exitCode, int exitStatus)

  onRunningChanged: {
    if (running) {
      var list = StubIo.started.slice()
      list.push(proc)
      StubIo.started = list
    }
  }

  function finish(stdoutText, exitCode) {
    if (stdout) stdout.text = stdoutText
    running = false
    exited(exitCode, 0)
  }
}
