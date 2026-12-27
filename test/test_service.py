"""Service.qml logic run in node (as test_clockify.py does), and the QML fields and Service
itself loaded headless in qmltestrunner."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const qml = fs.readFileSync(DIR + '/Service.qml', 'utf8');
const assert = require('assert');

// From `marker`, up to and including the matching closing brace.
function block(marker, from) {
  const start = qml.indexOf(marker, from || 0);
  if (start === -1) throw new Error('Missing ' + marker);
  let depth = 0;
  for (let i = qml.indexOf('{', start + marker.length - 1); i < qml.length; i++) {
    if (qml[i] === '{') depth++;
    else if (qml[i] === '}' && --depth === 0) return qml.slice(start, i + 1);
  }
  throw new Error('Unclosed ' + marker);
}

const Model = {};
vm.createContext(Model);
vm.runInContext(fs.readFileSync(DIR + '/Model.js', 'utf8'), Model);
const functions = {};
for (const m of qml.matchAll(/^  function (\w+)\(/gm)) functions[m[1]] = block('  function ' + m[1] + '(');
const readOnlyExpr = /readonly property bool readOnly: (.+)/.exec(qml)[1];
const enabledHandler = /onPomodoroEnabledChanged: (.+)/.exec(qml)[1];

// Every function of the file, over the state they touch. runAction and notify are recorded.
function service(over) {
  const s = {
    Model, calls: [], notes: [], Date, noteTimer: { restart() {} },
    helperPath: '/tmp/clockify.py', ready: true, configured: true, authSource: 'api-key',
    running: { id: 'run-1', description: 'Work' }, tags: [], projects: [{ id: 'p1' }], recentEntries: [{ id: 'e1' }],
    actionProcess: { running: false, isConfigOnly: false }, keyProcess: { running: false }, _actionQueue: [], note: '', lastError: '', pendingCount: 2,
    defaultProjectId: 'p1', defaultTaskId: '', defaultTagIds: [], defaultBillable: false,
    pomodoroAutoTimer: true, pomodoroWorkMin: 25, pomodoroBreakMin: 5,
    pomodoroRunning: false, pomodoroPhase: 'work', pomodoroSecondsLeft: 0,
    discardFor: '', workspaceSwitchTarget: '', discardToken: '', _discardError: '', pendingArmTimer: { restart() {} },
    quotaRemaining: 30, _savedPrefs: {}, _configError: '', _configErrorSeq: 0, _mutationSeq: 4,
    _automated: false, _automaticOptions: [], _idleStop: null, _autoStopRetryMs: 0, _pomodoroSync: null, _pomodoroLeftAlone: null,
    userId: 'u1', workspaceId: 'w1', _pomodoroScope: { userId: 'u1', workspaceId: 'w1' },
  };
  vm.createContext(s);
  vm.runInContext(Object.values(functions).join('\n'), s);
  s.root = s;
  s.runAction = (cmd, expectsSnapshot, isConfigOnly, rollback) => { s.calls.push(cmd.concat(s._automaticOptions)); };
  s.notify = (title, body) => { s.notes.push([title, body]); };
  Object.defineProperty(s, 'readOnly', { get: () => vm.runInContext(readOnlyExpr, s) });
  Object.defineProperty(s, 'timing', { get: () => s.running !== null });
  let enabled = true;
  Object.defineProperty(s, 'pomodoroEnabled', {
    get: () => enabled,
    set: (v) => { if (v !== enabled) { enabled = v; vm.runInContext(enabledHandler, s); } },
  });
  return Object.assign(s, over || {});
}
const REFUSAL = 'Read-only Clockify Desktop session: add an API key in Settings to make changes';
"""


