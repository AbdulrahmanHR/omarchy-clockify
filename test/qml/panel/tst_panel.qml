import QtQuick
import QtTest
import Quickshell.Io

// The real Panel.qml with the real Omarchy components, on stand-ins for Quickshell and the
// layer-shell window (test_panel.py puts them together). No helper is run: Process is a stub,
// and applyPayload() plays the helper's part. q() evaluates inside the panel.
Item {
  id: top
  width: 1100
  height: 1500
  property var p: null

  TestCase {
    id: tc
    name: "Panel"
    when: windowShown

    function q(s) { return top.p.xq(s) }
    function iso(hours) { return new Date(Date.now() + hours * 3600000).toISOString() }
    function today() { return Qt.formatDate(new Date(), "yyyy-MM-dd") }
    function entry(i, extra) {
      return Object.assign({ id: "e" + i, description: "Entry " + i, projectId: "p1", projectName: "Alpha project",
        projectColor: "#039BE5", clientName: "", taskId: "", taskName: "", tagIds: [], tagNames: [], billable: true,
        start: iso(-2 - i / 100), end: iso(-1), startLocal: "09:0" + i, endLocal: "10:00", dateIso: today(),
        dateLabel: "Today", seconds: 3600, isLocked: false }, extra || {})
    }
    function running(id, extra) {
      return Object.assign({ id: id, description: "Work", projectId: "p1", projectName: "Alpha project", taskId: "",
        tagIds: ["g1"], tagNames: ["one"], billable: true, start: iso(-1), startLocal: "10:00" }, extra || {})
    }
    function payload(extra) {
      return JSON.stringify(Object.assign({ ok: true, configured: true, authSource: "api-key", userId: "u1",
        userName: "User Name", userEmail: "", workspaceId: "w1", workspaceName: "Workspace One", fullLoaded: true,
        workspaces: [{ id: "w1", name: "Workspace One" }],
        projects: [{ id: "p1", name: "Alpha project", color: "#039BE5", clientName: "", billable: true,
                     tasks: [{ id: "t1", name: "Task 1", status: "ACTIVE" }] }],
        tags: [{ id: "g1", name: "one" }, { id: "g2", name: "two" }, { id: "g3", name: "three" }],
        clients: [{ id: "c1", name: "Client 1" }], recentEntries: [entry(1), entry(2)], running: null,
        panelWidth: 560, panelHeight: 740, refreshRequestsPerHour: 10, refreshRequestsPerHourConfigured: true,
        loadedStartDate: "2026-01-01", loadedEndDate: today(), fetchedAt: iso(0),
        quotaLimit: 100, quotaRemaining: 90, quotaUsed: 10 }, extra || {}))
    }
    function apply(extra) { q("clockify").applyPayload(payload(extra)); wait(10) }
    function endProcesses() {
      for (var round = 0; round < 6; round++)
        for (var i = 0; i < StubIo.started.length; i++)
          if (StubIo.started[i].running) StubIo.started[i].finish("", 1)
    }
    function open(extra) {
      if (top.p) top.p.destroy()
      var component = Qt.createComponent("plugin/Panel.qml")
      compare(component.status, Component.Ready, component.errorString())
      top.p = component.createObject(top)
      wait(20)
      endProcesses()
      apply(extra)
      q("clockify").lastFullRefreshMs = q("clockify").lastRefreshMs = Date.now()
      q("clockify").lastError = ""
      top.p.open()
      wait(30)
      endProcesses()
      StubIo.reset()
      tryVerify(function() { return q("keyCatcher").activeFocus })
    }
    function commands() { return StubIo.started.map(function(x) { return x.command.slice(2).join(" ") }) }
    function find(item, wanted, out) {
      out = out || []
      if (!item || item.visible === false) return out
      if (wanted(item)) out.push(item)
      for (var i = 0; i < item.children.length; i++) find(item.children[i], wanted, out)
      return out
    }
    function button(text) {
      var found = find(q("column"), function(i) { return i.clicked !== undefined && (i.text === text || i.tooltipText === text) })
      verify(found.length > 0, "no button " + text)
      return found[0]
    }
    function click(item) {
      var flick = q("panelFlick"), y = item.mapToItem(q("column"), 0, 0).y
      if (y < flick.contentY || y + item.height > flick.contentY + flick.height) {
        flick.contentY = Math.max(0, Math.min(y - 60, flick.contentHeight - flick.height))
        wait(20)
      }
      mouseClick(item)
      wait(30)
    }
    function editorField(text) {
      var found = find(q("column"), function(i) { return i.placeholderText === "Description" && i.text === text })
      return found.length > 0 ? found[0] : null
    }
    function focusEditor() {
      top.p.selectTab("history")
      wait(30)
      q("openEntryEditor")(entry(1))
      wait(30)
      var field = editorField("Entry 1")
      verify(field, "no editor")
      click(field)
      verify(field.activeFocus)
      field.cursorPosition = field.length
      return field
    }
    function keysWork() {
      verify(q("keyCatcher").activeFocus, "the panel has the keyboard")
      verify(!q("anyPopupOrInputFocused"), "keys are not blocked")
    }

    // ---- a poll while a history entry is being edited

    function test_poll_keeps_the_entry_being_typed_in() {
      open()
      var field = focusEditor()
      keyClick(Qt.Key_X)
      apply({ recentEntries: [entry(3), entry(2)], todaySeconds: 60 }) // e1 is gone
      verify(editorField("Entry 1x") === field, "same field")
      verify(field.activeFocus)
      keyClick(Qt.Key_S)
      compare(q("entryEditDesc"), "Entry 1xs")
      compare(commands(), [])
      click(button("Save"))
      compare(commands().length, 1)
      verify(commands()[0].indexOf("update-entry --id e1 --description Entry 1xs") === 0, commands()[0])
      tryVerify(function() { return find(q("column"), function(i) { return i.text === "Entry 3" }).length === 1 }, 1000, "new rows")
      keysWork()
    }

    function otherAccount(extra) {
      return Object.assign({ workspaceId: "w2", workspaceName: "Two", projects: [{ id: "q1", name: "Other project", tasks: [] }],
        recentEntries: [entry(8, { id: "z8", description: "Other 8", projectId: "q1", projectName: "Other project" })] }, extra || {})
    }
    function checkOnlyOtherAccount() {
      top.p.selectTab("history")
      tryVerify(function() { return find(q("column"), function(i) { return i.text === "Other 8" }).length === 1 }, 1000, "new rows")
      compare(find(q("column"), function(i) { return /^Entry \d/.test(i.text || "") }).length, 0, "no old rows")
      compare(find(q("column"), function(i) { return i.clicked !== undefined && i.text === "Save" }).length, 0, "no editor to save")
      compare(q("editingEntryId"), "")
      compare(top.p.entryEditors, 0)
      keysWork()
    }

    function test_another_account_closes_the_entry_editor_data() {
      return [{ tag: "workspace", over: {} }, { tag: "user, same workspace", over: { workspaceId: "w1", userId: "u2" } }]
    }
    function test_another_account_closes_the_entry_editor(data) {
      open()
      focusEditor()
      top.p.confirmDeleteId = "e2"
      apply(otherAccount(data.over)) // e.g. switched on another monitor
      compare(q("confirmDeleteId"), "")
      checkOnlyOtherAccount()
    }

    function test_another_account_does_not_turn_typing_into_hotkeys() {
      open()
      focusEditor()
      apply(otherAccount())
      keyClick(Qt.Key_S)
      keyClick(Qt.Key_4)
      compare(commands(), [])
      compare(q("activeTab"), "history")
      tryVerify(function() { return !q("hotkeyPause").running }, 3000)
      checkOnlyOtherAccount()
    }

    function test_another_account_leaves_other_fields_alone() {
      open()
      focusEditor()
      top.p.selectTab("tracker") // the entry editor stays open, unseen
      wait(30)
      var field = q("descriptionField")
      click(field)
      keyClick(Qt.Key_A)
      apply(otherAccount())
      keyClick(Qt.Key_S)
      keyClick(Qt.Key_4)
      verify(field.activeFocus)
      compare(field.text, "as4")
      compare(commands(), [])
      compare(q("activeTab"), "tracker")
      keyClick(Qt.Key_Escape)
      checkOnlyOtherAccount()
    }

    function test_switching_workspace_in_settings_closes_the_entry_editor() {
      open()
      focusEditor()
      top.p.selectTab("settings")
      wait(30)
      q("clockify").switchWorkspace("w2")
      StubIo.started[StubIo.started.length - 1].finish(payload(otherAccount()), 0)
      wait(30)
      checkOnlyOtherAccount()
    }

    function test_midnight_waits_for_the_editor_too() {
      open()
      var field = focusEditor()
      top.p.periodMode = "day"
      wait(40)
      field = editorField("Entry 1")
      click(field)
      var day = top.p.periodBounds.startIso
      q("clock").date = new Date(Date.now() + 86400000)
      wait(40)
      verify(editorField("Entry 1") === field && field.activeFocus)
      compare(top.p.periodBounds.startIso, day)
      q("closeEntryEditor")()
      tryVerify(function() { return top.p.periodBounds.startIso !== day })
    }

    function test_a_poll_does_not_answer_the_overwrite_question() {
      open()
      top.p.selectTab("history")
      q("clockify").pendingExportOverwritePath = "/tmp/report.csv"
      apply({ recentEntries: [entry(1)] })
      compare(q("historyEntries").length, 1)
      compare(q("clockify").pendingExportOverwritePath, "/tmp/report.csv")
    }

    function test_rows_follow_the_data_again_after_escape_and_close() {
      open()
      focusEditor()
      apply({ recentEntries: [entry(4)] })
      compare(q("historyEntries").length, 2)
      keyClick(Qt.Key_Escape)
      tryCompare(top.p, "entryEditors", 0)
      tryVerify(function() { return q("historyEntries").length === 1 })
      compare(q("editingEntryId"), "")
      keysWork()
      apply({ recentEntries: [entry(4), entry(5), entry(6)] })
      compare(q("historyEntries").length, 3)
      q("openEntryEditor")(entry(4))
      wait(40)
      compare(top.p.entryEditors, 1)
      top.p.close()
      wait(40)
      apply({ recentEntries: [entry(7)] })
      compare(q("historyEntries").length, 1)
      compare(top.p.entryEditors, 0)
    }

    function test_other_rows_cannot_be_changed_under_an_open_editor() {
      open()
      focusEditor()
      var writes = function(i) { return ["Continue timer", "Duplicate entry", "Delete entry"].indexOf(i.tooltipText) !== -1 }
      var shown = find(q("column"), writes)
      compare(shown.length, 6)
      verify(shown.every(function(i) { return !i.enabled }))
      keyClick(Qt.Key_Escape)
      wait(40)
      verify(find(q("column"), writes).every(function(i) { return i.enabled }))
    }

    function test_filtered_out_editor_frees_keys_and_keeps_its_draft() {
      open()
      focusEditor()
      keyClick(Qt.Key_X)
      var popup = find(q("column"), function(i) { return i.selectionLabel !== undefined })[0]
      popup.open()
      tryVerify(function() { return popup.popupOpen && top.p.entryEditorFocused })
      q("historyFilterField").text = "Entry 2" // rebuilds the rows without the editor
      tryCompare(top.p, "entryEditors", 0)
      compare(top.p.entryEditorFocused, false, "a destroyed editor blocks nothing")
      q("historyFilterField").text = ""
      tryCompare(top.p, "entryEditors", 1)
      verify(editorField("Entry 1x"))
    }

    // ---- focus never stays in something hidden

    function test_tab_change_takes_the_keyboard_out_of_a_number_field() {
      open()
      top.p.selectTab("settings")
      wait(40)
      var input = q("panelWidthField").field.contentItem
      click(input)
      input.selectAll()
      keyClick(Qt.Key_7)
      verify(input.activeFocus)
      click(button("Tracker"))
      keysWork()
      keyClick(Qt.Key_2)
      compare(top.p.activeTab, "history")
      verify(input.text.indexOf("2") === -1, input.text)
      keyClick(Qt.Key_Escape)
      compare(top.p.opened, false)
    }

    function test_mode_changes_take_the_keyboard_back_data() {
      return [
        { tag: "trackerMode", tab: "tracker", field: "descriptionField", change: function() { top.p.trackerMode = "timesheet" } },
        { tag: "manageTab", tab: "manage", field: "newProjectNameField", change: function() { top.p.manageTab = "tag" } },
        { tag: "ipc", tab: "manage", field: "manageSearchField", change: function() { top.p.selectTab("tracker") } },
        { tag: "read-only, description", tab: "tracker", field: "descriptionField", change: function() { apply({ authSource: "desktop-app" }) } },
        { tag: "read-only, new project", tab: "manage", field: "newProjectNameField", change: function() { apply({ authSource: "desktop-app" }) } }
      ]
    }
    function test_mode_changes_take_the_keyboard_back(data) {
      open()
      top.p.selectTab(data.tab)
      wait(30)
      q(data.field).forceActiveFocus()
      verify(q("anyPopupOrInputFocused"))
      data.change()
      keysWork()
      keyClick(Qt.Key_2)
      compare(top.p.activeTab, "history")
    }

    function test_entry_draft_survives_escape_on_another_tab() {
      open()
      focusEditor()
      keyClick(Qt.Key_X)
      click(button("Tracker"))
      keysWork()
      keyClick(Qt.Key_Escape)
      compare(top.p.opened, false)
      top.p.open()
      wait(30)
      keyClick(Qt.Key_2)
      wait(30)
      compare(q("editingEntryId"), "e1")
      verify(editorField("Entry 1x"), "draft")
      keyClick(Qt.Key_Escape)
      compare(q("editingEntryId"), "")
      compare(top.p.opened, true)
    }

    function test_live_editor_closed_by_a_poll_swallows_the_rest_of_the_typing() {
      open({ running: running("r1") })
      q("openRunningEditor")()
      wait(30)
      q("runEditDescField").forceActiveFocus()
      keyClick(Qt.Key_X)
      apply({ running: running("r2") })
      compare(top.p.editRunningOpen, false)
      verify(q("keyCatcher").activeFocus)
      keyClick(Qt.Key_S)
      keyClick(Qt.Key_2)
      compare(commands(), [])
      compare(top.p.activeTab, "tracker")
      wait(1100)
      keyClick(Qt.Key_2)
      compare(top.p.activeTab, "history")
    }

    function test_cancel_gives_the_keys_back() {
      open({ running: running("r1") })
      click(button("Edit Live"))
      click(q("runEditDescField"))
      verify(q("anyPopupOrInputFocused"))
      click(button("Cancel"))
      compare(top.p.editRunningId, "")
      keysWork()
      keyClick(Qt.Key_2)
      compare(top.p.activeTab, "history")
    }

    function test_open_list_in_a_live_editor_closed_by_a_poll() {
      open({ running: running("r1") })
      q("openRunningEditor")()
      wait(20)
      click(q("runEditTagsMulti"))
      tryVerify(function() { return q("runEditTagsMulti").popupOpen })
      apply({ running: running("r2") })
      keyClick(Qt.Key_S)
      keyClick(Qt.Key_Escape)
      wait(300)
      keyClick(Qt.Key_Escape)
      wait(30)
      compare(commands(), [])
      verify(!q("runEditTagsMulti").popupOpen)
      verify(q("keyCatcher").activeFocus)
    }

    // ---- API key field

    function rejectKey() {
      StubIo.started[StubIo.started.length - 1].finish(payload({ ok: false, error: "HTTP 401 bad key", authSource: "desktop-app" }), 0)
      wait(30)
      compare(q("clockify").lastError, "HTTP 401 bad key")
    }

    function test_rejected_key_never_focuses_a_hidden_field() {
      open({ authSource: "desktop-app" })
      top.p.selectTab("settings")
      wait(30)
      q("clockify").saveKey("abc")
      top.p.selectTab("tracker")
      wait(30)
      rejectKey()
      keysWork()
      keyClick(Qt.Key_4)
      compare(top.p.activeTab, "settings")
    }

    function test_key_field_is_focused_and_scrolled_into_view() {
      open({ authSource: "desktop-app", panelHeight: 500 })
      var field = q("settingsKeyField"), flick = q("panelFlick")
      var inView = function() {
        var y = field.mapToItem(flick, 0, 0).y
        return y >= 0 && y + field.height <= flick.height
      }
      top.p.selectTab("settings")
      top.p.focusKeyField() // before the tab has been laid out
      wait(30)
      verify(inView(), "same event as the tab change")
      top.p.selectTab("tracker")
      wait(30)
      click(button("Add API key"))
      tryVerify(function() { return field.activeFocus })
      verify(inView(), "after Add API key")
      top.p.releaseInput()
      flick.contentY = 0
      q("clockify").saveKey("abc")
      rejectKey()
      verify(field.activeFocus)
      verify(inView(), "after a rejected key")
    }

    // ---- Edit Live draft

    function test_tracker_tags_do_not_touch_the_live_draft() {
      open({ running: running("r1"), defaultProjectId: "p1", defaultTagIds: ["g1"] })
      q("openRunningEditor")()
      q("runEditTagsMulti").toggleValue("g2")
      compare(top.p.runEditTagIds, ["g1", "g2"])
      q("tagsMulti").toggleValue("g3")
      compare(q("clockify").running.tagIds, ["g1", "g3"])
      compare(top.p.runEditTagIds, ["g1", "g2"])
      compare(q("runEditTagsMulti").values, ["g1", "g2"])
      endProcesses()
      apply({ running: running("r1", { tagIds: ["g1", "g3"] }), defaultProjectId: "p1", defaultTagIds: ["g1", "g3"] })
      StubIo.reset()
      q("saveRunningEdits")() // the draft wins
      compare(q("clockify").running.tagIds, ["g1", "g2"])
      compare(q("tagsMulti").values, ["g1", "g2"])
    }

    // ---- nothing runs past the panel's edge

    function overflow() {
      var column = q("column"), bad = []
      find(column, function(i) {
        if (i.placeholderText !== undefined && i.maximumLength !== undefined && i.width < (/YYYY/.test(i.placeholderText) ? 84 : 50))
          bad.push("squeezed '" + i.placeholderText + "' " + Math.round(i.width))
        if (i.width <= 0 || i.opacity === 0) return false
        var right = i.mapToItem(column, i.width, 0).x
        if (right > column.width + 1) bad.push(String(i).split(/[_(]/)[0] + " '" + (i.text || i.label || i.tooltipText || "") + "' +" + Math.round(right - column.width))
        return false
      })
      return bad
    }
    function test_layout_data() {
      var rows = []
      var sessions = {
        "api-key": {}, "read-only": { authSource: "desktop-app" }, "running": { running: running("r1") },
        "read-only running": { authSource: "desktop-app", running: running("r1") },
        "not connected": { configured: false, authSource: "" },
        "expired": { configured: false, desktopSessionExpired: true, authSource: "desktop-app" },
        "queue": { pendingCount: 12, pendingQueueToken: "t" }
      }
      for (var name in sessions) rows.push({ tag: name + " 380", width: 380, session: sessions[name] })
      for (var wide of ["running", "read-only", "expired"]) rows.push({ tag: wide + " 560", width: 560, session: sessions[wide] })
      return rows
    }
    function test_layout(data) {
      var many = []
      for (var i = 0; i < 12; i++) many.push({ id: "c" + i, name: "Client " + i })
      open(Object.assign({ panelWidth: data.width, panelHeight: 1200, idleRemindMin: 480, idleStopMin: 1440, clients: many,
        hourlyRequestLimit: 5000, weeklyTargetHours: 137.25, dailyTargetHours: 12.75, timeStepMinutes: 15, quickStepMinutes: 10 }, data.session))
      compare(q("column").width, data.width - 28)
      var bad = []
      var check = function(where) {
        wait(20)
        overflow().forEach(function(b) { bad.push(where + ": " + b) })
      }
      if (data.session.configured === false) {
        check("connect")
        compare(bad, [])
        return
      }
      q("clockify").pomodoroRunning = true
      q("openRunningEditor")()
      q("adjustRunningMinutes")(15)
      top.p.filtersExpanded = true
      for (var mode of ["timer", "manual", "timesheet"]) { top.p.trackerMode = mode; check(mode) }
      top.p.selectTab("history")
      top.p.historyQuery = "Entry"
      for (var period of ["week", "custom", "all"]) { top.p.periodMode = period; check(period) }
      q("openEntryEditor")(entry(1))
      check("entry editor")
      top.p.selectTab("manage")
      for (var tab of ["project", "task", "tag", "client"]) { top.p.manageTab = tab; check(tab) }
      top.p.selectTab("settings")
      check("settings")
      compare(bad, [])
    }

    function test_tab_strip_is_one_line_when_narrow() {
      open({ panelWidth: 380 })
      var ys = ["Tracker", "Dashboard", "Manage", "Settings"].map(function(t) { return button(t).mapToItem(q("column"), 0, 0).y })
      compare(ys.filter(function(y) { return y === ys[0] }).length, 4)
    }

    function test_choice_buttons_by_keyboard() {
      open()
      var strip = button("Tracker").parent
      strip.forceActiveFocus()
      keyClick(Qt.Key_Right)
      keyClick(Qt.Key_Right)
      keyClick(Qt.Key_Left)
      keyClick(Qt.Key_Return)
      compare(top.p.activeTab, "history")
      keyClick(Qt.Key_L)
      keyClick(Qt.Key_Space)
      compare(top.p.activeTab, "manage")
      keyClick(Qt.Key_Escape)
      compare(top.p.opened, false)
    }

    function test_small_shapes_follow_the_theme_radius() {
      open()
      top.p.trackerMode = "timesheet"
      wait(40)
      var cells = find(q("column"), function(i) { return i.cellSec !== undefined })
      verify(cells.length >= 7)
      compare(cells[0].radius, Math.min(q("Style.cornerRadius"), cells[0].height / 2))
    }
  }
}
