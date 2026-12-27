"""Panel.qml: read-only mode, live-edit drafts, focus/Esc, tabs, targets, Pomodoro switch, strings.

The panel's functions and handlers are cut out of Panel.qml and run in node against small
stand-ins for its items; the coverage checks walk the QML object tree.
"""
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))
import clockify  # noqa: E402

PANEL = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
SERVICE = (PLUGIN_DIR / "Service.qml").read_text(encoding="utf-8")
CATALOG = json.loads((PLUGIN_DIR / "i18n" / "en.json").read_text(encoding="utf-8"))

# Every Service function the panel may call. A new one has to be put in one of the two lists.
WRITES = {
    "start", "stop", "stopAt", "discard", "splitRunning", "updateRunning", "addManual", "continueEntry",
    "duplicateEntry", "updateEntry", "deleteEntry", "createProject", "archiveProject", "deleteProject",
    "createTask", "updateTaskStatus", "deleteTask", "createTag", "deleteTag", "createClient", "deleteClient",
}
ALLOWED_READ_ONLY = {
    "refresh", "refreshIfStale", "fetchRange", "exportCsv", "confirmPendingExportOverwrite", "clearPendingExportOverwrite",
    "saveConfig", "rememberProject", "switchWorkspace", "saveKey", "clearKey", "connectDesktop", "openApiKeyPage",
    "openWebApp", "launchDesktopApp", "startPomodoro", "stopPomodoro", "skipPomodoroPhase", "syncPending",
    "clearPending", "adoptPendingEntry", "decideSetAside", "askToDiscard", "confirmDiscard", "cancelDiscard",
}


@functools.lru_cache(maxsize=None)
def mask(src):
    """src with string contents and comments blanked out, same length, so braces can be matched."""
    pattern = r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|//[^\n]*|/\*.*?\*/|(?<=[(,=] )/(?:\\.|[^/\\\n])+/|(?<=\()/(?:\\.|[^/\\\n])+/'
    return re.sub(pattern, lambda m: re.sub(r"[^\n]", " ", m[0]), src, flags=re.S)


def spans(src):
    """All (open, close) brace pairs."""
    stack, out = [], []
    for i, ch in enumerate(mask(src)):
        if ch == "{":
            stack.append(i)
        elif ch == "}":
            out.append((stack.pop(), i))
    assert not stack
    return out


PANEL_MASK = mask(PANEL)
PANEL_SPANS = spans(PANEL)


def body_at(src, start):
    """Text from start to the end of the first brace block after it."""
    masked, depth = mask(src), 0
    for i in range(masked.index("{", start), len(masked)):
        depth += {"{": 1, "}": -1}.get(masked[i], 0)
        if depth == 0:
            return src[start:i + 1]
    raise AssertionError("unclosed block")


def function(name, src=PANEL):
    m = re.search(r"\bfunction %s\(" % name, src)
    if not m:
        raise AssertionError("no function %s" % name)
    text = body_at(src, m.start())
    # IpcHandler functions carry QML type annotations.
    head, brace, rest = text.partition("{")
    return re.sub(r":\s*\w+", "", head) + brace + rest


def enclosing(pos):
    """(open, close) of every block around pos, innermost first."""
    return sorted((s for s in PANEL_SPANS if s[0] < pos < s[1]), key=lambda s: s[1] - s[0])


def object_with_id(item_id):
    m = re.search(r"\bid: %s\b" % item_id, PANEL)
    if not m:
        raise AssertionError("no item %s" % item_id)
    opening, closing = enclosing(m.start())[0]
    return PANEL[opening:closing + 1]


def own_lines(opening, closing):
    """The lines that belong to the object itself, without its nested blocks."""
    out, depth, start = [], 0, opening + 1
    text, masked = PANEL[opening + 1:closing], PANEL_MASK[opening + 1:closing]
    for i, ch in enumerate(masked):
        if ch == "{":
            if depth == 0:
                out.append(text[start - opening - 1:i])
            depth += 1
        elif ch == "}":
            depth -= 1
            start = opening + 2 + i
    out.append(text[start - opening - 1:])
    return "".join(out)


def prop(block, name):
    """A one-line property of an extracted object."""
    m = re.search(r"(?m)^\s*%s: (.*)$" % re.escape(name), block)
    if not m:
        raise AssertionError("no property %s" % name)
    return m[1]