class ServiceFunctionTests(unittest.TestCase):
    def run_node(self, body):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = "const DIR = %s;\n" % json.dumps(str(PLUGIN_DIR)) + HARNESS + body
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_every_clockify_write_is_refused_in_a_read_only_session(self):
        # The writers are found by the helper command they build, so a new one cannot be missed.
        self.run_node(r"""
        const LOCAL = ['status', 'sync-pending', 'clear-pending', 'set-aside-queue', 'export-csv', 'switch-workspace',
                       'set-config', 'set-key', 'connect-desktop', 'clear-key'];
        const writers = Object.keys(functions).filter((name) => {
          const m = /helperPath,\s*"([a-z-]+)"/.exec(functions[name]);
          return m && !LOCAL.includes(m[1]);
        });
        assert.deepStrictEqual(writers.sort(), [
          'addManual', 'archiveProject', 'continueEntry', 'createClient', 'createProject', 'createTag', 'createTask',
          'deleteClient', 'deleteEntry', 'deleteProject', 'deleteTag', 'deleteTask', 'discard', 'duplicateEntry',
          'splitRunning', 'start', 'stopAt', 'updateEntry', 'updateRunning', 'updateTaskStatus']);
        for (const name of writers.concat(['stop'])) {
          const args = name === 'stopAt' ? [0, '', 'run-1'] : name === 'discard' ? ['run-1'] : ['x', 'y', 'z'];
          const live = service();
          live[name](...args);
          assert.strictEqual(live.calls.length, 1, name + ' runs with an API key');
          assert.strictEqual(live.lastError, '', name);

          const ro = service({ authSource: 'desktop-app' });
          const before = ro.running;
          ro[name](...args);
          assert.strictEqual(ro.calls.length, 0, name + ' reached the helper');
          assert.strictEqual(ro.running, before, name + ' changed the running timer');
          assert.strictEqual(ro.note, '', name + ' showed progress');
          assert.strictEqual(ro.lastError, REFUSAL, name);
          // Refused before anything else is looked at.
          const bare = service({ authSource: 'desktop-app', actionProcess: { running: true } });
          bare[name]();
          assert.strictEqual(bare.lastError, REFUSAL, name + ' without arguments');
        }
        """)

    def test_local_actions_stay_allowed_in_a_read_only_session(self):
        self.run_node(r"""
        const s = service({ authSource: 'desktop-app', pendingActionArmed: true, pendingConflictToken: 't', pendingConflictOpId: 'o',
                            pendingQueueToken: 'q', setAsideToken: 'a', _accountSeq: 0 });
        s.saveConfig({ panelWidth: 700 });
        s.fetchRange('2026-12-01', '2026-12-02');
        s.exportCsv('', '', '', '', '', 'all', '', false);
        s.switchWorkspace('w2');
        s.discardToken = 'w';
        s.confirmDiscard();
        s.syncPending(true);
        s.adoptPendingEntry('e9');
        s.clearPending();
        s.decideSetAside('discard');
        for (const command of ['clearKey', 'connectDesktop']) {
          s[command](); // asks first
          s.pendingActionArmed = true;
          s.confirmDiscard();
        }
        assert.strictEqual(s.calls.length, 11);
        assert.strictEqual(s.lastError, '');
        """)

    def test_config_save_result(self):
        self.run_node(r"""
        const saved = { ok: true, panelWidth: 600, pomodoroEnabled: true, dailyTargetHours: 7.5, hourlyRequestLimit: 100, pendingCount: 2 };
        for (const [code, out, err, want] of [
          [0, '{"ok": false, "error": "disk full", "configured": false, "pendingCount": 0, "panelWidth": 560}', '', 'disk full'],
          [2, '', 'usage: bad flag', 'usage: bad flag'],
          [0, 'oops', '', 'Could not read'],
          [0, '{}', '', 'no reason'],
        ]) {
          const s = service();
          s.applyConfigPayload(saved);
          s.panelWidth = 800; s.dailyTargetHours = 9; s.hourlyRequestLimit = 5;
          s._finishConfigSave(code, out, err, 4);
          assert.deepStrictEqual([s.panelWidth, s.dailyTargetHours, s.hourlyRequestLimit], [600, 7.5, 100]);
          assert.ok(s.lastError.startsWith('Settings not saved: ') && s.lastError.includes(want), s.lastError);
          assert.deepStrictEqual([s.configured, s.pendingCount, s.projects.length, s.running.id], [true, 2, 1, 'run-1']);
          s._finishConfigSave(0, JSON.stringify(Object.assign({}, saved, { panelWidth: 820 })), '', 5);
          assert.strictEqual(s.panelWidth, 820);
          assert.strictEqual(s.lastError, '');
        }
        // A save that works clears only the error of a save that did not.
        const s = service();
        s._finishConfigSave(1, '', 'boom', 4);
        s.lastError = 'Timer could not be stopped';
        s._finishConfigSave(0, JSON.stringify(saved), '', 5);
        assert.strictEqual(s.lastError, 'Timer could not be stopped');
        """)

    def test_countdown_end_and_skip_are_the_same_transition(self):
        self.run_node(r"""
        const seen = (s) => JSON.stringify([s.pomodoroRunning, s.pomodoroPhase, s.pomodoroSecondsLeft, s.notes, s.calls, s.lastError]);
        for (const phase of ['work', 'break'])
          for (const running of [null, { id: 'run-1' }])
            for (const authSource of ['api-key', 'desktop-app'])
              for (const pomodoroAutoTimer of [true, false])
                for (const busy of ['', 'actionProcess', 'keyProcess']) {
                  const state = { pomodoroRunning: true, pomodoroPhase: phase, running, authSource, pomodoroAutoTimer };
                  if (busy) state[busy] = { running: true };
                  const ended = service(Object.assign({ pomodoroSecondsLeft: 1 }, structuredClone(state)));
                  const skipped = service(Object.assign({ pomodoroSecondsLeft: 700 }, structuredClone(state)));
                  ended._pomodoroTick();
                  skipped.skipPomodoroPhase();
                  const at = JSON.stringify(state);
                  assert.strictEqual(seen(ended), seen(skipped), at);
                  assert.strictEqual(ended.pomodoroPhase, phase === 'work' ? 'break' : 'work', at);
                  assert.strictEqual(ended.notes.length, 1, at);
                  assert.strictEqual(ended.lastError, '', at); // a read-only session is skipped silently
                  const may = pomodoroAutoTimer && authSource === 'api-key';
                  const want = phase === 'work' ? (may && running ? ['stop'] : []) : (may && !running ? ['start'] : []);
                  // Busy: nothing yet; the same change follows once the queue drains, one time only.
                  assert.deepStrictEqual(ended.calls.map((c) => c[1]), busy ? [] : want, at);
                  if (busy) for (const s of [ended, skipped]) s[busy].running = false;
                  for (const s of [ended, skipped]) { s._startNextAction(); s._startNextAction(); }
                  assert.strictEqual(seen(ended), seen(skipped), at);
                  assert.deepStrictEqual(ended.calls.map((c) => c[1]), want, at);
                }
        const s = service({ pomodoroRunning: true, pomodoroSecondsLeft: 60 });
        s._pomodoroTick();
        assert.deepStrictEqual([s.pomodoroSecondsLeft, s.pomodoroPhase, s.notes.length], [59, 'work', 0]);
        """)

    def test_pomodoro_enabled_gates_and_stops_the_session(self):
        self.run_node(r"""
        const s = service({ running: null });
        s.startPomodoro();
        assert.deepStrictEqual([s.pomodoroRunning, s.pomodoroSecondsLeft, s.calls.length], [true, 1500, 1]);
        s.applyConfigPayload({ ok: true, pomodoroEnabled: false });
        assert.deepStrictEqual([s.pomodoroRunning, s.pomodoroSecondsLeft], [false, 0]);
        s.startPomodoro();
        assert.deepStrictEqual([s.pomodoroRunning, s.calls.length, s.notes.length], [false, 1, 1]);
        s.applyConfigPayload({ ok: true });
        assert.strictEqual(s.pomodoroEnabled, true); // on unless the helper says otherwise
        s.startPomodoro();
        s.pomodoroEnabled = false;
        assert.strictEqual(s.pomodoroRunning, false);

        const ro = service({ running: null, authSource: 'desktop-app' });
        ro.startPomodoro();
        assert.deepStrictEqual([ro.pomodoroRunning, ro.calls.length, ro.notes.length, ro.lastError], [true, 0, 1, '']);
        """)

    def test_idle_auto_stop_does_nothing_in_a_read_only_session(self):
        self.run_node(r"""
        const handler = block('onTriggered: {', qml.indexOf('id: automationTimer')).replace('onTriggered: ', '');
        for (const [authSource, calls] of [['api-key', 1], ['desktop-app', 0]]) {
          const s = service({ authSource, stopOnIdle: true, idleStopMin: 60, remindWhenIdle: false, lastAutoStoppedId: '',
                              running: { id: 'run-1', start: new Date(Date.now() - 7200000).toISOString() } });
          vm.runInContext('(function() ' + handler + ')()', s);
          assert.strictEqual(s.calls.length, calls, authSource);
          assert.strictEqual(s.notes.length, 0, 'nothing is known yet');
          assert.strictEqual(s.lastError, '');
          if (calls) assert.strictEqual(s.calls[0].slice(1).join(' '), 'stop --expected-id run-1 --expected-workspace w1 --expected-user u1');
        }
        """)

    def test_all_history_names_both_caps(self):
        self.run_node(r"""
        const all = Model.computePeriodBounds('all', 0, 'monday', '', '', new Date(2026, 11, 27));
        assert.strictEqual(all.title, 'All Loaded History');
        assert.strictEqual(all.subtitle, 'Up to 365 days or 500 entries');
        assert.deepStrictEqual([all.maxDays, all.maxEntries, all.startIso, all.endIso], [365, 500, '', '']);
        """)
        helper = (PLUGIN_DIR / "clockify.py").read_text(encoding="utf-8")
        self.assertRegex(helper, r"(?m)^MAX_ENTRY_DAYS = 365$")
        self.assertRegex(helper, r"(?m)^MAX_RECENT_ENTRIES = 500$")

    def test_saved_preferences_cover_every_preference_the_service_reads(self):
        self.run_node(r"""
        const read = new Set([...functions._showSavedPrefs.matchAll(/payload\.(\w+)/g)].map((m) => m[1]));
        assert.deepStrictEqual([...read].sort(), [...Model.CONFIG_PREF_KEYS].sort());
        """)


