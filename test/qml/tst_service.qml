import QtQuick
import QtTest
import Quickshell
import Quickshell.Io
import "../.."

// Headless check of Service.qml itself with Quickshell stubbed (no helper runs):
// what set-config results, other payloads and account actions do to preferences
// shown before they are saved, and the Pomodoro switch, countdown and timer
// changes. The function-level cases are in test/test_service.py.
// Run: QT_QPA_PLATFORM=offscreen qmltestrunner -import test/qml/stubs -input test/qml/tst_service.qml
Item {
  Service { id: service }

  TestCase {
    name: "Service"

    function payload(over) {
      return JSON.stringify(Object.assign({
        ok: true, configured: true, authSource: "api-key", userId: "u1", workspaceId: "w1", fullLoaded: true,
        projects: [{ id: "p1", name: "Alpha" }], recentEntries: [{ id: "e1" }],
        panelWidth: 600, dailyTargetHours: 7.5, pomodoroEnabled: true, hourlyRequestLimit: 100, pendingCount: 2
      }, over || {}))
    }

    // Let the boot-time cache read (the only automatic one off the primary monitor) finish.
    function initTestCase() {
      service.isPrimaryMonitor = false
      service.helperPath = "/nonexistent/clockify.py"
      tryVerify(function() { return StubIo.started.length === 1 })
      lastProcess().finish("", 1)
    }

    function cleanup() {
      for (var i = 0; i < StubIo.started.length; i++)
        if (StubIo.started[i].running) StubIo.started[i].finish("", 1)
    }

    function init() {
      service.stopPomodoro()
      service.applyPayload(payload())
      service.lastError = ""
      StubIo.reset()
      Quickshell.detached = []
    }

    function lastProcess() { return StubIo.started[StubIo.started.length - 1] }

    function test_defaults() {
      compare(service.pomodoroEnabled, true)
      compare(service.readOnly, false)
      verify(!("pendingSummary" in service))
    }

    function test_read_only_follows_the_session() {
      service.applyPayload(payload({ authSource: "desktop-app" }))
      compare(service.readOnly, true)
      service.applyPayload(payload())
      compare(service.readOnly, false)
    }

    function test_failed_save_restores_and_reports_data() {
      return [
        { tag: "refused", out: '{"ok": false, "error": "disk full", "panelWidth": 560, "pendingCount": 0, "configured": false}', code: 0, err: "", text: "disk full" },
        { tag: "crashed", out: "", code: 1, err: "Traceback boom", text: "Traceback boom" },
        { tag: "garbage", out: "not json", code: 0, err: "", text: "Could not read" },
        { tag: "silent", out: "", code: 0, err: "", text: "returned nothing" },
        { tag: "no result", out: "{}", code: 0, err: "", text: "no reason" }
      ]
    }
    function test_failed_save_restores_and_reports(row) {
      service.panelWidth = 800 // as Panel does before it saves
      service.hourlyRequestLimit = 5
      service.saveConfig({ panelWidth: 800 })
      lastProcess().finish(row.out, row.code, row.err)
      compare(service.panelWidth, 600)
      compare(service.hourlyRequestLimit, 100)
      verify(service.lastError.indexOf("Settings not saved: ") === 0 && service.lastError.indexOf(row.text) !== -1, service.lastError)
      compare(service.configured, true)
      compare(service.projects.length, 1)
      compare(service.recentEntries.length, 1)
      compare(service.pendingCount, 2, "account and queue state is untouched")

      service.panelWidth = 700
      service.saveConfig({ panelWidth: 700 })
      lastProcess().finish(payload({ panelWidth: 700 }), 0)
      compare(service.panelWidth, 700)
      compare(service.lastError, "", "the next successful save clears it")
    }

    function test_successful_save_keeps_another_error() {
      service.lastError = "Could not stop the timer"
      service.saveConfig({ panelWidth: 700 })
      lastProcess().finish(payload({ panelWidth: 700 }), 0)
      compare(service.lastError, "Could not stop the timer")
    }

    function test_queue_goes_on_after_a_failed_save() {
      service.saveConfig({ panelWidth: 700 })
      service.saveConfig({ panelHeight: 700 })
      compare(StubIo.started.length, 1)
      lastProcess().finish("", 1, "boom")
      compare(StubIo.started.length, 2)
      verify(lastProcess().command.indexOf("--panel-height") !== -1)
      lastProcess().finish(payload(), 0)
    }

    function test_only_a_later_save_clears_the_error() {
      service.saveConfig({ panelWidth: 700 })
      service.saveConfig({ panelHeight: 700 })
      service.start("x", "", "", [], false) // issued before the failure too
      lastProcess().finish("", 1, "boom")
      lastProcess().finish(payload(), 0)
      verify(lastProcess().command.indexOf("start") !== -1)
      lastProcess().finish(payload(), 0)
      verify(service.lastError.indexOf("Settings not saved: boom") === 0, service.lastError)
      service.refresh(false, true)
      lastProcess().finish(payload(), 0)
      verify(service.lastError.indexOf("Settings not saved: boom") === 0, "a background refresh keeps it")
      service.saveConfig({ panelWidth: 700 })
      lastProcess().finish(payload(), 0)
      compare(service.lastError, "")
    }

    // ---- newer local values against older results

    function test_an_older_save_does_not_undo_a_newer_value() {
      service.applyPayload(payload({ pomodoroEnabled: false }))
      service.panelWidth = 700
      service.saveConfig({ panelWidth: 700 })
      service.pomodoroEnabled = true
      service.saveConfig({ pomodoro: true })
      service.pomodoroAutoTimer = false
      service.startPomodoro()
      lastProcess().finish(payload({ panelWidth: 700, pomodoroEnabled: false }), 0)
      compare(service.pomodoroEnabled, true)
      compare(service.pomodoroRunning, true)
      lastProcess().finish(payload({ panelWidth: 700, pomodoroEnabled: true, pomodoroAutoTimer: false }), 0)
      compare(service.pomodoroRunning, true)
      compare(service.panelWidth, 700)
    }

    function test_quick_steps_all_count() {
      for (var i = 0; i < 10; i++) {
        service.panelWidth += 20
        service.saveConfig({ panelWidth: service.panelWidth })
        if (i === 2 || i === 6) lastProcess().finish(payload({ panelWidth: 600 + 20 * (i === 2 ? 1 : 2) }), 0)
      }
      compare(service.panelWidth, 800)
      for (var n = 3; n <= 10; n++) lastProcess().finish(payload({ panelWidth: 600 + 20 * n }), 0)
      compare(service.panelWidth, 800)
      compare(StubIo.started.length, 10)
    }

    function test_a_failure_in_the_middle_rolls_back_at_the_end_data() {
      return [{ tag: "last succeeds", lastFails: false }, { tag: "last fails", lastFails: true }]
    }
    function test_a_failure_in_the_middle_rolls_back_at_the_end(row) {
      service.panelWidth = 700; service.saveConfig({ panelWidth: 700 })
      service.dailyTargetHours = 9; service.saveConfig({ dailyTargetHours: 9 })
      service.hourlyRequestLimit = 50; service.saveConfig({ hourlyRequestLimit: 50 })
      lastProcess().finish(payload({ panelWidth: 700 }), 0)
      lastProcess().finish("", 1, "boom")
      compare(service.hourlyRequestLimit, 50, "still waiting to be saved")
      if (row.lastFails) lastProcess().finish("", 1, "again")
      else lastProcess().finish(payload({ panelWidth: 700, hourlyRequestLimit: 50 }), 0)
      compare(service.panelWidth, 700)
      compare(service.dailyTargetHours, 7.5)
      compare(service.hourlyRequestLimit, row.lastFails ? 100 : 50)
      verify(service.lastError.indexOf("Settings not saved") === 0)
    }

    function test_other_payloads_do_not_undo_a_waiting_value() {
      service.start("x", "", "", [], false)
      service.panelWidth = 700
      service.saveConfig({ panelWidth: 700 })
      lastProcess().finish(payload(), 0) // the start's snapshot, read before the save
      compare(service.panelWidth, 700)
      lastProcess().finish(payload({ panelWidth: 700 }), 0)
      compare(service.panelWidth, 700)

      service.refresh(false, true)
      var status = lastProcess()
      service.panelWidth = 720
      service.saveConfig({ panelWidth: 720 })
      status.finish(payload({ panelWidth: 700 }), 0)
      compare(service.panelWidth, 720, "a refresh from before the save is dropped")
      lastProcess().finish(payload({ panelWidth: 720 }), 0)
      status.finish(payload({ panelWidth: 700 }), 0)
      compare(service.panelWidth, 720)

      service.saveKey("k")
      var key = lastProcess()
      service.panelWidth = 740
      service.saveConfig({ panelWidth: 740 })
      compare(lastProcess(), key, "a save waits for the key check")
      key.finish(payload({ panelWidth: 720 }), 0)
      compare(service.panelWidth, 740)
      verify(lastProcess().command.indexOf("set-config") !== -1)
      lastProcess().finish(payload({ panelWidth: 740 }), 0)
      compare(service.panelWidth, 740)
    }

    // ---- account actions overtaking saves

    function test_account_action_restores_dropped_saves_data() {
      return [{ tag: "saveKey" }, { tag: "connectDesktop" }, { tag: "clearKey" }]
    }
    function test_account_action_restores_dropped_saves(row) {
      // Only queued behind another action: dropped, back at once.
      service.start("x", "", "", [], false)
      var first = lastProcess()
      service.panelWidth = 800
      service.saveConfig({ panelWidth: 800 })
      service[row.tag]("k")
      compare(service.panelWidth, 600)
      first.finish(payload(), 0)
      if (lastProcess().running) lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "no"}', 0)
      compare(service.panelWidth, 600)

      // One running (it fails), one queued behind it.
      service.panelWidth = 800
      service.saveConfig({ panelWidth: 800 })
      first = lastProcess()
      service.dailyTargetHours = 9
      service.saveConfig({ dailyTargetHours: 9 })
      service[row.tag]("k")
      first.finish("", 1, "boom")
      compare(service.panelWidth, 600)
      compare(service.dailyTargetHours, 7.5)
      if (lastProcess().running) lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "no"}', 0)

      // The running one succeeds: what it saved is shown, the dropped one is not.
      service.panelWidth = 800
      service.saveConfig({ panelWidth: 800 })
      first = lastProcess()
      service.dailyTargetHours = 9
      service.saveConfig({ dailyTargetHours: 9 })
      service[row.tag]("k")
      first.finish(payload({ panelWidth: 800 }), 0)
      compare(service.panelWidth, 800)
      compare(service.dailyTargetHours, 7.5)
    }

    function test_a_second_key_is_written_too() {
      service.saveKey("k1")
      var key = lastProcess()
      key.started()
      key.finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "no"}', 0)
      service.saveKey("k2")
      verify(key.stdinEnabled)
      key.started()
      verify(!key.stdinEnabled)
    }

    // A status read during the key check could finish last and show the old account or old values.
    function test_no_refresh_during_the_key_check() {
      service.saveKey("k1")
      var key = lastProcess(), before = StubIo.started.length
      service.refresh(true)
      service.refreshFromCache()
      compare(StubIo.started.length, before)
      key.finish(payload(), 0)
      service.refresh(true)
      compare(StubIo.started.length, before + 1)
      compare(lastProcess().command[2], "status")
    }

    // ---- Pomodoro timer changes while the helper is busy

    function sent() { return lastProcess().command[2] }
    function focusOn(id) {
      service.applyPayload(payload({ pomodoroAutoTimer: true, running: id ? { id: id } : null }))
      service.pomodoroPhase = "work"
      service.pomodoroSecondsLeft = 600
      service.pomodoroRunning = true
    }

    function test_skip_twice_starts_after_the_stop_returns() {
      focusOn("A")
      service.skipPomodoroPhase()
      compare(sent(), "stop")
      service.skipPomodoroPhase()
      compare(service.pomodoroPhase, "work")
      compare(StubIo.started.length, 1)
      lastProcess().finish(payload(), 0)
      compare(StubIo.started.length, 2)
      compare(sent(), "start")
      lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "offline"}', 0)
      compare(StubIo.started.length, 2, "a failed start is not tried again")
    }

    function test_a_failed_stop_is_not_tried_again() {
      focusOn("A")
      service.skipPomodoroPhase()
      lastProcess().finish("", 1, "boom")
      compare(service.running.id, "A")
      compare(StubIo.started.length, 1)
      service.skipPomodoroPhase()
      compare(StubIo.started.length, 1, "already timing")
    }

    function test_focus_end_during_a_save_stops_the_timer_afterwards() {
      focusOn("A")
      service.saveConfig({ panelWidth: 600 })
      service.pomodoroSecondsLeft = 1
      service._pomodoroTick()
      compare(service.pomodoroPhase, "break")
      compare(StubIo.started.length, 1)
      lastProcess().finish(payload(), 0)
      compare(sent(), "stop")
      compare(lastProcess().command[lastProcess().command.indexOf("--expected-id") + 1], "A")
      lastProcess().finish(payload(), 0)
      compare(StubIo.started.length, 2)
    }

    function test_focus_end_never_stops_a_timer_started_since() {
      focusOn("A")
      service.saveConfig({ panelWidth: 600 })
      service.skipPomodoroPhase()
      service.start("mine", "", "", [], false)
      lastProcess().finish(payload(), 0)
      compare(sent(), "start")
      lastProcess().finish(payload({ running: { id: "B" } }), 0)
      compare(StubIo.started.length, 2)
      compare(service.running.id, "B")
    }

    function test_focus_end_with_its_own_start_on_the_way_stops_that_entry() {
      focusOn("")
      service.startPomodoro()
      compare(sent(), "start")
      service.skipPomodoroPhase()
      compare(service.pomodoroPhase, "break")
      lastProcess().finish(payload({ running: { id: "N" } }), 0)
      compare(sent(), "stop")
      compare(lastProcess().command[lastProcess().command.indexOf("--expected-id") + 1], "N")
      lastProcess().finish(payload(), 0)
      compare(StubIo.started.length, 2)
    }

    function test_a_waiting_change_is_dropped_when_it_no_longer_applies_data() {
      return [
        { tag: "session stopped", act: function() { service.stopPomodoro() } },
        { tag: "feature off", act: function() { service.pomodoroEnabled = false; service.pomodoroEnabled = true } },
        { tag: "sync off", act: function() { service.pomodoroAutoTimer = false; service.saveConfig({ pomodoroAutoTimer: false }) } },
        { tag: "read-only", act: function() { service.authSource = "desktop-app" } },
        { tag: "signed out", act: function() { service.configured = false } }
      ]
    }
    function test_a_waiting_change_is_dropped_when_it_no_longer_applies(row) {
      focusOn("A")
      service.saveConfig({ panelWidth: 600 })
      service.skipPomodoroPhase()
      row.act()
      for (var i = 0; i < 3 && lastProcess().running; i++)
        lastProcess().finish(payload({ pomodoroAutoTimer: row.tag !== "sync off" }), 0)
      for (i = 0; i < StubIo.started.length; i++) verify(StubIo.started[i].command[2] !== "stop")
      compare(service.running.id, "A")
      service.configured = true
      service.authSource = "api-key"
      service.saveConfig({ panelWidth: 600 })
      lastProcess().finish(payload(), 0)
      compare(sent(), "set-config", "and it is forgotten")
    }

    function test_turning_pomodoro_off_stops_the_session() {
      service.pomodoroAutoTimer = false
      service.startPomodoro()
      verify(service.pomodoroRunning)
      service.pomodoroEnabled = false // the checkbox
      verify(!service.pomodoroRunning)
      compare(service.pomodoroSecondsLeft, 0)
      service.startPomodoro()
      verify(!service.pomodoroRunning, "off means Start does nothing")

      service.applyPayload(payload())
      service.pomodoroAutoTimer = false
      service.startPomodoro()
      verify(service.pomodoroRunning)
      service.applyPayload(payload({ pomodoroEnabled: false }))
      verify(!service.pomodoroRunning, "a payload turns it off too")
    }

    function test_countdown_end_of_break_starts_the_timer() {
      service.applyPayload(payload({ pomodoroAutoTimer: true }))
      service.pomodoroPhase = "break"
      service.pomodoroSecondsLeft = 1
      service.pomodoroRunning = true
      tryCompare(service, "pomodoroPhase", "work", 3000)
      compare(StubIo.started.length, 1)
      verify(lastProcess().command.indexOf("start") !== -1)
      lastProcess().finish(payload(), 0)
    }
  }
}
