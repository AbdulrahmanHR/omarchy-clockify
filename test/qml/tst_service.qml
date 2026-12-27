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
      service.refresh(false) // answers a refresh that is still due
      lastProcess().finish("", 1)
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

    // ---- a workspace switch that would delete unsent changes

    // As the helper answers: account fields it does not know are placeholders.
    function refusal(over) {
      return JSON.stringify(Object.assign({
        ok: false, error: "3 changes have not been sent", httpStatus: 409, configured: true, authSource: "api-key",
        workspaceId: "", workspaces: [], projects: [], recentEntries: [], running: null, fullLoaded: false,
        pendingCount: 3, pendingQueueToken: "q1", workspaceSwitchBlocked: true, workspaceSwitchTarget: "w2",
        workspaceSwitchPendingCount: 3, workspaceSwitchToken: "q1"
      }, over || {}))
    }
    function asked(over) {
      service.applyPayload(payload({ pendingCount: 3, pendingQueueToken: "q1", running: { id: "A" } }))
      service.switchWorkspace("w2")
      lastProcess().finish(refusal(over), 0)
      compare(service.discardToken, over && over.workspaceSwitchToken || "q1")
    }
    function sentArgs() { return lastProcess().command.slice(2).join(" ") }

    function test_refused_switch_asks_and_keeps_everything() {
      asked()
      compare(service.workspaceSwitchTarget, "w2")
      compare(service.discardCount, 3)
      compare(service.lastError, "3 changes have not been sent")
      compare(service.configured, true)
      compare(service.workspaceId, "w1")
      compare(service.projects.length, 1)
      compare(service.recentEntries.length, 1)
      compare(service.running.id, "A")
      compare(service.pendingCount, 3)
    }

    function test_the_answer_waits_and_names_the_queue_shown() {
      asked()
      compare(service.pendingActionArmed, false)
      service.confirmDiscard()
      compare(StubIo.started.length, 1, "too early")
      tryCompare(service, "pendingActionArmed", true, 3000)
      service.confirmDiscard()
      compare(StubIo.started.length, 2)
      compare(sentArgs(), "switch-workspace --workspace w2 --discard-queue q1")
      compare(service.discardToken, "")
      service.confirmDiscard()
      compare(StubIo.started.length, 2, "once")

      // The queue changed meanwhile: asked again, about the new one.
      lastProcess().finish(refusal({ error: "changed", pendingCount: 4, pendingQueueToken: "q2",
                                     workspaceSwitchPendingCount: 4, workspaceSwitchToken: "q2" }), 0)
      compare(service.discardToken, "q2")
      compare(service.discardCount, 4)
      compare(service.pendingActionArmed, false)
      compare(service.lastError, "changed")
      service.pendingActionArmed = true
      service.confirmDiscard()
      compare(sentArgs(), "switch-workspace --workspace w2 --discard-queue q2")
      lastProcess().finish(payload({ workspaceId: "w2", pendingCount: 0, pendingQueueToken: "" }), 0)
      compare(service.workspaceId, "w2")
      compare(service.discardToken, "")
      compare(service.lastError, "")
    }

    function test_the_same_queue_shown_again_waits_again() {
      asked()
      service.pendingActionArmed = true
      service.switchWorkspace("w3")
      compare(service.discardToken, "", "a new pick drops the question")
      compare(sentArgs(), "switch-workspace --workspace w3")
      lastProcess().finish(refusal({ workspaceSwitchTarget: "w3" }), 0)
      compare(service.workspaceSwitchTarget, "w3")
      compare(service.pendingActionArmed, false)
    }

    function test_the_question_goes_when_it_no_longer_applies_data() {
      var with3 = { pendingCount: 3, pendingQueueToken: "q1" }
      return [
        { tag: "cancel", act: function() { service.cancelDiscard() } },
        { tag: "synced", over: { pendingCount: 0, pendingQueueToken: "" } },
        { tag: "another queue", over: { pendingCount: 2, pendingQueueToken: "q9" } },
        { tag: "cleared, and a save says so", act: function() {
          service.saveConfig({ panelWidth: 600 })
          lastProcess().finish(payload({ pendingCount: 0, pendingQueueToken: "" }), 0)
        } },
        { tag: "another workspace", over: Object.assign({ workspaceId: "w3" }, with3) },
        { tag: "another user", over: Object.assign({ userId: "u2" }, with3) },
        { tag: "signed out", over: Object.assign({ configured: false, authSource: "" }, with3) }
      ]
    }
    function test_the_question_goes_when_it_no_longer_applies(row) {
      asked()
      if (row.act) row.act()
      else service.applyPayload(payload(row.over))
      compare(service.discardToken, "")
      compare(service.workspaceSwitchTarget, "")
      compare(service.lastError, "", "nor does its error stay")
      service.pendingActionArmed = true
      var before = StubIo.started.length
      service.confirmDiscard()
      compare(StubIo.started.length, before)
    }

    function test_the_question_stays_while_it_applies() {
      asked()
      service.applyPayload(payload({ pendingCount: 3, pendingQueueToken: "q1" }))
      compare(service.discardToken, "q1", "a poll")
      service.applyPayload('{"ok": false, "configured": true, "authSource": "api-key", "error": "offline"}')
      compare(service.discardToken, "q1", "a failed poll")
      service.cancelDiscard()
      compare(service.lastError, "offline", "another error is not its to clear")

      // The panel had not seen the newest queue; the next poll shows it the same one.
      asked({ pendingQueueToken: "q1", workspaceSwitchToken: "q2" })
      service.applyPayload(payload({ pendingCount: 4, pendingQueueToken: "q2" }))
      compare(service.discardToken, "q2")

      // Changes stranded from another account are not in pendingCount.
      service.applyPayload(payload({ pendingCount: 0, pendingQueueToken: "" }))
      service.switchWorkspace("w2")
      lastProcess().finish(refusal({ pendingCount: 0, pendingQueueToken: "", workspaceSwitchToken: "s1" }), 0)
      service.applyPayload(payload({ pendingCount: 0, pendingQueueToken: "" }))
      compare(service.discardToken, "s1")
      service.pendingActionArmed = true
      service.confirmDiscard()
      compare(sentArgs(), "switch-workspace --workspace w2 --discard-queue s1")
    }

    function test_a_late_refusal_does_not_ask() {
      service.switchWorkspace("w2")
      service.cancelDiscard() // the panel closed
      lastProcess().finish(refusal(), 0)
      compare(service.discardToken, "")

      service.switchWorkspace("w2")
      service.switchWorkspace("w3")
      lastProcess().finish(refusal(), 0)
      compare(service.discardToken, "", "w3 was picked since")
      compare(sentArgs(), "switch-workspace --workspace w3")
      lastProcess().finish(refusal({ workspaceSwitchTarget: "w3" }), 0)
      compare(service.workspaceSwitchTarget, "w3")
      compare(service.discardToken, "q1")
    }

    function test_other_refusals_do_not_ask() {
      service.switchWorkspace("w2")
      lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "httpStatus": 404, "error": "no such workspace"}', 0)
      compare(service.discardToken, "")
      compare(service.lastError, "no such workspace")
      compare(service.workspaceId, "w1")
      compare(service.recentEntries.length, 1)
    }

    // The switch is saved, but loading the new workspace failed.
    function switchedButNotLoaded(over) {
      return JSON.stringify(Object.assign({
        ok: false, error: "Too many requests", httpStatus: 429, rateLimited: true, configured: true, authSource: "api-key",
        userId: "", userName: "", workspaces: [], pendingCount: 0, pendingQueueToken: "", quotaUsed: 30, quotaRemaining: 0,
        quotaExhausted: true, workspaceSwitched: true, workspaceId: "w2"
      }, over || {}))
    }
    readonly property var loaded: ({ userName: "User", userEmail: "u@x", workspaces: [{ id: "w1", name: "One" }, { id: "w2", name: "Two" }],
      workspaceName: "One", running: { id: "A" }, tags: [{ id: "g1" }], clients: [{ id: "c1" }], todaySeconds: 5, weekSeconds: 6,
      monthSeconds: 7, defaultProjectId: "p1", defaultTaskId: "t1", defaultTagIds: ["g1"], loadedStartDate: "2026-01-01" })

    function test_switched_but_not_loaded_shows_the_new_workspace_data() {
      return [
        { tag: "rate limited", over: {}, limited: true, name: "Two" },
        { tag: "offline, unlisted", over: { error: "Connection lost", httpStatus: 0, rateLimited: false, workspaceId: "w9", workspaceName: "Nine" },
          limited: false, name: "Nine" }
      ]
    }
    function test_switched_but_not_loaded_shows_the_new_workspace(row) {
      service.applyPayload(payload(Object.assign({ pendingQueueToken: "q1" }, loaded)))
      var id = row.over.workspaceId || "w2"
      service.switchWorkspace(id)
      lastProcess().finish(switchedButNotLoaded(row.over), 0)
      compare([service.workspaceId, service.workspaceName], [id, row.name])
      compare([service.recentEntries.length, service.projects.length, service.tags.length, service.clients.length], [0, 0, 0, 0])
      compare([service.running, service.todaySeconds, service.weekSeconds, service.monthSeconds], [null, 0, 0, 0])
      compare([service.loadedStartDate, service.fullLoaded], ["", false])
      compare([service.defaultProjectId, service.defaultTaskId, service.defaultTagIds], ["", "", []])
      compare([service.configured, service.authSource, service.userId, service.userName, service.userEmail],
              [true, "api-key", "u1", "User", "u@x"])
      compare(service.workspaces.length, 2)
      compare([service.pendingCount, service.quotaRemaining, service.quotaExhausted], [0, 0, true])
      verify(service.lastError.indexOf(row.over.error || "Too many requests") === 0, service.lastError)
      compare(service.isRateLimited(), row.limited)

      // A failed save goes back to what is saved now, not to the old workspace's defaults.
      service.saveConfig({ panelWidth: 700 })
      lastProcess().finish("", 1, "boom")
      compare(service.defaultProjectId, "")
      service.lastError = ""

      var before = StubIo.started.length
      service.refresh(false, true)
      compare(StubIo.started.length, before + (row.limited ? 0 : 1), "the backoff holds")
      if (row.limited) service.refresh(false) // the button
      compare(sentArgs(), "status --full")
      lastProcess().finish(payload({ workspaceId: id, workspaceName: "New", projects: [{ id: "n1" }, { id: "n2" }] }), 0)
      compare([service.workspaceId, service.workspaceName, service.projects.length, service.fullLoaded], [id, "New", 2, true])
      compare([service.lastError, service.isRateLimited()], ["", false])
    }

    function test_the_picked_workspace_is_the_last_switch_on_its_way() {
      compare(service.pickedWorkspaceId, "w1")
      service.saveConfig({ panelWidth: 600 })
      service.switchWorkspace("w2")
      compare(service.pickedWorkspaceId, "w2", "queued")
      lastProcess().finish(payload(), 0)
      compare(service.pickedWorkspaceId, "w2", "running")
      service.switchWorkspace("w1")
      compare(service.pickedWorkspaceId, "w1")
      lastProcess().finish(payload({ workspaceId: "w2" }), 0)
      compare([service.workspaceId, service.pickedWorkspaceId], ["w2", "w1"])
      lastProcess().finish("", 1, "boom")
      compare(service.pickedWorkspaceId, "w2", "the one in use after a crash")
    }

    // Two quick picks: the first works, and a change queued since makes the helper refuse the second.
    function test_the_second_of_two_picks_still_asks() {
      service.switchWorkspace("w2")
      service.switchWorkspace("w3")
      lastProcess().finish(payload({ workspaceId: "w2" }), 0)
      compare(service.workspaceId, "w2")
      lastProcess().finish(refusal({ workspaceSwitchTarget: "w3" }), 0)
      compare([service.discardToken, service.workspaceSwitchTarget], ["q1", "w3"])
      service.cancelDiscard()
      service.applyPayload(payload())
      service.switchWorkspace("w2")
      service.switchWorkspace("w3")
      lastProcess().finish(switchedButNotLoaded(), 0)
      lastProcess().finish(refusal({ workspaceSwitchTarget: "w3" }), 0)
      compare(service.discardToken, "q1")
    }

    // ---- a change of credential that would delete unsent changes

    function accountRefusal(command, over) {
      return JSON.stringify(Object.assign({
        ok: false, error: "3 changes have not been sent", httpStatus: 409, configured: true, authSource: "api-key",
        workspaceId: "", workspaces: [], projects: [], recentEntries: [], running: null, pendingCount: 0, pendingQueueToken: "",
        accountChangeBlocked: command, accountChangePendingCount: 3, accountChangeToken: "s1"
      }, over || {}))
    }
    function change(command, token) {
      if (command === "set-key") service.saveKey("k", token)
      else service[command === "clear-key" ? "clearKey" : "connectDesktop"](token)
    }
    function test_account_change_asks_before_it_is_sent_data() {
      return [{ tag: "connect-desktop" }, { tag: "clear-key" }]
    }
    function test_account_change_asks_before_it_is_sent(row) {
      service.applyPayload(payload({ pendingCount: 3, pendingQueueToken: "q1" }))
      service.rateLimitedUntilMs = Date.now() + 600000
      change(row.tag)
      compare(StubIo.started.length, 0)
      compare([service.discardFor, service.discardCount, service.discardToken], [row.tag, 3, "q1"])
      compare(service.note, "")
      service.confirmDiscard()
      compare(StubIo.started.length, 0, "too early")
      service.pendingActionArmed = true
      change(row.tag)
      compare([StubIo.started.length, service.pendingActionArmed], [0, true], "asked already")
      service.confirmDiscard()
      compare(sentArgs(), row.tag + " --discard-queue q1")
      compare(service.discardToken, "")

      // Another change was queued meanwhile.
      lastProcess().finish(accountRefusal(row.tag, { pendingCount: 4, pendingQueueToken: "q2", accountChangePendingCount: 4,
                                                     accountChangeToken: "q2" }), 0)
      compare([service.discardFor, service.discardCount, service.discardToken], [row.tag, 4, "q2"])
      compare(service.pendingActionArmed, false)
      compare(service.isRateLimited(), true, "still the same account")
      service.pendingActionArmed = true
      service.confirmDiscard()
      compare(sentArgs(), row.tag + " --discard-queue q2")
      lastProcess().finish(payload({ configured: row.tag !== "clear-key", authSource: row.tag === "clear-key" ? "" : "desktop-app",
                                     pendingCount: 0, pendingQueueToken: "" }), 0)
      compare([service.discardToken, service.lastError, service.pendingCount], ["", "", 0])
    }

    function test_account_change_without_unsent_changes_is_sent_at_once_data() {
      return [{ tag: "set-key" }, { tag: "connect-desktop" }, { tag: "clear-key" }]
    }
    function test_account_change_without_unsent_changes_is_sent_at_once(row) {
      service.applyPayload(payload({ pendingCount: 0, pendingQueueToken: "" }))
      change(row.tag)
      compare(sentArgs(), row.tag)
    }

    function test_refused_account_change_leaves_the_account_alone_data() {
      return [{ tag: "set-key" }, { tag: "connect-desktop" }, { tag: "clear-key" }]
    }
    function test_refused_account_change_leaves_the_account_alone(row) {
      service.applyPayload(payload({ pendingCount: 0, pendingQueueToken: "", running: { id: "A" } })) // it is hidden
      change(row.tag)
      var sent = lastProcess()
      service.panelWidth = 720
      service.saveConfig({ panelWidth: 720 }) // waits
      sent.finish(accountRefusal(row.tag), 0)
      compare([service.discardFor, service.discardCount, service.discardToken], [row.tag, 3, "s1"])
      compare([service.configured, service.authSource, service.workspaceId, service.userId], [true, "api-key", "w1", "u1"])
      compare([service.projects.length, service.recentEntries.length, service.running.id, service.note], [1, 1, "A", ""])
      compare(service.lastError, "3 changes have not been sent")
      verify(sentArgs().indexOf("set-config --panel-width 720") === 0, sentArgs())
      lastProcess().finish(payload({ panelWidth: 720, pendingCount: 0, pendingQueueToken: "", running: { id: "A" } }), 0)
      compare(service.panelWidth, 720)
      compare(service.discardToken, "s1", "the save does not answer it")
      service.pendingActionArmed = true
      service.confirmDiscard("k2")
      compare(sentArgs(), row.tag + " --discard-queue s1")
    }

    // On the connect screen there is no account; its polls (every 20 s) must not take the question away.
    function test_new_credential_saved_but_not_loaded_data() {
      return [
        { tag: "someone else, same workspace", command: "set-key", from: "desktop-app", to: "api-key", user: "u2", workspace: "w1", known: 0, name: "" },
        { tag: "same user, same workspace", command: "set-key", from: "desktop-app", to: "api-key", user: "u1", workspace: "w1", known: 2, name: "One" },
        { tag: "someone else, elsewhere", command: "connect-desktop", from: "api-key", to: "desktop-app", user: "u2", workspace: "w9", known: 0, name: "" }
      ]
    }
    function test_new_credential_saved_but_not_loaded(row) {
      var rejected = 0, count = function() { rejected += 1 }
      service.applyPayload(payload(Object.assign({}, loaded, { authSource: row.from, pendingCount: 0, pendingQueueToken: "" })))
      change(row.command)
      service.keyRejected.connect(count)
      lastProcess().finish(switchedButNotLoaded({ authSource: row.to, workspaceId: row.workspace, workspaceName: "", userId: row.user,
        userName: "New name", userEmail: "n@x", defaultProjectId: "d1", defaultTaskId: "d2", defaultTagIds: ["d3"],
        pendingCount: 1, pendingQueueToken: "q7" }), 0)
      service.keyRejected.disconnect(count)
      compare(rejected, 0, "the key was accepted")
      compare([service.configured, service.authSource, service.userId, service.userName, service.userEmail],
              [true, row.to, row.user, "New name", "n@x"])
      compare([service.workspaceId, service.workspaceName, service.workspaces.length], [row.workspace, row.name, row.known])
      compare([service.recentEntries.length, service.projects.length, service.tags.length, service.clients.length], [0, 0, 0, 0])
      compare([service.running, service.todaySeconds, service.fullLoaded], [null, 0, false])
      compare([service.defaultProjectId, service.defaultTaskId, service.defaultTagIds], ["d1", "d2", ["d3"]])
      compare([service.pendingCount, service.pendingQueueToken, service.quotaExhausted], [1, "q7", true])
      compare(service.isRateLimited(), true)
      verify(service.lastError.indexOf("Too many requests") === 0)
      service.saveConfig({ panelWidth: 700 })
      lastProcess().finish("", 1, "boom")
      compare(service.defaultProjectId, "d1")
    }

    function test_a_question_on_the_connect_screen_stays() {
      var out = { configured: false, authSource: "", desktopSessionExpired: true, pendingCount: 0, pendingQueueToken: "" }
      service.applyPayload(payload(out))
      service.clearKey()
      lastProcess().finish(accountRefusal("clear-key", out), 0)
      compare([service.discardFor, service.discardToken], ["clear-key", "s1"])
      service.applyPayload(payload(out))
      service.applyPayload(JSON.stringify(Object.assign({}, out, { ok: false, error: "x" })))
      compare(service.discardToken, "s1")
      service.applyPayload(payload())
      compare(service.discardToken, "", "connected elsewhere")
    }

    function test_a_late_account_refusal_does_not_ask() {
      service.applyPayload(payload({ pendingCount: 0, pendingQueueToken: "" }))
      service.clearKey()
      service.cancelDiscard()
      lastProcess().finish(accountRefusal("clear-key"), 0)
      compare(service.discardToken, "")
      service.clearKey()
      lastProcess().finish(accountRefusal("set-key"), 0)
      compare(service.discardToken, "", "not what was asked for")
    }

    function test_a_key_is_needed_to_go_on_with_a_key() {
      service.applyPayload(payload({ pendingCount: 3, pendingQueueToken: "q1" }))
      compare(service.askToDiscard("set-key"), true)
      service.pendingActionArmed = true
      service.confirmDiscard("  ")
      compare([StubIo.started.length, service.discardToken], [0, "q1"])
    }

    // ---- the CSV question

    function test_another_refusal_does_not_disable_the_overwrite_question() {
      service.exportCsv("a", "b", "", "", "", "all", "", false)
      lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "exists", "exportExists": true, "exportPath": "/tmp/r.csv"}', 0)
      compare(service.pendingExportOverwritePath, "/tmp/r.csv")
      service.deleteTag("g1")
      lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "no"}', 0)
      compare(service.pendingExportOverwritePath, "/tmp/r.csv")
      service.confirmPendingExportOverwrite()
      verify(/^export-csv .*--output .tmp.r.csv --overwrite$/.test(sentArgs()), sentArgs())
      lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "disk full"}', 0)
      compare([service.pendingExportOverwritePath, service.pendingExportRequest], ["", null])
    }

    // ---- Pomodoro timer changes while the helper is busy

    function sent() { return lastProcess().command[2] }
    function focusOn(id) {
      service.applyPayload(payload({ pomodoroAutoTimer: true, running: id ? { id: id } : null }))
      service.pomodoroPhase = "work"
      service.pomodoroSecondsLeft = 600
      service._pomodoroScope = { workspaceId: service.workspaceId, userId: service.userId }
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
      compare(timerCommands(), [])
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
      service._pomodoroScope = { workspaceId: "w1", userId: "u1" }
      service.pomodoroRunning = true
      tryCompare(service, "pomodoroPhase", "work", 3000)
      compare(StubIo.started.length, 1)
      verify(lastProcess().command.indexOf("start") !== -1)
      lastProcess().finish(payload(), 0)
    }

    // ---- Pomodoro and the idle auto-stop change timers only in the account they are meant for

    readonly property string bound: " --expected-workspace w1 --expected-user u1"
    readonly property string plainStart: "start --description  --project  --task  --tags  --no-billable"
    readonly property string refusedChange: '{"ok": false, "configured": true, "authSource": "api-key", "httpStatus": 404, "error": "no"}'
    readonly property string skipped: '{"ok": false, "configured": true, "authSource": "api-key", "httpStatus": 409, "automationSkipped": true, "error": "account changed"}'

    readonly property string offline: '{"ok": false, "configured": true, "authSource": "api-key", "httpStatus": 0, "error": "Clockify did not answer"}'

    // As the user does it; the first focus finds "running" as given.
    function startSession(running) {
      service.applyPayload(payload({ pomodoroAutoTimer: true, running: running || null }))
      service.startPomodoro()
      if (!running) lastProcess().finish(payload({ running: { id: "N" } }), 0)
      StubIo.reset()
      Quickshell.detached = []
    }
    function finishAll(out) {
      for (var i = 0; i < 6 && StubIo.started.length > 0 && lastProcess().running; i++) lastProcess().finish(out, 0)
    }
    function timerCommands() {
      return StubIo.commands.map(function(c) { return c[2] }).filter(function(c) { return c === "start" || c === "stop" })
    }
    function releaseNotes() {
      return Quickshell.detached.filter(function(c) { return String(c[c.length - 1]).indexOf("leaves timers alone until") !== -1 }).length
    }
    // Several phases more: they are announced, and no timer is touched, running or not.
    function verifyReleased(notes) {
      compare(service.pomodoroRunning, true, "the countdown goes on")
      compare(releaseNotes(), notes === undefined ? 1 : notes)
      StubIo.reset()
      var phases = Quickshell.detached.length
      for (var i = 0; i < 4; i++) {
        service.running = i < 2 ? { id: "Z" } : null
        service.skipPomodoroPhase()
        finishAll(payload())
      }
      compare(timerCommands(), [])
      compare(Quickshell.detached.length, phases + 4)
    }

    function test_automatic_changes_name_their_account_and_manual_ones_do_not() {
      service.applyPayload(payload({ pomodoroAutoTimer: true }))
      service.startPomodoro()
      compare(sentArgs(), plainStart + bound + " --only-if-idle")
      lastProcess().finish(payload({ running: { id: "N" } }), 0)
      service.skipPomodoroPhase()
      compare(sentArgs(), "stop --expected-id N" + bound)
      lastProcess().finish(payload(), 0)
      service.start("", "", "", [], false)
      compare(sentArgs(), plainStart)
      lastProcess().finish(payload({ running: { id: "N" } }), 0)
      service.stop()
      compare(sentArgs(), "stop --expected-id N")
      lastProcess().finish(payload({ running: { id: "N" } }), 0)
      service.discard()
      compare(sentArgs(), "discard --expected-id N")
    }

    function test_an_account_change_ends_automation_for_the_session_data() {
      function committed(act, out) { return function() { act(); lastProcess().finish(out, 0) } }
      function poll(out) { return function() { service.refresh(false, true); lastProcess().finish(out, 0) } }
      function switchTo(id) { service.switchWorkspace(id) }
      var w2 = payload({ workspaceId: "w2" }), out = payload({ configured: false, authSource: "", userId: "", workspaceId: "" })
      return [
        { tag: "workspace", act: committed(function() { switchTo("w2") }, w2) },
        { tag: "workspace, not loaded", act: committed(function() { switchTo("w2") }, switchedButNotLoaded()) },
        { tag: "workspace, crashed", unknown: true, act: function() { switchTo("w2"); lastProcess().finish("", 1, "boom") } },
        { tag: "workspace, garbage", unknown: true, act: committed(function() { switchTo("w2") }, "x") },
        { tag: "key, offline", unknown: true, act: committed(function() { service.saveKey("k") }, offline) },
        { tag: "workspace, server error", unknown: true, act: committed(function() { switchTo("w2") }, offline.replace(": 0", ": 503")) },
        { tag: "workspace, failed oddly", unknown: true, act: committed(function() { switchTo("w2") }, '{"ok": false, "configured": true, "authSource": "api-key", "error": "helper failed"}') },
        { tag: "away and back", act: function() {
          switchTo("w2"); switchTo("w1")
          lastProcess().finish(w2, 0); lastProcess().finish(payload(), 0)
        } },
        { tag: "key", act: committed(function() { service.saveKey("k") }, payload({ userId: "u2" })) },
        { tag: "key of the same user", act: committed(function() { service.saveKey("k") }, payload()) },
        { tag: "key, not loaded", act: committed(function() { service.saveKey("k") }, switchedButNotLoaded({ userId: "u1", workspaceId: "w1" })) },
        { tag: "desktop", act: committed(function() { service.connectDesktop() }, payload({ authSource: "desktop-app" })) },
        { tag: "disconnect", act: committed(function() { service.clearKey() }, out) },
        { tag: "switch overtaken by a refused key", act: function() {
          switchTo("w2")
          var change = lastProcess()
          service.saveKey("k")
          var key = lastProcess()
          change.finish(w2, 0) // not shown
          key.finish(refusedChange, 0)
        } },
        { tag: "poll: workspace", act: poll(w2) },
        { tag: "poll: user", act: poll(payload({ userId: "u2" })) },
        { tag: "poll: away and back", act: function() { poll(w2)(); finishAll(w2); poll(payload())() } },
        { tag: "poll: credential", act: poll('{"ok": false, "configured": true, "authSource": "desktop-app", "error": "offline"}') },
        { tag: "poll: disconnected", act: poll(out) },
        { tag: "poll: session lost", act: poll('{"ok": false, "configured": false, "authSource": "", "error": "x"}') },
        { tag: "range", act: function() { service.fetchRange("2026-12-01", "2026-12-02"); lastProcess().finish(payload({ rangeOnly: true, workspaceId: "w2" }), 0) } }
      ]
    }
    function test_an_account_change_ends_automation_for_the_session(row) {
      startSession({ id: "A" })
      service.applyPayload(payload({ pendingCount: 0, pendingQueueToken: "", running: { id: "A" } }))
      row.act()
      compare(String(Quickshell.detached[0]).indexOf("The account change could not be confirmed.") !== -1, row.unknown === true)
      compare(String(Quickshell.detached[0]).indexOf("The account or workspace changed.") !== -1, row.unknown !== true)
      wait(0) // a refresh that follows
      finishAll(payload({ workspaceId: service.workspaceId, userId: service.userId, authSource: service.authSource, configured: service.configured }))
      verifyReleased()

      // Started anew, it works in the account that is there now.
      if (!service.configured || service.readOnly) return
      service.stopPomodoro()
      service.applyPayload(payload({ workspaceId: "w3", userId: "u3" }))
      service.startPomodoro()
      compare(sentArgs(), plainStart + " --expected-workspace w3 --expected-user u3 --only-if-idle")
    }

    function test_no_note_without_auto_sync() {
      service.applyPayload(payload({ pomodoroAutoTimer: false }))
      service.startPomodoro()
      service.applyPayload(payload({ pomodoroAutoTimer: false, workspaceId: "w2" }))
      compare(releaseNotes(), 0)
      service.pomodoroAutoTimer = true
      verifyReleased(0)
    }

    function test_a_refused_account_change_leaves_the_session_alone_data() {
      return [
        { tag: "unknown workspace", act: function() { service.switchWorkspace("w2") }, out: refusedChange },
        { tag: "unsent changes", act: function() { service.switchWorkspace("w2") }, out: refusal() },
        { tag: "bad key", act: function() { service.saveKey("k") }, out: '{"ok": false, "configured": true, "authSource": "api-key", "httpStatus": 401, "error": "no"}' },
        { tag: "desktop", act: function() { service.connectDesktop() }, out: accountRefusal("connect-desktop") },
        { tag: "disconnect", act: function() { service.clearKey() }, out: accountRefusal("clear-key") }
      ]
    }
    function test_a_refused_account_change_leaves_the_session_alone(row) {
      startSession({ id: "A" })
      service.applyPayload(payload({ pendingCount: 0, pendingQueueToken: "", running: { id: "A" } }))
      row.act()
      service.skipPomodoroPhase() // focus ends before the answer
      compare(timerCommands(), [])
      lastProcess().finish(row.out, 0)
      compare(sentArgs(), "stop --expected-id A" + bound)
      lastProcess().finish(payload(), 0)
      service.skipPomodoroPhase()
      compare(sent(), "start")
      compare(releaseNotes(), 0)
    }

    function test_picking_the_workspace_in_use_changes_nothing() {
      startSession({ id: "A" })
      service.switchWorkspace("w2")
      service.switchWorkspace("w1")
      lastProcess().finish(refusedChange, 0)
      lastProcess().finish(payload({ running: { id: "A" } }), 0)
      compare(releaseNotes(), 0)
      service.skipPomodoroPhase()
      compare(sent(), "stop")
    }

    function test_a_question_before_an_account_change_is_no_change() {
      startSession({ id: "A" })
      service.applyPayload(payload({ pendingCount: 3, pendingQueueToken: "q1", running: { id: "A" } }))
      service.clearKey()
      compare([service.discardToken, StubIo.started.length], ["q1", 0])
      service.cancelDiscard()
      service.skipPomodoroPhase()
      compare(sent(), "stop")
    }

    // The change waits for the save. Issuing the account change drops it, whatever the answer.
    function test_a_waiting_change_is_dropped_by_an_account_change_data() {
      var rows = []
      ;["switch-workspace", "set-key", "connect-desktop", "clear-key"].forEach(function(command) {
        ;["stop", "start"].forEach(function(wish) {
          ;[true, false].forEach(function(refused) {
            rows.push({ tag: command + ", " + wish + (refused ? ", refused" : ""), command: command, wish: wish, refused: refused })
          })
        })
      })
      return rows
    }
    function test_a_waiting_change_is_dropped_by_an_account_change(row) {
      startSession({ id: "A" })
      var now = { pendingCount: 0, pendingQueueToken: "", running: row.wish === "stop" ? { id: "A" } : null }
      service.applyPayload(payload(now))
      if (row.wish === "start") service.pomodoroPhase = "break"
      service.saveConfig({ panelWidth: 600 })
      var save = lastProcess()
      service.skipPomodoroPhase()
      if (row.command === "switch-workspace") service.switchWorkspace("w2")
      else change(row.command)
      save.finish(payload(now), 0)
      finishAll(row.refused ? refusedChange
        : payload({ workspaceId: "w2", userId: "u2", configured: row.command !== "clear-key", running: { id: "A" } }))
      compare(timerCommands(), [])
      if (!row.refused) verifyReleased()
    }

    function test_a_phase_end_during_a_switch_does_not_reach_the_new_workspace() {
      startSession({ id: "A" })
      service.saveConfig({ panelWidth: 600 })
      service.switchWorkspace("w2") // queued
      service.skipPomodoroPhase()
      service.skipPomodoroPhase()
      service.skipPomodoroPhase()
      lastProcess().finish(payload({ running: { id: "A" } }), 0)
      compare(sent(), "switch-workspace")
      lastProcess().finish(payload({ workspaceId: "w2", running: { id: "A" } }), 0)
      compare(timerCommands(), [])
      verifyReleased()
    }

    function test_a_start_on_its_way_during_a_switch_data() {
      return [{ tag: "committed" }, { tag: "refused" }]
    }
    function test_a_start_on_its_way_during_a_switch(row) {
      service.applyPayload(payload({ pomodoroAutoTimer: true }))
      service.startPomodoro()
      service.switchWorkspace("w2")
      service.skipPomodoroPhase()
      lastProcess().finish(payload({ running: { id: "N" } }), 0)
      compare([sent(), service.running.id], ["switch-workspace", "N"])
      if (row.tag === "refused") {
        lastProcess().finish(refusedChange, 0)
        compare(sentArgs(), "stop --expected-id N" + bound)
        return
      }
      lastProcess().finish(payload({ workspaceId: "w2", running: { id: "W" } }), 0)
      compare(timerCommands(), ["start"])
      compare(service.running.id, "W")
      verifyReleased()
    }

    function test_a_start_result_is_not_taken_over_by_a_new_key() {
      service.applyPayload(payload({ pomodoroAutoTimer: true }))
      service.startPomodoro()
      var start = lastProcess()
      service.saveKey("k")
      var key = lastProcess()
      service.skipPomodoroPhase()
      key.finish(payload({ userId: "u2" }), 0)
      start.finish(payload({ running: { id: "N" } }), 0)
      compare([service.userId, service.running], ["u2", null])
      compare(timerCommands(), ["start"])
      verifyReleased()
    }

    function test_an_automatic_stop_during_a_switch_is_undone_only_in_its_own_account() {
      startSession({ id: "A" })
      service.skipPomodoroPhase()
      compare(service.running, null)
      service.switchWorkspace("w2")
      lastProcess().finish('{"ok": false, "configured": true, "authSource": "api-key", "error": "offline"}', 0)
      compare([service.workspaceId, service.running.id], ["w1", "A"])
      lastProcess().finish(switchedButNotLoaded(), 0)
      compare([service.workspaceId, service.running], ["w2", null])
      verifyReleased()

      // Its own answer says that another credential is in use.
      service.stopPomodoro()
      service.applyPayload(payload())
      startSession({ id: "A" })
      service.skipPomodoroPhase()
      lastProcess().finish(skipped.replace("api-key", "desktop-app"), 0)
      compare([service.authSource, service.running], ["desktop-app", null])
    }

    function test_a_skipped_change_is_a_short_note_and_ends_automation() {
      startSession({ id: "A" })
      service.skipPomodoroPhase()
      service.lastError = "earlier"
      lastProcess().finish(skipped, 0)
      compare([service.lastError, service.note], ["earlier", "account changed"])
      compare(service.running.id, "A", "it was not stopped")
      compare(StubIo.started.length, 1, "not tried again")
      tryCompare(service, "note", "", 5000)
      service.lastError = ""
      verifyReleased()
    }

    function test_a_timer_that_was_left_alone_is_not_stopped_data() {
      return [{ tag: "break after the answer" }, { tag: "break before the answer" }, { tag: "answer overtaken by a refused key" }]
    }
    function test_a_timer_that_was_left_alone_is_not_stopped(row) {
      var left = { automationSkipped: true, note: "left alone", running: { id: "local:X", start: "2026-12-27T10:00:00Z" } }
      service.applyPayload(payload({ pomodoroAutoTimer: true }))
      service.startPomodoro()
      if (row.tag === "break before the answer") service.skipPomodoroPhase()
      var start = lastProcess()
      if (row.tag === "answer overtaken by a refused key") {
        service.saveKey("k")
        start.finish(payload(left), 0)
        StubIo.started[1].finish(refusedChange, 0)
        service.applyPayload(payload({ running: left.running }))
      } else {
        start.finish(payload(left), 0)
        compare([service.running.id, service.note, service.lastError], ["local:X", "left alone", ""])
      }
      if (service.pomodoroPhase === "work") service.skipPomodoroPhase()
      // Sent meanwhile, it has its real ID.
      service.applyPayload(payload({ running: { id: "X", start: left.running.start } }))
      service.skipPomodoroPhase()
      service.skipPomodoroPhase()
      compare(timerCommands(), ["start"])
      compare(releaseNotes(), 0)

      // Another one that runs when focus ends is stopped, as always.
      service.applyPayload(payload({ running: { id: "Y", start: "2026-12-27T11:00:00Z" } }))
      service.skipPomodoroPhase()
      service.skipPomodoroPhase()
      compare(sentArgs(), "stop --expected-id Y" + bound)
      lastProcess().finish(payload({ running: { id: "X", start: left.running.start } }), 0)

      // So is this one in a session started while it was known to run.
      service.stopPomodoro()
      service.startPomodoro()
      service.skipPomodoroPhase()
      compare(sentArgs(), "stop --expected-id X" + bound)
    }

    function test_a_session_started_without_an_account_never_changes_timers() {
      service.applyPayload(payload({ configured: false, authSource: "", userId: "", workspaceId: "" }))
      service.startPomodoro()
      verify(String(Quickshell.detached[0]).indexOf("No Clockify account is loaded yet") !== -1)
      service.applyPayload(payload())
      verifyReleased(0)
    }

    // The panel shows no timer there, but cannot know: the helper has to look.
    function test_a_session_started_after_a_switch_that_was_not_loaded() {
      service.applyPayload(payload({ pomodoroAutoTimer: true, running: { id: "A" }, defaultProjectId: "p1" }))
      service.switchWorkspace("w2")
      lastProcess().finish(switchedButNotLoaded(), 0)
      service.startPomodoro()
      compare(sentArgs(), plainStart + " --expected-workspace w2 --expected-user u1 --only-if-idle")
      lastProcess().finish(payload({ workspaceId: "w2", automationSkipped: true, running: { id: "S" } }), 0)
      compare(service.running.id, "S")
      service.skipPomodoroPhase()
      compare(timerCommands(), ["start"])
    }

    // The timer that does it fires once a minute.
    function idleCheck() {
      for (var i = 0; i < service.resources.length; i++)
        if (service.resources[i].interval === 60000) service.resources[i].triggered()
    }
    function idleStop(id) {
      service.applyPayload(payload({ stopOnIdle: true, idleStopMin: 60, running: { id: id, start: "2020-01-01T00:00:00Z" } }))
      idleCheck()
      compare(Quickshell.detached.length, 0, "nothing is known yet")
    }
    function test_idle_auto_stop_says_what_happened_data() {
      var not = "The running timer was not stopped after 60 minutes: the account or workspace changed."
      var unsure = "Could not confirm that the running timer was stopped after 60 minutes: "
      return [
        { tag: "stopped", out: payload(), text: "Stopped running timer after 60 minutes." },
        { tag: "queued", out: payload({ queued: true, rateLimited: true }), text: "Stopped running timer after 60 minutes. The stop is saved and will sync with Clockify later." },
        { tag: "skipped", out: skipped, text: not },
        { tag: "gone", out: payload({ error: "No timer is running" }), text: unsure + "No timer is running" },
        { tag: "refused", out: refusedChange, text: unsure + "no" },
        { tag: "crashed", out: "", code: 1, text: unsure + "the Clockify helper failed" },
        { tag: "offline", out: offline, text: unsure + "Clockify did not answer. It will be tried again while the timer runs." },
        { tag: "overtaken by a new key", out: payload(), key: true, text: "Stopped running timer after 60 minutes." }
      ]
    }
    function test_idle_auto_stop_says_what_happened(row) {
      idleStop("idle " + row.tag)
      var stop = lastProcess()
      if (row.key) service.saveKey("k")
      stop.finish(row.out, row.code || 0)
      compare(Quickshell.detached.length, 1)
      compare(Quickshell.detached[0].slice(-2), ["Clockify Auto-Stop", row.text])
      idleCheck()
      idleCheck()
      compare([timerCommands().length, Quickshell.detached.length], [1, 1], "no retry at once")
    }

    function test_an_idle_auto_stop_without_an_answer_is_tried_again_later() {
      idleStop("R")
      lastProcess().finish(offline, 0)
      verify(service._autoStopRetryMs > Date.now() + 890000)
      for (var i = 2; i < 4; i++) {
        service._autoStopRetryMs = Date.now() - 1 // 15 minutes later
        idleCheck()
        idleCheck()
        compare(timerCommands().length, i)
        lastProcess().finish(i === 2 ? offline : payload(), 0)
      }
      idleCheck()
      compare([timerCommands().length, Quickshell.detached.length], [3, 1], "told once")
    }

    function test_a_skipped_change_loads_the_current_account_once() {
      startSession({ id: "A" })
      service.skipPomodoroPhase()
      service.saveConfig({ panelWidth: 600 })
      lastProcess().finish(skipped, 0)
      var save = lastProcess()
      wait(4000)
      compare(StubIo.commands.length, 2, "not while the helper is busy")
      save.finish(payload({ running: { id: "A" } }), 0)
      service.rateLimitedUntilMs = Date.now() + 600000
      wait(4000)
      compare(StubIo.commands.length, 2, "nor during the backoff")
      service.rateLimitedUntilMs = 0
      tryVerify(function() { return StubIo.commands.length === 3 })
      compare(sentArgs(), "status --full")
      lastProcess().finish(payload({ workspaceId: "w2", running: null, stopOnIdle: false }), 0)
      compare([service.workspaceId, service.running], ["w2", null])
      wait(4000)
      compare(StubIo.commands.length, 3, "once")
      service.stopPomodoro()
      service.startPomodoro()
      compare(sentArgs(), plainStart + " --expected-workspace w2 --expected-user u1 --only-if-idle")
    }

    function test_idle_auto_stop_never_waits_behind_an_account_change() {
      var old = { id: "A", start: "2020-01-01T00:00:00Z" }
      service.applyPayload(payload({ stopOnIdle: true, idleStopMin: 60, running: old }))
      service.saveKey("k")
      idleCheck()
      compare([service.running.id, Quickshell.detached.length], ["A", 0])
      lastProcess().finish(refusedChange, 0)
      compare(timerCommands(), [])
      idleCheck()
      compare(sentArgs(), "stop --expected-id A" + bound)
      service.switchWorkspace("w2")
      lastProcess().finish(skipped, 0)
      compare([service.running.id, service.lastError, service.note], ["A", "no", "account changed"])
      lastProcess().finish(payload({ workspaceId: "w2", stopOnIdle: true, idleStopMin: 60, running: { id: "B", start: old.start } }), 0)
      idleCheck()
      compare(sentArgs(), "stop --expected-id B --expected-workspace w2 --expected-user u1")
      idleCheck()
      compare(timerCommands(), ["stop", "stop"], "once each")
    }
  }
}