def handler(block, name):
    """onX of an extracted object, as a JS function expression."""
    m = re.search(r"\b%s:\s*" % name, block)
    if not m:
        raise AssertionError("no handler %s" % name)
    rest = block[m.end():]
    if rest.startswith("function"):
        return "(" + body_at(rest, 0) + ")"
    if rest.startswith("{"):
        return "(function() " + body_at(rest, 0) + ")"
    return "(function() { " + rest.split("\n", 1)[0] + " })"


NODE_SETUP = """
const vm = require('vm'), fs = require('fs'), assert = require('assert');
const CATALOG = %(catalog)s;
// QML's String.arg: fills the lowest-numbered placeholder.
const ARG = `String.prototype.arg = function(v) {
  const n = (this.match(/%%[0-9]+/g) || []).map(x => Number(x.slice(1)));
  if (!n.length) return String(this);
  return this.replace(new RegExp('%%' + Math.min(...n) + '(?![0-9])', 'g'), () => String(v));
};`;
const Model = {};
vm.createContext(Model);
vm.runInContext(fs.readFileSync(%(model)s, 'utf8'), Model);
// The service: every function the panel calls is recorded.
function makeService(extra) {
  const calls = [];
  const svc = Object.assign({ readOnly: false, actionBusy: false, timing: false, running: null, lastError: '', note: '',
    defaultTagIds: [], defaultBillable: false, timeStepMinutes: 5, configured: true }, extra);
  for (const n of %(names)s) if (!svc[n]) svc[n] = (...a) => { calls.push([n, ...a]); };
  svc.calls = calls;
  svc.did = n => calls.filter(c => c[0] === n);
  return svc;
}
function makePanel(clockify, extra) {
  const field = () => ({ text: '', values: [], popupOpen: false, visible: true, activeFocus: false,
    forceActiveFocus() { p.focused = this; }, clear() {} });
  const p = Object.assign({ clockify, Model, opened: true, focused: null, activeTab: 'tracker', trackerMode: 'timer',
    draftDescription: '', draftProjectId: '', draftTaskId: '', draftTagIds: [], draftBillable: false,
    editRunningOpen: false, editRunningId: '', runEditDesc: '', runEditProjectId: '', runEditTaskId: '', runEditTagIds: [],
    runEditBillable: false, runEditStart: '', runEditStartManual: false, runEditAdjustMin: 0,
    _updatingRunEditStartFromAdjust: false, tagsBoundId: '', editingEntryId: '', entryEditorFocused: false,
    entryEditDesc: '', entryEditProjectId: '', entryEditTaskId: '', entryEditTagIds: [], entryEditBillable: false,
    entryEditDate: '', entryEditStart: '', entryEditEnd: '',
    confirmDiscardId: '', confirmDeleteId: '', confirmManageActionKey: '', anyPopupOrInputFocused: false,
    keyCatcher: field(), descriptionField: field(), tagsMulti: field(), runEditTagsMulti: field(), runEditDescField: field(),
    runEditStartField: field(), manualDateField: field(), manualStartField: field(), manualEndField: field(),
    settingsKeyField: field(), keyField: field(), runEditCard: {}, hotkeyPause: { running: false, restart() {} }, entryEditors: 0, holdsFocus: () => false, scrollTo() {},
    strings: { t: k => { if (typeof CATALOG[k] !== 'string') throw new Error('no string ' + k); return CATALOG[k]; } },
    Qt: { callLater(fn) { fn(); } }, close() { p.closed = true; }, switchPanel() {} }, extra);
  p.root = p;
  vm.createContext(p);
  vm.runInContext(ARG, p);
  return p;
}
const load = (ctx, ...src) => { for (const s of src) vm.runInContext(s, ctx); };
const expr = (ctx, src) => vm.runInContext('(' + src + ')', ctx);
const plain = v => JSON.parse(JSON.stringify(v));
"""


