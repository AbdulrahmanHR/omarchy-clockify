import QtQuick

// Test stand-in for Quickshell.Io Process: nothing is run. Starting it is
// recorded in StubIo; the test ends it with finish(stdoutText, exitCode).
QtObject {
  id: proc
  property var command: []
  property bool running: false
  property QtObject stdout: null
  property QtObject stderr: null
  property bool stdinEnabled: false
  signal started()
  signal exited(int exitCode, int exitStatus)

  onRunningChanged: {
    if (running) {
      var list = StubIo.started.slice()
      list.push(proc)
      StubIo.started = list
      StubIo.commands = StubIo.commands.concat([command.slice()])
    }
  }

  function write(text) {}

  function finish(stdoutText, exitCode, stderrText) {
    if (stdout) stdout.text = stdoutText
    if (stderr) stderr.text = stderrText || ""
    running = false
    exited(exitCode, 0)
  }
}
