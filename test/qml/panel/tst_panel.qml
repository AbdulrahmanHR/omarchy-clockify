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
      q("settingsColumn").forceLayout() // on a busy machine the tab may not have been placed yet
      q("column").forceLayout()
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

    // ---- switching the workspace with unsent changes

    readonly property var twoWorkspaces: [{ id: "w1", name: "Workspace One" }, { id: "w2", name: "<b>Two</b> %1 %2" }]
    readonly property var queue: ({ workspaces: twoWorkspaces, pendingCount: 3, pendingQueueToken: "q1" })
    function refuse(over) {
      StubIo.started[StubIo.started.length - 1].finish(JSON.stringify(Object.assign({ ok: false, configured: true,
        authSource: "api-key", error: "3 changes have not been sent", httpStatus: 409, workspaceId: "", workspaces: [],
        projects: [], recentEntries: [], running: null, pendingCount: 3, pendingQueueToken: "q1", workspaceSwitchBlocked: true,
        workspaceSwitchTarget: "w2", workspaceSwitchPendingCount: 3, workspaceSwitchToken: "q1" }, over || {})), 0)
      wait(30)
    }
    // With the keyboard, as a user does: the list then keeps the pick as its own value.
    function pick(row) {
      var list = q("workspaceDropdown")
      click(list)
      tryVerify(function() { return list.popupOpen })
      for (var i = 0; i < 3; i++) keyClick(Qt.Key_Up)
      for (i = 0; i < row; i++) keyClick(Qt.Key_Down)
      keyClick(Qt.Key_Return)
      tryVerify(function() { return !list.popupOpen })
      wait(30)
    }
    function question() {
      var found = find(q("column"), function(i) { return / will be deleted if you switch to /.test(i.text || "") })
      return found.length > 0 ? found[0] : null
    }
    function footer() { return find(q("column"), function(i) { return /^󰀄  /.test(i.text || "") })[0].text }
    function setDraft() {
      top.p.draftProjectId = "p1"
      top.p.draftTaskId = "t1"
      top.p.draftTagIds = ["g2"]
      q("tagsMulti").values = ["g2"]
      top.p.draftDescription = "Writing"
    }
    function draft() { return [top.p.draftProjectId, top.p.draftTaskId, top.p.draftTagIds, q("tagsMulti").values, top.p.draftDescription] }

    function test_refused_switch_asks_and_changes_nothing() {
      open(queue)
      q("openEntryEditor")(entry(1))
      top.p.entryEditDesc = "Typed"
      top.p.selectTab("settings")
      wait(30)
      setDraft()
      var before = draft()
      pick(1)
      compare(commands(), ["switch-workspace --workspace w2"])
      compare(draft(), before, "not switched yet")
      compare(footer(), "󰀄  User Name  ·  Workspace One", "nor shown as switched")
      refuse()
      var text = question()
      verify(text, "no question")
      compare(text.text, "3 unsent changes will be deleted if you switch to \u2039b\u203aTwo\u2039/b\u203a %1 %2.")
      compare(text.textFormat, Text.PlainText)
      compare(draft(), before)
      compare([top.p.editingEntryId, top.p.entryEditDesc], ["e1", "Typed"])
      compare(q("historyEntries").length, 2)
      compare(q("workspaceDropdown").currentLabel(), "Workspace One")

      click(button("Cancel"))
      compare(question(), null)
      compare(q("statusText"), "")
      compare(commands().length, 1)
      compare(draft(), before)
      compare(q("workspaceDropdown").currentLabel(), "Workspace One")

      pick(1)
      refuse()
      verify(question())
      pick(0) // staying is an answer too
      compare(question(), null)
      compare(commands().length, 2)
    }

    function test_switched_but_not_loaded() {
      open(Object.assign({}, queue, { defaultProjectId: "p1", defaultTaskId: "t1", defaultTagIds: ["g2"], running: running("r1") }))
      setDraft()
      q("openRunningEditor")()
      q("openEntryEditor")(entry(1))
      top.p.selectTab("settings")
      wait(30)
      pick(1)
      refuse()
      verify(question())
      tryCompare(button("Discard & switch"), "enabled", true, 3000)
      click(button("Discard & switch"))
      StubIo.started[1].finish(JSON.stringify({ ok: false, configured: true, authSource: "api-key", error: "Too many requests",
        httpStatus: 429, rateLimited: true, pendingCount: 0, pendingQueueToken: "", workspaceSwitched: true, workspaceId: "w2" }), 0)
      wait(30)
      compare(question(), null)
      compare(draft(), ["", "", [], [], "Writing"])
      compare([top.p.editRunningOpen, top.p.editingEntryId, q("historyEntries").length], [false, "", 0])
      compare(q("workspaceDropdown").value, "w2")
      compare(q("workspaceDropdown").options.length, 2)
      verify(footer().indexOf("<b>Two</b>") !== -1, footer())
      verify(q("statusText").indexOf("Too many requests") === 0)
      click(button("Refresh all Clockify data"))
      compare(commands()[2], "status --full")
      StubIo.started[2].finish(payload(otherAccount({ workspaces: twoWorkspaces })), 0)
      compare(q("statusText"), "")
      checkOnlyOtherAccount()
    }

    function test_going_back_while_switching_ends_where_the_picker_says() {
      open({ workspaces: twoWorkspaces })
      top.p.selectTab("settings")
      wait(30)
      pick(1)
      compare(q("workspaceDropdown").value, "w2", "where it is going")
      pick(1)
      compare(commands().length, 1, "already going there")
      pick(0)
      compare(q("workspaceDropdown").value, "w1")
      StubIo.started[0].finish(payload(otherAccount({ workspaces: twoWorkspaces })), 0)
      wait(30)
      compare(q("workspaceDropdown").value, "w1")
      compare(commands().length, 2)
      compare(commands()[1], "switch-workspace --workspace w1")
      StubIo.started[1].finish(payload({ workspaces: twoWorkspaces }), 0)
      wait(30)
      compare([q("workspaceDropdown").value, q("clockify").workspaceId], ["w1", "w1"])
    }

    function test_repeated_pick_still_asks() {
      open(queue)
      top.p.selectTab("settings")
      wait(30)
      pick(1)
      pick(1)
      refuse()
      verify(question())
    }

    function test_discard_and_switch() {
      open(queue)
      top.p.selectTab("tracker")
      wait(30)
      setDraft()
      for (var name of ["projectDropdown", "taskDropdown"]) q(name).value = name === "projectDropdown" ? "p1" : "t1" // as after a pick
      top.p.selectTab("settings")
      wait(30)
      pick(1)
      refuse()
      var confirm = button("Discard & switch")
      checkArming(confirm)
      compare(confirm.enabled, true)
      q("clockify").saveConfig({ panelWidth: 560 })
      compare(confirm.enabled, false, "while an action runs")
      endProcesses()
      q("clockify").refresh(false)
      compare(confirm.enabled, false, "while refreshing")
      endProcesses()
      compare(confirm.enabled, true)
      StubIo.reset()
      click(confirm)
      compare(commands(), ["switch-workspace --workspace w2 --discard-queue q1"])
      compare(question(), null)
      refuse({ workspaceSwitchPendingCount: 1, pendingCount: 1, pendingQueueToken: "q2", workspaceSwitchToken: "q2" })
      verify(question().text.indexOf("1 unsent change will") === 0, question().text)
      confirm = button("Discard & switch")
      checkArming(confirm)
      compare(draft()[0], "p1")
      click(confirm)
      compare(commands()[1], "switch-workspace --workspace w2 --discard-queue q2")
      StubIo.started[1].finish(payload(otherAccount({ workspaces: twoWorkspaces })), 0)
      wait(30)
      compare(question(), null)
      compare(draft(), ["", "", [], [], "Writing"])
      compare([q("projectDropdown").value, q("taskDropdown").value], ["", ""])
      compare(q("workspaceDropdown").value, "w2")
      apply({ workspaces: twoWorkspaces }) // back to w1 on another monitor
      compare(q("workspaceDropdown").currentLabel(), "Workspace One")
      top.p.draftProjectId = "p1"
      compare(q("projectDropdown").value, "p1", "the list follows the draft again")
    }

    function test_workspace_changed_elsewhere_starts_the_draft_over() {
      open({ defaultProjectId: "p1", defaultTaskId: "t1", defaultTagIds: ["g2"] })
      setDraft()
      apply({ defaultProjectId: "p1", defaultTaskId: "t1", defaultTagIds: ["g2"], userName: "Renamed" })
      compare(draft(), ["p1", "t1", ["g2"], ["g2"], "Writing"], "same workspace")
      apply(otherAccount())
      compare(draft(), ["", "", [], [], "Writing"], "no old default either")
      apply(otherAccount({ workspaceId: "w3", defaultProjectId: "q1", running: running("r1", { projectId: "q1", tagIds: ["g7"] }) }))
      compare(draft().slice(0, 4), ["q1", "", ["g7"], ["g7"]])
    }

    function test_the_question_goes_with_the_panel() {
      open(queue)
      top.p.selectTab("settings")
      wait(30)
      pick(1)
      refuse()
      verify(question())
      keyClick(Qt.Key_Escape)
      compare(top.p.opened, false)
      top.p.open()
      wait(30)
      compare(question(), null)
      compare(q("clockify").discardToken, "")
      compare(q("statusText"), "")
    }

    function test_the_question_fits_next_to_the_picker_data() {
      return [{ tag: "380", width: 380 }, { tag: "560", width: 560 }]
    }
    function test_the_question_fits_next_to_the_picker(data) {
      var long = "Two\nlines " + "W".repeat(300)
      open(Object.assign({}, queue, { panelWidth: data.width, workspaces: [{ id: "w1", name: "One" }, { id: "w2", name: long }] }))
      top.p.selectTab("settings")
      q("clockify").switchWorkspace("w2")
      refuse({ workspaceSwitchPendingCount: 12345 })
      var text = question(), list = q("workspaceDropdown")
      verify(text.text.indexOf("switch to Two lines WWW") !== -1 && text.text.length < 130, text.text)
      verify(!text.truncated && text.contentWidth <= text.width, "all of it is shown")
      var gap = text.mapToItem(list, 0, 0).y - list.height
      verify(gap > 0 && gap < 40, "right below the picker: " + gap)
      var card = text.parent.parent
      for (var name of ["Discard & switch", "Cancel"]) {
        var b = button(name), end = b.mapToItem(card, b.width, b.height)
        compare(b.width, b.implicitWidth)
        verify(end.x <= card.width && end.y <= card.height, name)
      }
      compare(overflow(), [])
    }

    // ---- changing the credential with unsent changes

    readonly property string key: "SeCrEtKey123"
    function refuseAccount(command, over) {
      StubIo.started[StubIo.started.length - 1].finish(JSON.stringify(Object.assign({ ok: false, configured: true,
        authSource: "api-key", error: "2 changes have not been sent", httpStatus: 409, pendingCount: 0, pendingQueueToken: "",
        accountChangeBlocked: command, accountChangePendingCount: 2, accountChangeToken: "s1" }, over || {})), 0)
      wait(40)
    }
    // How long arming takes is tested in tst_service.qml: a slow run must not depend on it.
    function checkArming(confirm) {
      q("clockify").pendingActionArmed = false
      verify(!confirm.enabled)
      q("clockify").pendingActionArmed = true
    }
    // Without the refresh that follows the start when nothing is loaded.
    function sent() { return commands().filter(function(c) { return c.indexOf("status") !== 0 }) }
    function accountQuestion() {
      var found = find(q("column"), function(i) { return / will be deleted if you /.test(i.text || "") })
      return found.length > 0 ? found[0].text : ""
    }
    function type(field, text) {
      click(field)
      for (var i = 0; i < text.length; i++) keyClick(text[i])
      compare(field.secret(), text)
    }
    // Every string in the service, its processes and the panel itself.
    function keyKept() {
      var out = [], held = function(name, o) {
        for (var n in o) {
          var v
          try { v = o[n] } catch (e) { continue }
          if (typeof v === "function" || v === null || v === undefined) continue
          if (typeof v === "object" && !Array.isArray(v) && String(v).indexOf("[object Object]") !== 0) continue
          var s = typeof v === "object" ? JSON.stringify(v) : String(v)
          if (s && s.indexOf(tc.key) !== -1) out.push(name + "." + n)
        }
      }
      held("service", q("clockify"))
      held("panel", top.p)
      StubIo.started.forEach(function(x, i) { held("process" + i, x) })
      find(q("column"), function(i) { if (i.secret === undefined) held(String(i), i); return false })
      return out
    }
    function placed(command) {
      var prompt = find(q("column"), function(i) { return i.commands !== undefined })
      compare(prompt.length, 1)
      var y = prompt[0].mapToItem(q("panelFlick"), 0, 0).y
      verify(y >= 0 && y + prompt[0].height <= q("panelFlick").height + 1, "in view: " + y)
      compare(overflow(), [])
    }

    function test_replacing_a_key_asks_and_keeps_it_in_its_field_data() {
      return [{ tag: "settings 380", width: 380, session: { authSource: "desktop-app" }, field: "settingsKeyField", button: "Use API Key" },
              { tag: "settings 560", width: 560, session: { authSource: "desktop-app" }, field: "settingsKeyField", button: "Use API Key" },
              { tag: "connect screen 380", width: 380, session: { configured: false, authSource: "" }, field: "keyField", button: "Connect" }]
    }
    function test_replacing_a_key_asks_and_keeps_it_in_its_field(data) {
      open(Object.assign({}, { panelWidth: data.width, panelHeight: 600, pendingCount: 1, pendingQueueToken: "q1" }, data.session))
      top.p.selectTab("settings")
      wait(40)
      var field = q(data.field)
      q("clockify").note = "a " + tc.key
      verify(keyKept().length >= 2, "the search finds it: " + keyKept()) // the service and the status line
      q("clockify").note = ""
      for (var end of ["cancel", "close", "confirm"]) {
        if (end !== "cancel") { endProcesses(); StubIo.reset(); wait(30) }
        type(field, tc.key)
        if (end === "close") keyClick(Qt.Key_Return)
        else click(button(data.button))
        wait(40)
        compare(accountQuestion(), "1 unsent change will be deleted if you use a new API key.")
        placed()
        compare(sent(), [])
        compare(field.secret(), tc.key)
        compare(keyKept(), [], "nowhere else")
        verify(q("keyCatcher").activeFocus)
        if (end === "cancel") click(button("Cancel"))
        else if (end === "close") {
          keyClick(Qt.Key_Escape)
          compare(top.p.opened, false)
          compare(field.secret(), "")
          top.p.open()
          top.p.selectTab("settings")
          wait(40)
          endProcesses()
        } else {
          endProcesses() // the refresh after the start; reset() alone would leave it running
          checkArming(button("Discard & continue"))
          StubIo.reset()
          click(button("Discard & continue"))
          compare(sent(), ["set-key --discard-queue q1"])
          StubIo.started[0].started() // the helper reads it
        }
        compare(field.secret(), "", end)
        compare(accountQuestion(), "")
        compare(keyKept(), [], end)
      }
    }

    function test_key_refused_by_the_helper_is_entered_again() {
      open({ authSource: "desktop-app", panelHeight: 600 }) // the queue is another account's
      top.p.selectTab("settings")
      wait(40)
      var field = q("settingsKeyField")
      type(field, tc.key)
      click(button("Use API Key"))
      compare(sent(), ["set-key"])
      compare(field.secret(), "")
      StubIo.started[0].started()
      refuseAccount("set-key", { authSource: "desktop-app" })
      compare(accountQuestion(), "2 unsent changes will be deleted if you use a new API key. Enter the key again to continue.")
      verify(field.activeFocus)
      placed()
      compare(q("historyEntries").length, 2)
      verify(footer().indexOf("User Name") !== -1)
      tryCompare(q("clockify"), "pendingActionArmed", true, 3000)
      compare(button("Discard & continue").enabled, false, "no key yet")
      type(field, tc.key)
      keyClick(Qt.Key_Return)
      compare(sent().length, 1, "Enter does not confirm")
      compare(field.secret(), tc.key)
      compare(accountQuestion(), "2 unsent changes will be deleted if you use a new API key.")
      click(button("Discard & continue"))
      compare(sent()[1], "set-key --discard-queue s1")
    }

    function test_removing_the_account_asks_data() {
      return [{ tag: "forget 380", width: 380, session: {}, button: "Forget API Key", verb: "forget the API key", command: "clear-key" },
              { tag: "disconnect 560", width: 560, session: { authSource: "desktop-app" }, button: "Disconnect Desktop Session", verb: "disconnect", command: "clear-key" },
              { tag: "expired 380", width: 380, session: { configured: false, desktopSessionExpired: true, authSource: "desktop-app" }, button: "Disconnect", verb: "disconnect", command: "clear-key" },
              { tag: "connect 560", width: 560, session: { configured: false, authSource: "" }, button: "Desktop Session (Read-Only)", verb: "connect Clockify Desktop", command: "connect-desktop" }]
    }
    function test_removing_the_account_asks(data) {
      var known = data.session.configured !== false
      open(Object.assign({ panelWidth: data.width, panelHeight: 600 }, data.session, known ? { pendingCount: 2, pendingQueueToken: "s1" } : {}))
      if (known) {
        // The old key may have been rejected already.
        q("clockify").applyPayload(JSON.stringify({ ok: false, error: "HTTP 401", httpStatus: 401, configured: true,
          authSource: data.session.authSource || "api-key", pendingCount: 2, pendingQueueToken: "s1" }))
        top.p.selectTab("settings")
        wait(40)
      }
      click(button(data.button))
      if (!known) {
        compare(sent(), [data.command])
        refuseAccount(data.command, data.session)
        endProcesses()
        StubIo.reset()
      }
      wait(40)
      compare(sent(), [])
      compare(accountQuestion(), "2 unsent changes will be deleted if you " + data.verb + ".")
      verify(q("statusText") !== "Disconnecting…")
      placed()
      var confirm = button("Discard & continue")
      endProcesses() // the refresh after the start too
      checkArming(confirm)
      compare(confirm.enabled, true)
      q("clockify").saveConfig({ weekStart: "monday" })
      compare([confirm.enabled, button(data.button).enabled], [false, false], "while an action runs")
      endProcesses()
      StubIo.reset()
      click(confirm)
      compare(sent(), [data.command + " --discard-queue s1"])
      StubIo.started[0].finish(payload({ configured: false, authSource: "", pendingCount: 0, pendingQueueToken: "" }), 0)
      wait(40)
      compare(accountQuestion(), "")
      compare(q("clockify").configured, false)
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
        for (var i = 0; i < 20 && overflow().length > 0; i++) wait(50) // a busy machine lays it out later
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