class ServiceAndFieldQmlTests(unittest.TestCase):
    def run_qml_test(self, name, locale="C.UTF-8"):
        runner = shutil.which("qmltestrunner6") or "/usr/lib/qt6/bin/qmltestrunner"
        if not os.path.exists(runner):
            self.skipTest("Qt 6 qmltestrunner not installed")
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", LC_ALL=locale)
        proc = subprocess.run([runner, "-import", str(PLUGIN_DIR / "test" / "qml" / "stubs"),
                               "-input", str(PLUGIN_DIR / "test" / "qml" / name)],
                              capture_output=True, text=True, env=env, timeout=120, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-2000:])
        self.assertRegex(proc.stdout, r"Totals: \d+ passed, 0 failed")
        self.assertNotRegex(proc.stdout + proc.stderr, r"ReferenceError|TypeError|Unable to assign")

    def test_service(self):
        self.run_qml_test("tst_service.qml")

    def test_number_field_with_a_point(self):
        self.run_qml_test("tst_number_field.qml")

    def test_number_field_with_a_comma(self):
        self.run_qml_test("tst_number_field.qml", "de_DE.UTF-8")

    def test_multi_select(self):
        self.run_qml_test("tst_multi_select.qml")


if __name__ == "__main__":
    unittest.main()