class PanelNodeTestCase(unittest.TestCase):
    def node(self, script, **sources):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        setup = NODE_SETUP % {
            "catalog": json.dumps(CATALOG),
            "model": json.dumps(str(PLUGIN_DIR / "Model.js")),
            "names": json.dumps(sorted(WRITES | ALLOWED_READ_ONLY)),
        }
        consts = "".join("const %s = %s;\n" % (k, json.dumps(v)) for k, v in sources.items())
        proc = subprocess.run([node, "-e", setup + consts + script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


class ReadOnlyTests(PanelNodeTestCase):
    def test_every_write_call_site_is_gated(self):
        sites = list(re.finditer(r"\bclockify\.(\w+)\(", PANEL_MASK))
        names = {m[1] for m in sites}
        self.assertEqual(names - WRITES - ALLOWED_READ_ONLY, set(), "classify the new Service call")
        self.assertEqual(WRITES - names, set(), "stale entry in WRITES")
        checked = 0
        for m in sites:
            if m[1] not in WRITES:
                continue
            checked += 1
            where = "clockify.%s at line %d" % (m[1], PANEL.count("\n", 0, m.start()) + 1)
            gated = False
            for opening, closing in enclosing(m.start()):
                before = PANEL_MASK[opening + 1:m.start()]
                if re.search(r"\bif \([^\n]*\bclockify\.readOnly\b[^\n]*\) return", before) and \
                        re.search(r"\bfunction \w+\([^{}]*\)[^{}\n]*$", PANEL_MASK[:opening]):
                    gated = True  # the function returns first
                elif re.search(r"(?m)^\s*(?:visible|enabled): (?!.*\|\|).*!clockify\.readOnly", own_lines(opening, closing)):
                    gated = True  # hidden or disabled, itself or with its container
            self.assertTrue(gated, where)
        self.assertGreater(checked, 25)

    def test_editors_and_logging_do_not_open_or_save(self):
        self.node("""
        for (const readOnly of [true, false]) {
          const svc = makeService({ readOnly, timing: true, running: { id: 'r1', description: 'x' } });
          const p = makePanel(svc, { editingEntryId: 'e9' });
          load(p, ...FNS);
          p.openRunningEditor();
          p.openTimesheetCellLog({ projectId: 'p1' }, { dateIso: '2026-12-01' });
          assert.strictEqual(p.editRunningOpen, !readOnly);
          assert.strictEqual(p.trackerMode, readOnly ? 'timer' : 'manual');
          p.editRunningId = 'r1';
          p.saveRunningEdits();
          p.submitManualEntry();
          p.saveEntryEdits();
          assert.deepStrictEqual(svc.calls.map(c => c[0]), readOnly ? [] : ['updateRunning', 'addManual', 'updateEntry']);
          p.editingEntryId = '';
          p.openEntryEditor({ id: 'e1' });
          assert.strictEqual(p.editingEntryId, readOnly ? '' : 'e1');
        }
        """, FNS=[function(n) for n in (
            "openRunningEditor", "closeRunningEditor", "openTimesheetCellLog", "saveRunningEdits", "submitManualEntry",
            "clearDraftDescription", "openEntryEditor", "closeEntryEditor", "saveEntryEdits", "releaseInput")])

    def test_ipc_and_toggle_refuse(self):
        self.node("""
        for (const timing of [true, false]) {
          const svc = makeService({ readOnly: true, timing, running: timing ? { id: 'r1' } : null });
          const p = makePanel(svc);
          load(p, TOGGLE);
          p.toggleTimer();  // right-click on the bar and the S key
          const ipc = {};
          for (const n in IPC) ipc[n] = expr(p, IPC[n]);
          assert.strictEqual(ipc.startTimer('a', 'p'), 'read-only');
          assert.strictEqual(ipc.stopTimer(), 'read-only');
          assert.strictEqual(ipc.toggleTimer(), 'read-only');
          assert.strictEqual(ipc.discardTimer(), 'read-only');
          assert.deepStrictEqual(svc.calls, []);
          svc.readOnly = false;
          assert.strictEqual(ipc.startTimer('a', 'p'), 'ok');
          assert.strictEqual(ipc.stopTimer(), 'ok');
          assert.strictEqual(ipc.toggleTimer(), 'ok');
          assert.strictEqual(ipc.discardTimer(), 'ok');
          assert.deepStrictEqual(svc.calls.map(c => c[0]), ['start', 'stop', timing ? 'stop' : 'start', 'discard']);
        }
        """, TOGGLE=function("toggleTimer") + function("clearDraftDescription"),
             IPC={n: self.ipc(n) for n in ("startTimer", "stopTimer", "toggleTimer", "discardTimer")})

    @staticmethod
    def ipc(name):
        return function(name, PANEL[PANEL.index("  IpcHandler {"):])

    def test_turning_read_only_closes_editors_and_confirmations(self):
        self.node("""
        const svc = makeService({ readOnly: true });
        const p = makePanel(svc, { editRunningOpen: true, editRunningId: 'r1', editingEntryId: 'e1',
                                   confirmDiscardId: 'r1', confirmDeleteId: 'e1', confirmManageActionKey: 'del_tag_1' });
        load(p, ...FNS);
        p.onReadOnlyChanged();
        assert.strictEqual(p.editRunningOpen, false);
        for (const k of ['editRunningId', 'editingEntryId', 'confirmDiscardId', 'confirmDeleteId', 'confirmManageActionKey'])
          assert.strictEqual(p[k], '', k);
        """, FNS=[function(n) for n in (
            "onReadOnlyChanged", "closeEditorsForReadOnly", "closeRunningEditor", "closeEntryEditor", "releaseInput")])

    def test_notice_is_outside_the_tabs_and_leads_to_the_key_field(self):
        notice = PANEL.index('strings.t("readOnly.notice")')
        for opening, closing in enclosing(notice):
            self.assertNotIn("root.activeTab ===", own_lines(opening, closing))
        self.assertLess(notice, PANEL.index("- main tabs"))
        card = next(own_lines(o, c) for o, c in enclosing(notice) if "visible:" in own_lines(o, c))
        self.assertEqual(prop(card, "visible"), "clockify.configured && clockify.readOnly")
        self.assertIn("onClicked: root.openKeySettings()", PANEL)
        self.node("""
        const p = makePanel(makeService({ readOnly: true }));
        load(p, ...FNS);
        p.openKeySettings();
        assert.strictEqual(p.activeTab, 'settings');
        assert.strictEqual(p.focused, p.settingsKeyField);
        """, FNS=[function(n) for n in ("openKeySettings", "focusKeyField", "selectTab")])


class LiveEditTests(PanelNodeTestCase):
    FNS = ("openRunningEditor", "closeRunningEditor", "saveRunningEdits", "releaseInput")

    def test_changes_stay_in_the_draft_until_save(self):
        self.node("""
        const running = { id: 'r1', description: 'A', projectId: 'p1', tagIds: ['g1'], startLocal: '09:00' };
        const svc = makeService({ timing: true, running });
        const p = makePanel(svc, { draftTagIds: ['g1'] });
        load(p, ...FNS);
        p.openRunningEditor();
        for (const id in CHANGES) expr(p, CHANGES[id])(id === 'runEditTagsMulti' ? ['g1', 'g2'] : 'p2');
        assert.deepStrictEqual(plain(p.runEditTagIds), ['g1', 'g2']);
        assert.deepStrictEqual(svc.calls, []);
        assert.deepStrictEqual(plain(p.draftTagIds), ['g1']);
        assert.deepStrictEqual(plain(p.tagsMulti.values), []);

        p.closeRunningEditor();
        assert.strictEqual(p.editRunningOpen, false);
        assert.strictEqual(p.editRunningId, '');
        p.openRunningEditor();
        assert.deepStrictEqual(plain([p.runEditTagIds, p.runEditTagsMulti.values, p.runEditProjectId]), [['g1'], ['g1'], 'p1']);

        p.runEditTagIds = ['g2'];
        p.saveRunningEdits();
        const sent = svc.did('updateRunning');
        assert.strictEqual(sent.length, 1);
        assert.deepStrictEqual(plain(sent[0][4]), ['g2']);
        assert.strictEqual(sent[0][8], 'r1');
        assert.deepStrictEqual(plain(p.draftTagIds), ['g2']);
        assert.strictEqual(p.editRunningOpen, false);
        """, FNS=[function(n) for n in self.FNS],
             CHANGES={i: handler(object_with_id(i), "onChanged")
                      for i in ("runEditProjectDropdown", "runEditTaskDropdown", "runEditTagsMulti")})

    def test_cancel_and_escape_share_the_close_function(self):
        cancel = body_at(PANEL, PANEL.rindex("Button {", 0, PANEL.index('text: "Save Live"') - 60))
        self.assertIn('text: "Cancel"', cancel)
        self.node("""
        for (const src of [CANCEL, ESC]) {
          const p = makePanel(makeService(), { editRunningOpen: true, editRunningId: 'r1' });
          load(p, ...FNS);
          expr(p, src)();
          assert.strictEqual(p.editRunningOpen, false);
          assert.strictEqual(p.editRunningId, '');
          assert.strictEqual(p.closed, undefined);
        }
        // The next Esc closes an open history entry, but not one hidden on another tab.
        const p = makePanel(makeService(), { editingEntryId: 'e1', entryEditors: 1, activeTab: 'history' });
        load(p, ...FNS);
        expr(p, ESC)();
        assert.strictEqual(p.editingEntryId, '');
        assert.strictEqual(p.closed, undefined);
        p.entryEditors = 0;
        expr(p, ESC)();
        assert.strictEqual(p.closed, true);
        """, CANCEL=handler(cancel, "onClicked"), ESC=handler(object_with_id("keyCatcher"), "onCloseRequested"),
             FNS=[function(n) for n in self.FNS + ("closeEntryEditor",)])
        writes = re.findall(r"\beditRunningOpen = false", PANEL)
        self.assertEqual(len(writes), 1, "only closeRunningEditor() may close the live editor")


class TrackerTagBindingTests(PanelNodeTestCase):
    """The tracker's tag list edits the running entry; the entry may be replaced while it is open."""

    SETUP = """
    // The panel talks to the real updateRunning / _boundRunningId of Service.qml.
    function scene(running) {
      const actions = [];
      const svc = makeService({ timing: running !== null, running, tags: [], helperPath: 'h', ready: true,
                                runAction(cmd) { actions.push(cmd); } });
      svc.Model = Model;
      svc._refuseReadOnly = () => svc.readOnly;
      delete svc.updateRunning;
      vm.createContext(svc);
      load(svc, ...SERVICE_FNS);
      const p = makePanel(svc, { draftProjectId: 'p1' });
      load(p, ...FNS);
      return { p, svc, actions,
        popup(open) { p.tagsMulti.popupOpen = p.popupOpen = open; expr(p, ON_POPUP)(); },
        pick(vals) { expr(p, ON_CHANGED)(vals); },
        poll(r) { svc.running = r; svc.timing = r !== null; } };
    }
    const A = { id: 'A', description: 'a', projectId: 'p1', taskId: '', tagIds: [], billable: true };
    const B = { id: 'B', description: 'b', projectId: 'p1', taskId: '', tagIds: ['gB'] };
    """

    def run_scene(self, script):
        box = object_with_id("tagsMulti")
        self.node(self.SETUP + script,
                  ON_CHANGED=handler(box, "onChanged"), ON_POPUP=handler(box, "onPopupOpenChanged"),
                  FNS=[function("applyTrackerTags"), function("liveTagTargetId")],
                  SERVICE_FNS=[function("updateRunning", SERVICE), function("_boundRunningId", SERVICE)])

    def test_same_timer_is_edited_and_bound(self):
        self.run_scene("""
        const s = scene(A);
        s.popup(true);
        s.pick(['g1']);
        assert.strictEqual(s.actions.length, 1);
        const cmd = s.actions[0];
        assert.strictEqual(cmd[cmd.indexOf('--expected-id') + 1], 'A');
        assert.strictEqual(cmd[cmd.indexOf('--tags') + 1], 'g1');
        assert.deepStrictEqual(plain(s.svc.running.tagIds), ['g1']);
        s.pick(['g1', 'g2']);   // a second pick in the same popup
        assert.strictEqual(s.actions.length, 2);
        """)

    def test_timer_replaced_while_the_list_is_open_is_refused(self):
        self.run_scene("""
        const s = scene(A);
        s.popup(true);
        s.poll(B);
        s.pick(['g1']);
        assert.deepStrictEqual(s.actions, []);
        assert.deepStrictEqual(plain(s.svc.running), B);
        assert.match(s.svc.lastError, /the running timer was not changed/);
        s.svc.lastError = '';
        s.poll(null);           // stopped elsewhere
        s.pick(['g1', 'g2']);
        assert.deepStrictEqual(s.actions, []);
        """)

    def test_timer_started_while_the_list_is_open_is_left_alone(self):
        self.run_scene("""
        const s = scene(null);  // the user is choosing tags for the next timer
        s.popup(true);
        s.poll(B);
        s.pick(['g1']);
        assert.deepStrictEqual(s.actions, []);
        assert.deepStrictEqual(plain(s.svc.running), B);
        assert.strictEqual(s.svc.lastError, '');
        assert.deepStrictEqual(plain(s.p.draftTagIds), ['g1']);
        """)

    def test_read_only_changes_no_timer(self):
        self.run_scene("""
        const s = scene(A);
        s.svc.readOnly = true;
        s.popup(true);
        s.pick(['g1']);
        assert.deepStrictEqual(s.actions, []);
        """)


class FocusTests(PanelNodeTestCase):
    NUMBER_IDS = [m[1] for m in re.finditer(r"\bBoundedNumberField \{\s*id: (\w+)", PANEL)]

    def guard(self):
        m = re.search(r"readonly property bool anyPopupOrInputFocused: \(", PANEL)
        return PANEL[m.end():PANEL.index("\n  )", m.end())]

    def test_every_input_and_list_blocks_the_panel_keys(self):
        self.assertEqual(len(re.findall(r"\bBoundedNumberField \{", PANEL)), 12)
        self.assertEqual(len(set(self.NUMBER_IDS)), 12)
        editor = object_with_id("entryEditorComponent")
        shared = PANEL.index("  component TimeSpinField")
        kinds = {"BoundedTextField": "activeFocus", "BoundedSecretField": "activeFocus", "BoundedNumberField": "inputFocused",
                 "TimeSpinField": "inputFocused", "DateSpinField": "inputFocused", "BoundedSearchableDropdown": "popupOpen",
                 "BoundedMultiSelect": "popupOpen", "Dropdown": "popupOpen"}
        outer, inner = [], []
        for m in re.finditer(r"(?<![\w.:] )(?<!\w)(%s) \{" % "|".join(kinds), PANEL_MASK[:shared]):
            name = re.match(r"\s*id: (\w+)", PANEL[m.end():])
            self.assertIsNotNone(name, "%s without an id at line %d" % (m[1], PANEL.count("\n", 0, m.start()) + 1))
            (inner if PANEL.index(editor) < m.start() else outer).append((name[1], kinds[m[1]]))
        self.assertEqual(len(inner), 7)
        inner_expr = re.search(r"readonly property bool inputFocused: \((.*?)\n\s*\)\n", editor, re.S)[1]
        self.assertIn("onInputFocusedChanged: root.entryEditorFocused = inputFocused", editor)
        self.node("""
        for (const [src, items] of [[GUARD, OUTER], [INNER_GUARD, INNER]]) {
          for (const [on] of [[null], ...items]) {
            const ctx = { entryEditorFocused: false };
            for (const [name, what] of items) ctx[name] = { [what]: name === on };
            assert.strictEqual(expr(vm.createContext(ctx), src), on !== null, String(on));
          }
        }
        """, GUARD=self.guard(), INNER_GUARD=inner_expr, OUTER=outer, INNER=inner)
        self.assertIn("entryEditorFocused", self.guard())

    def test_escape_in_any_input_returns_the_keys_to_the_panel(self):
        self.assertNotRegex(PANEL, r"onEscapePressed: focus = false")
        handlers = re.findall(r"Keys\.onEscapePressed: (.*)", PANEL)
        self.assertEqual(sorted(set(handlers)), ["root.closeEntryEditor()", "root.releaseInput()"])
        for name in self.NUMBER_IDS:
            self.assertIn("Keys.onEscapePressed: root.releaseInput()", object_with_id(name), name)
        inputs = re.findall(r"\b(?:BoundedTextField|BoundedSecretField|BoundedNumberField) \{", PANEL_MASK)
        self.assertEqual(len(handlers), len(inputs))
        self.node("""
        const p = makePanel(makeService(), { editingEntryId: 'e1' });
        load(p, ...FNS);
        p.releaseInput();
        assert.strictEqual(p.focused, p.keyCatcher);
        p.focused = null;
        p.closeEntryEditor();
        assert.strictEqual(p.editingEntryId, '');
        assert.strictEqual(p.focused, p.keyCatcher);
        """, FNS=[function("releaseInput"), function("closeEntryEditor")])

    def test_rejected_key_focuses_the_field_in_use(self):
        self.node("""
        for (const inSettings of [true, false]) {
          const p = makePanel(makeService());
          load(p, FOCUS);
          p.settingsKeyField.visible = inSettings;
          expr(p, REJECTED)('bad key');
          assert.strictEqual(p.focused, inSettings ? p.settingsKeyField : p.keyField);
        }
        """, FOCUS=function("focusKeyField") if "function focusKeyField(" in PANEL else "",
             REJECTED=handler(object_with_id("clockify"), "onKeyRejected"))


class TabTests(PanelNodeTestCase):
    def test_strip_hotkeys_and_ipc_refresh_alike(self):
        strip = PANEL[PANEL.index("- main tabs"):]
        self.node("""
        const want = { tracker: [], history: [['refreshIfStale', false, 1800000]],
                       manage: [['refreshIfStale', true, 1800000]], settings: [] };
        const ways = { strip: (p, t) => expr(p, STRIP)(t),
                       key: (p, t) => expr(p, KEYS)(String(1 + Object.keys(want).indexOf(t))),
                       ipc: (p, t) => assert.strictEqual(expr(p, IPC)(t), 'ok') };
        for (const w in ways) for (const tab in want) {
          const svc = makeService(), p = makePanel(svc, { activeTab: '' });
          load(p, SELECT);
          ways[w](p, tab);
          assert.strictEqual(p.activeTab, tab, w);
          assert.deepStrictEqual(svc.calls, want[tab], w + ' ' + tab);
        }
        const p = makePanel(makeService());
        load(p, SELECT);
        assert.strictEqual(expr(p, IPC)('nope'), 'invalid tab');
        assert.strictEqual(p.activeTab, 'tracker');
        """, STRIP=handler(strip, "onChanged"), KEYS=handler(object_with_id("keyCatcher"), "onTextKey"),
             IPC=function("setTab"), SELECT=function("selectTab") if "function selectTab(" in PANEL else "")


class SettingsTests(PanelNodeTestCase):
    def test_targets_keep_fractions(self):
        for name, key, top, step in (("dailyTargetField", "dailyTargetHours", "24", "0.25"),
                                     ("weeklyTargetField", "weeklyTargetHours", "168", "0.5")):
            box = object_with_id(name)
            self.assertEqual([prop(box, p) for p in ("decimals", "from", "to", "stepSize")], ["2", "0", top, step])
            self.node("""
            const svc = makeService({ [KEY]: 7.25 }), p = makePanel(svc);
            assert.strictEqual(expr(p, VALUE), 7.25);
            expr(p, MODIFIED)(6.75);
            assert.strictEqual(svc[KEY], 6.75);
            assert.deepStrictEqual(plain(svc.calls), [['saveConfig', { [KEY]: 6.75 }]]);
            """, KEY=key, VALUE=prop(box, "value"), MODIFIED=handler(box, "onModified"))
        total = PANEL[PANEL.index("component Total: Column"):]
        self.node("""
        const p = makePanel(makeService(), { total: { sub: '', valueSeconds: 13050, targetSeconds: 26100 } });
        assert.strictEqual(expr(p, TEXT)(), '50% of 7.25h');
        """, TEXT=handler(total[total.index("var parts = []") - 40:], "text"))

    def test_hourly_limit_matches_the_helper(self):
        box = object_with_id("hourlyLimitField")
        self.assertEqual((prop(box, "from"), prop(box, "to")), ("0", "5000"))

    def test_pomodoro_switch(self):
        at = PANEL.index("checked: clockify.pomodoroEnabled")
        opening, closing = enclosing(at)[0]
        self.node("""
        const svc = makeService({ pomodoroEnabled: true }), p = makePanel(svc);
        expr(p, CLICK)();
        assert.strictEqual(svc.pomodoroEnabled, false);
        expr(p, CLICK)();
        assert.deepStrictEqual(plain(svc.calls), [['saveConfig', { pomodoro: false }], ['saveConfig', { pomodoro: true }]]);
        """, CLICK=handler(PANEL[opening:closing + 1], "onClicked"))
        for needle in ("id: pomodoroWorkField", "id: pomodoroBreakField", "clockify.startPomodoro()",
                       'text: "Skip"', "checked: clockify.pomodoroAutoTimer"):
            around = [own_lines(o, c) for o, c in enclosing(PANEL.index(needle))]
            self.assertTrue(any(re.search(r"visible: clockify\.pomodoroEnabled\n", a) for a in around), needle)


class StringTests(PanelNodeTestCase):
    def test_catalog_and_panel_agree(self):
        used = set(re.findall(r'"(\w+(?:\.\w+)+)"', "\n".join(re.findall(r"strings\.tn?\(([^\n]*)", PANEL))))
        self.assertEqual(used, set(CATALOG))
        self.assertIn('Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }', PANEL)
        self.assertEqual(CATALOG["tabs.history"], "Dashboard")

    def test_all_history_states_its_real_limits(self):
        m = re.search(r"readonly property string periodSubtitle: (.*?)\n  readonly", PANEL, re.S)
        self.assertIsNotNone(m)
        self.node("""
        for (const mode of ['all', 'week']) {
          const p = makePanel(makeService(), { periodMode: mode, periodBounds: Model.computePeriodBounds(mode, 0, 'monday', '', '', new Date(2026, 11, 27)) });
          const text = expr(p, SUBTITLE);
          if (mode === 'all') assert.ok(/most/.test(text) && text.includes(DAYS) && text.includes(ENTRIES) && !text.includes('%'), text);
          else assert.strictEqual(text, p.periodBounds.subtitle);
        }
        """, SUBTITLE=m[1], DAYS=str(clockify.MAX_ENTRY_DAYS), ENTRIES=str(clockify.MAX_RECENT_ENTRIES))

    def test_project_names_cannot_fill_placeholders(self):
        m = re.search(r'text: (Model\.neutralizeMarkup\(strings\.t\(clockify\.readOnly.*?\)\))\n', PANEL, re.S)
        self.assertIsNotNone(m)
        self.node("""
        for (const readOnly of [true, false]) {
          const p = makePanel(makeService({ readOnly }), { tsCell: { modelData: { shortLabel: 'Mon', dayNum: '7 Dec' } },
                                                           tsRow: { modelData: { projectName: 'A %1 %2 %3' } } });
          assert.strictEqual(expr(p, TIP), 'A %1 %2 %3 · Mon 7 Dec' + (readOnly ? '' : ' (click to log)'));
        }
        """, TIP=m[1])


class RealPanelTests(unittest.TestCase):
    """test/qml/panel/tst_panel.qml: the whole panel, offscreen, with the installed Omarchy shell's components."""

    # Singletons that need audio or input services; the panel uses none of them.
    EMPTY = ("AudioNodes", "InputDevices", "InputMethodState", "PulseAudio", "UntypedInput")

    @classmethod
    def assemble(cls, work, shell, plugin_dir=PLUGIN_DIR):
        """Put the shell's components, the stand-ins and the plugin together under work."""
        here, imports, plugin = PLUGIN_DIR / "test" / "qml", work / "imports", work / "plugin"
        for module in ("Commons", "Ui"):
            shutil.copytree(shell / module, imports / "qs" / module)
        for name in cls.EMPTY:
            (imports / "qs" / "Commons" / (name + ".qml")).write_text("pragma Singleton\nimport QtQuick\nQtObject {}\n")
        shutil.copytree(here / "panel" / "imports", imports, dirs_exist_ok=True)
        for name in ("Process", "StubIo"):
            shutil.copy(here / "stubs" / "Quickshell" / "Io" / (name + ".qml"), imports / "Quickshell" / "Io")
        plugin.mkdir()
        for path in [*plugin_dir.glob("*.qml"), *plugin_dir.glob("*.js")]:
            shutil.copy(path, plugin)
        shutil.copytree(plugin_dir / "i18n", plugin / "i18n")
        source = (plugin / "Panel.qml").read_text(encoding="utf-8")
        end = source.rindex("}")
        (plugin / "Panel.qml").write_text(source[:end] + "  function xq(s) { return eval(s) }\n}\n", encoding="utf-8")
        shutil.copy(here / "panel" / "tst_panel.qml", work)

    def run_panel(self, group):
        """Run the test functions of one group; groups, so that they can run in parallel."""
        runner = shutil.which("qmltestrunner6") or "/usr/lib/qt6/bin/qmltestrunner"
        if not os.path.exists(runner):
            self.skipTest("Qt 6 qmltestrunner not installed")
        shell = Path(os.environ.get("OMARCHY_PATH") or "/usr/share/omarchy") / "shell"
        if not all((shell / d / "qmldir").is_file() for d in ("Commons", "Ui")):
            self.skipTest("Omarchy shell not installed")
        source = (PLUGIN_DIR / "test" / "qml" / "panel" / "tst_panel.qml").read_text(encoding="utf-8")
        names = [n for n in re.findall(r"function (test_\w+)\(", source) if not n.endswith("_data")]
        others = [n for n in names if n != "test_layout"]
        chosen = ["test_layout"] if group == "layout" else others[group::4]
        with tempfile.TemporaryDirectory() as tmp:
            self.assemble(Path(tmp), shell)
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QML_XHR_ALLOW_FILE_READ="1", HOME=tmp)
            proc = subprocess.run([runner, "-import", tmp + "/imports", "-input", tmp + "/tst_panel.qml",
                                   *("Panel::" + n for n in chosen)],
                                  capture_output=True, text=True, env=env, timeout=180, check=False)
        lines = proc.stdout.splitlines()
        report = "\n".join(line for line in lines if not line.startswith(("PASS", "QWARN")))
        self.assertEqual(proc.returncode, 0, report[-6000:] + proc.stderr[-2000:])
        for name in chosen:
            self.assertRegex(proc.stdout, r"PASS   : \S+::%s\(" % name)
        self.assertEqual([line for line in lines if line.startswith("QWARN") and "plugin/Panel.qml" in line], [])

    def test_layout(self):
        self.run_panel("layout")

    def test_behaviour_1(self):
        self.run_panel(0)

    def test_behaviour_2(self):
        self.run_panel(1)

    def test_behaviour_3(self):
        self.run_panel(2)

    def test_behaviour_4(self):
        self.run_panel(3)


if __name__ == "__main__":
    unittest.main()
