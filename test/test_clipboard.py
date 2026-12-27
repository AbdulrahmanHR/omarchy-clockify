"""Bounded paste: clipboard.py, Model.clipboardPasteResult, and the QML fields that use them."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

import clipboard  # noqa: E402


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child of ours may linger as a zombie until reaped; that is not running.
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


class ClipboardHelperTests(unittest.TestCase):
    """clipboard.read_clipboard against fake paste commands (no compositor needed)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, body):
        """A fake wl-paste: a Python script whose stdout is the clipboard."""
        path = self.dir / ("fake_%d.py" % len(list(self.dir.iterdir())))
        path.write_text("import os, sys, time, subprocess\nout = sys.stdout.buffer\n" + textwrap.dedent(body), encoding="utf-8")
        return [sys.executable, "-I", str(path)]

    def read(self, body, max_bytes=1024, timeout=1.0):
        start = time.monotonic()
        result = clipboard.read_clipboard(max_bytes, timeout, command=self.fake(body))
        return result, time.monotonic() - start

    def test_plain_text_is_returned(self):
        result, _ = self.read("out.write('Fix login bug'.encode())\n")
        self.assertEqual(result, {"ok": True, "text": "Fix login bug"})

    def test_text_exactly_at_the_cap_is_accepted(self):
        result, _ = self.read("out.write(b'a' * 1024)\n", max_bytes=1024)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["text"]), 1024)

    def test_oversized_text_is_refused_without_reading_it_all(self):
        # An endless source: only cap + 1 bytes may be read before the reader is killed.
        pidfile = self.dir / "pid"
        result, elapsed = self.read(
            "open(%r, 'w').write(str(os.getpid()))\n"
            "while True:\n    out.write(b'x' * 65536); out.flush()\n" % str(pidfile),
            max_bytes=1024, timeout=3.0)
        self.assertEqual(result, {"ok": False, "reason": "too_large"})
        self.assertLess(elapsed, 2.0)
        self.assertFalse(_pid_alive(int(pidfile.read_text())))

    def test_one_byte_over_the_cap_is_refused(self):
        result, _ = self.read("out.write(b'a' * 1025)\n", max_bytes=1024)
        self.assertEqual(result, {"ok": False, "reason": "too_large"})

    def test_reads_stop_at_cap_plus_one(self):
        reads = []
        real_read = os.read

        def spy(fd, n):
            data = real_read(fd, n)
            reads.append(len(data))
            return data

        with unittest.mock.patch.object(clipboard.os, "read", side_effect=spy):
            result = clipboard.read_clipboard(100, 2.0, command=self.fake("out.write(b'y' * 100000)\n"))
        self.assertEqual(result["reason"], "too_large")
        self.assertLessEqual(sum(reads), 101)

    def test_silent_source_times_out_and_is_killed(self):
        pidfile = self.dir / "pid"
        result, elapsed = self.read(
            "open(%r, 'w').write(str(os.getpid()))\ntime.sleep(30)\n" % str(pidfile), timeout=0.5)
        self.assertEqual(result, {"ok": False, "reason": "timeout"})
        self.assertLess(elapsed, 2.0)
        self.assertFalse(_pid_alive(int(pidfile.read_text())))

    def test_trickling_source_hits_the_overall_deadline(self):
        # One byte every 50 ms stays under the cap forever; the deadline is for the whole read.
        result, elapsed = self.read("while True:\n    out.write(b'z'); out.flush(); time.sleep(0.05)\n", timeout=0.6)
        self.assertEqual(result, {"ok": False, "reason": "timeout"})
        self.assertLess(elapsed, 2.0)

    def test_source_that_closes_stdout_but_never_exits_times_out(self):
        result, elapsed = self.read("out.write(b'partial'); out.flush(); os.close(1)\ntime.sleep(30)\n", timeout=0.5)
        self.assertEqual(result, {"ok": False, "reason": "timeout"})
        self.assertLess(elapsed, 2.0)

    def test_whole_process_group_is_killed(self):
        # A source that hands the pipe to a grandchild: the grandchild must not survive either.
        pidfile = self.dir / "pid"
        for timeout in (0.5, 2.0, clipboard.HARD_MAX_TIMEOUT_SEC):  # a busy machine may not get as far as the grandchild in time
            result, elapsed = self.read(
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "open(%r, 'w').write(str(child.pid))\ntime.sleep(60)\n" % str(pidfile), timeout=timeout)
            self.assertEqual(result["reason"], "timeout")
            self.assertLess(elapsed, timeout + 10)
            if pidfile.exists() and pidfile.read_text():
                break
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 10  # far less than the grandchild would live on its own
        while _pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(_pid_alive(pid))

    def test_empty_clipboard(self):
        # wl-paste exits 1 with nothing on stdout when nothing (or no text) is copied.
        result, _ = self.read("sys.exit(1)\n")
        self.assertEqual(result, {"ok": False, "reason": "empty"})
        result, _ = self.read("pass\n")
        self.assertEqual(result, {"ok": False, "reason": "empty"})
        result, _ = self.read("out.write(b'\\r\\n')\n")
        self.assertEqual(result, {"ok": False, "reason": "empty"})

    def test_failed_read_with_output_is_not_inserted(self):
        result, _ = self.read("out.write(b'half'); out.flush(); sys.exit(2)\n")
        self.assertEqual(result, {"ok": False, "reason": "unavailable"})

    def test_non_utf8_clipboard_is_refused(self):
        result, _ = self.read("out.write(b'caf\\xe9 \\xff\\xfe')\n")
        self.assertEqual(result, {"ok": False, "reason": "not_text"})
        # A multibyte character cut by the cap can never be half-inserted either.
        result, _ = self.read("out.write('é'.encode() * 600)\n", max_bytes=1024)
        self.assertEqual(result, {"ok": False, "reason": "too_large"})

    def test_missing_paste_command(self):
        result = clipboard.read_clipboard(1024, 1.0, command=[str(self.dir / "no-such-wl-paste")])
        self.assertEqual(result, {"ok": False, "reason": "unavailable"})

    def test_single_line_normalization(self):
        result, _ = self.read("out.write('\\ufeffline one\\r\\nline two\\tx\\x00y\\x1b[31m\\n'.encode())\n")
        self.assertEqual(result, {"ok": True, "text": "line one line two xy[31m"})
        self.assertEqual(clipboard.normalize("a b c\x85d"), "a b c d")
        self.assertEqual(clipboard.normalize("\n\nkeep  inner  spaces\n"), "keep  inner  spaces")

    def test_paste_command_and_limits(self):
        self.assertEqual(clipboard.paste_command(False), ["wl-paste", "--no-newline", "--type", "text"])
        self.assertEqual(clipboard.paste_command(True), ["wl-paste", "--primary", "--no-newline", "--type", "text"])
        captured = {}

        def fake_read(max_bytes, timeout, primary):
            captured.update(max_bytes=max_bytes, timeout=timeout, primary=primary)
            return {"ok": True, "text": "x"}

        out = []
        with unittest.mock.patch.object(clipboard, "read_clipboard", side_effect=fake_read), \
                unittest.mock.patch.object(clipboard.sys, "stdout") as stdout:
            stdout.write.side_effect = out.append
            self.assertEqual(clipboard.main(["--primary", "--max-bytes", "16384", "--timeout", "2"]), 0)
        self.assertEqual(captured, {"max_bytes": 16384, "timeout": 2.0, "primary": True})
        self.assertEqual(json.loads("".join(out)), {"ok": True, "text": "x"})

    def test_hard_limits_cannot_be_raised_by_arguments(self):
        result, elapsed = self.read("time.sleep(30)\n", timeout=10_000)
        self.assertEqual(result["reason"], "timeout")
        self.assertLess(elapsed, clipboard.HARD_MAX_TIMEOUT_SEC + 1.5)
        result, _ = self.read("out.write(b'q' * (70 * 1024))\n", max_bytes=10 ** 9)
        self.assertEqual(result, {"ok": False, "reason": "too_large"})

    def test_cli_runs_isolated_and_prints_one_json_line(self):
        # The panel runs `python3 -I -S clipboard.py ...`; with no compositor wl-paste fails fast.
        env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
        env["XDG_RUNTIME_DIR"] = self.tmp.name
        proc = subprocess.run([sys.executable, "-I", "-S", str(PLUGIN_DIR / "clipboard.py"), "--timeout", "1"],
                              capture_output=True, text=True, env=env, timeout=10, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn(payload["reason"], ("empty", "unavailable"))


class PasteResultModelTests(unittest.TestCase):
    """Model.clipboardPasteResult: what the field inserts for each helper answer."""

    def run_node(self, body):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = """
        const fs = require('fs');
        const vm = require('vm');
        const ctx = {};
        vm.createContext(ctx);
        vm.runInContext(fs.readFileSync(%s, 'utf8'), ctx);
        const eq = (a, b, m) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(m + ': ' + JSON.stringify(a)); };
        """ % json.dumps(str(PLUGIN_DIR / "Model.js")) + body
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_results(self):
        self.run_node(r"""
        const R = ctx.clipboardPasteResult;
        eq(ctx.PASTE_MAX_BYTES, 16384, 'cap');
        eq(ctx.PASTE_TIMEOUT_SEC, 2, 'timeout');
        eq(R('{"ok": true, "text": "hello"}\n', 0, 10, 20), {insert: 'hello', note: ''}, 'fits');
        eq(R('{"ok": true, "text": "hello"}', 0, 3, 20).insert, 'hel', 'cut to room');
        if (!/20-character limit/.test(R('{"ok": true, "text": "hello"}', 0, 3, 20).note)) throw new Error('cut note');
        eq(R('{"ok": true, "text": "hello"}', 0, 0, 20).insert, '', 'full field');
        if (!/full/.test(R('{"ok": true, "text": "hello"}', 0, 0, 20).note)) throw new Error('full note');
        eq(R('{"ok": true, "text": "ab😀"}', 0, 3, 3).insert, 'ab', 'no split surrogate pair');
        for (const [reason, re] of [['too_large', /16 KB/], ['timeout', /2 s/], ['not_text', /UTF-8/], ['unavailable', /wl-paste/]]) {
          const r = R(JSON.stringify({ok: false, reason}), 0, 10, 20);
          eq(r.insert, '', reason);
          if (!re.test(r.note) || !/Nothing was pasted/.test(r.note)) throw new Error('note for ' + reason + ': ' + r.note);
        }
        eq(R('{"ok": false, "reason": "empty"}', 0, 10, 20), {insert: '', note: ''}, 'empty is silent');
        for (const [out, code] of [['', 0], ['not json', 0], ['{"ok": true, "text": "x"}', 1], ['null', 0], ['"x"', 0]]) {
          const r = R(out, code, 10, 20);
          eq(r.insert, '', 'bad output ' + out);
          if (!/Nothing was pasted/.test(r.note)) throw new Error('bad output note');
        }
        eq(R('{"ok": true, "text": 5}', 0, 10, 20), {insert: '', note: ''}, 'non-string text');
        """)


class BoundedFieldWiringTests(unittest.TestCase):
    """Every editable text input in the plugin's QML goes through the bounded paste."""

    QML = sorted(p.name for p in PLUGIN_DIR.glob("*.qml"))

    def read(self, name):
        return (PLUGIN_DIR / name).read_text(encoding="utf-8")

    def test_no_native_text_input_left_in_the_panel(self):
        panel = self.read("Panel.qml")
        for raw in ("TextField", "TextInput", "TextEdit", "TextArea", "SearchableDropdown", "MultiSelect",
                    "NumberField", "FilterInput", "SearchField", "SpinBox"):
            self.assertIsNone(re.search(r"(?<![\w.])%s\s*\{" % raw, panel), raw)
        self.assertEqual(len(re.findall(r"\bBoundedTextField\s*\{", panel)), 11)
        self.assertEqual(len(re.findall(r"\bBoundedSearchableDropdown\s*\{", panel)), 9)
        self.assertEqual(len(re.findall(r"\bBoundedMultiSelect\s*\{", panel)), 3)
        self.assertEqual(len(re.findall(r"\bBoundedNumberField\s*\{", panel)), 12)

    def test_api_key_fields_are_secret_edits_not_text_inputs(self):
        panel = self.read("Panel.qml")
        for field_id in ("keyField", "settingsKeyField"):
            self.assertRegex(panel, r"\bBoundedSecretField \{\s*id: %s\n\s*maximumLength: \d+" % field_id)
            self.assertNotRegex(panel, r"BoundedTextField \{\s*id: %s\b" % field_id)
        self.assertEqual(len(re.findall(r"\bBoundedSecretField\s*\{", panel)), 2)
        for expr in ("commitKeyFrom(keyField)", "commitKeyFrom(settingsKeyField)", "keyField.clear()",
                     "settingsKeyField.clear()", "keyField.length > 0", "settingsKeyField.length > 0"):
            self.assertIn(expr, panel)
        # The key is read in two places: when it is sent, and when the user confirms that.
        self.assertEqual(re.findall(r"function commitKeyFrom\(field\) \{\n\s*(.*)", panel), ["var key = field.secret()"])
        self.assertEqual(len(re.findall(r"\bcommitKeyFrom\(", panel)), 3)
        self.assertIn("(settingsKeyField.visible ? settingsKeyField : keyField).secret()", panel)
        self.assertEqual(len(re.findall(r"\bsecret\(", panel)), 2)
        self.assertNotRegex(panel, r"\b_secret\b")
        self.assertNotRegex(panel, r"(?:keyField|settingsKeyField)\.text\b")

    def test_no_masked_text_control_anywhere(self):
        # A masked TextEdit/TextInput still holds the key for accessibility clients (AT-SPI).
        for name in self.QML:
            code = re.sub(r"//[^\n]*", "", self.read(name))
            self.assertNotRegex(code, r"\bpassword\s*:", name)
            self.assertNotRegex(code, r"\becho[Mm]ode\b", name)
            self.assertNotRegex(code, r"\bpasswordCharacter\b", name)
        secret = self.read("SecretEdit.qml")
        self.assertRegex(secret, r"\nItem \{")
        code = re.sub(r"//[^\n]*", "", secret)
        for raw in ("TextEdit", "TextInput", "TextField", "TextArea"):
            self.assertNotRegex(code, r"(?<![\w.])%s\b" % raw, raw)
        # Top-level members only (the placeholder Text and menu items have their own `text`).
        self.assertNotRegex(code, r"(?m)^  (?:(?:readonly )?property \w+ )?(?:text|displayText|inputMask)\s*:", "no text property")
        self.assertIn("Accessible.passwordEdit: true", secret)
        self.assertIn("Accessible.role: Accessible.EditableText", secret)
        self.assertIn("paster.handleKey(event)", secret)
        self.assertRegex(self.read("BoundedSecretField.qml"), r"\nSecretEdit \{")

    def test_every_panel_text_field_sets_a_length_cap(self):
        panel = self.read("Panel.qml")
        fields = list(re.finditer(r"\bBoundedTextField\s*\{", panel))
        self.assertEqual(len(fields), 11)
        for m in fields:
            head = panel[m.end():m.end() + 120]
            self.assertRegex(head, r"maximumLength: \d+", head)

    def test_no_text_input_anywhere_in_the_plugin(self):
        # A writable TextInput (the base of every Controls TextField and SpinBox input) reads
        # the whole clipboard offer on each clipboard change on Qt 6.11/6.12.0. The only text
        # input is SingleLineEdit, a TextEdit.
        for name in self.QML:
            src = self.read(name)
            for raw in ("TextInput", "TextField", "TextArea", "SearchField", "ComboBox", "FilterInput",
                        "SearchableDropdown", "MultiSelect", "NumberField"):
                self.assertEqual(re.findall(r"(?<![\w.])%s\s*\{" % raw, src), [], "%s in %s" % (raw, name))
            edits = re.findall(r"(?<![\w.])TextEdit\s*\{", src)
            self.assertEqual(len(edits), 1 if name == "SingleLineEdit.qml" else 0, name)
            spins = re.findall(r"(?<![\w.])(?:QQC\.)?SpinBox\s*\{", src)
            if name == "BoundedNumberField.qml":
                self.assertEqual(len(spins), 1)
                self.assertIn("contentItem: SingleLineEdit {", src)
            else:
                self.assertEqual(spins, [], name)
        self.assertRegex(self.read("BoundedTextField.qml"), r"\nSingleLineEdit \{")
        single = self.read("SingleLineEdit.qml")
        self.assertRegex(single, r"\nTextEdit \{")
        self.assertIn("textFormat: TextEdit.PlainText", single)

    def test_shell_controls_the_panel_uses_have_no_text_input(self):
        ui = Path("/usr/share/omarchy/shell/Ui")
        if not ui.is_dir():
            self.skipTest("Omarchy shell not installed")
        used = set()
        for name in self.QML:
            used.update(re.findall(r"(?<![\w.])([A-Z]\w+)\s*\{", self.read(name)))
        shell_types = sorted(t for t in used if (ui / (t + ".qml")).exists())
        self.assertIn("Button", shell_types)
        for t in shell_types:
            src = (ui / (t + ".qml")).read_text(encoding="utf-8")
            for raw in ("TextInput", "TextField", "TextEdit", "TextArea", "SearchField", "SpinBox", "ComboBox",
                        "FilterInput", "SearchableDropdown", "MultiSelect", "NumberField"):
                self.assertEqual(re.findall(r"(?<![\w.])%s\s*\{" % raw, src), [], "%s in shell %s" % (raw, t))

    def test_single_line_edit_closes_every_native_paste_path(self):
        src = self.read("SingleLineEdit.qml")
        self.assertIn("if (paster.handleKey(event)) return", src)
        self.assertIn("QQC.ContextMenu.menu: editMenu", src)
        paste_item = re.search(r'text: "Paste"\s*\n\s*enabled: [^\n]*\n\s*onTriggered: ([^\n]*)', src)
        self.assertEqual(paste_item.group(1).strip(), "paster.request(false)")
        self.assertIn("BoundedPaste { id: paster }", src)
        paster = self.read("BoundedPaste.qml")
        self.assertIn("event.matches(StandardKey.Paste)", paster)
        self.assertIn("acceptedButtons: Qt.MiddleButton", paster)
        self.assertIn('"--max-bytes", String(paster.maxBytes)', paster)
        self.assertIn("Model.clipboardPasteResult", paster)
        for name in self.QML:
            code = re.sub(r"//[^\n]*", "", self.read(name))
            self.assertNotRegex(code, r"\.paste\(\)|clipboardText|mimeData", name)

    def test_vendored_dropdowns_and_number_field_use_the_bounded_input(self):
        for name in ("BoundedSearchableDropdown.qml", "BoundedMultiSelect.qml"):
            src = self.read(name)
            self.assertRegex(src, r"BoundedTextField \{\n\s*id: searchField\n\s*maximumLength: \d+", name)
        num = self.read("BoundedNumberField.qml")
        block = num[num.index("contentItem: SingleLineEdit {"):]
        self.assertIn("maximumLength: 9", block)
        self.assertIn("rejectPattern:", block)

    def run_qml_test(self, name):
        runner = shutil.which("qmltestrunner6") or "/usr/lib/qt6/bin/qmltestrunner"
        if not os.path.exists(runner):
            self.skipTest("Qt 6 qmltestrunner not installed")
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        proc = subprocess.run([runner, "-import", str(PLUGIN_DIR / "test" / "qml" / "stubs"),
                               "-input", str(PLUGIN_DIR / "test" / "qml" / name)],
                              capture_output=True, text=True, env=env, timeout=120, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-2000:])
        self.assertRegex(proc.stdout, r"Totals: \d+ passed, 0 failed")

    def test_qml_headless_paste_paths(self):
        self.run_qml_test("tst_bounded_paste.qml")

    def test_qml_headless_single_line_inputs(self):
        self.run_qml_test("tst_single_line.qml")

    def test_qml_headless_secret_edit(self):
        self.run_qml_test("tst_secret_edit.qml")


@unittest.skipUnless(os.environ.get("CLOCKIFY_WAYLAND_PROBE") == "1",
                     "set CLOCKIFY_WAYLAND_PROBE=1 (needs sway, wl-copy and Qt 6's qml tool)")
class WaylandClipboardProbeTests(unittest.TestCase):
    """On a private headless sway, another client offers a slow clipboard (one byte every
    0.2 s for 6 s) while the plugin's fields exist. Set QT_ROOT to an extracted older Qt
    (e.g. 6.12.0) to run the same probes on it."""

    def probe(self, name):
        proc = subprocess.run([str(PLUGIN_DIR / "test" / "wayland" / "run_probe.sh"),
                               str(PLUGIN_DIR / "test" / "wayland" / name)],
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        values = dict(line.split("=", 1) for line in proc.stdout.split() if "=" in line)
        return int(values["maxGapMs"]), int(values["reads"])

    def test_plugin_fields_never_read_the_offer(self):
        gap, reads = self.probe("probe_fields.qml")
        self.assertEqual(reads, 0)
        self.assertLess(gap, 500)

    def test_control_text_input_on_an_affected_qt_does_read_it(self):
        if not os.environ.get("QT_ROOT"):
            self.skipTest("set QT_ROOT to an extracted Qt 6.11/6.12.0 to show the control stalling")
        gap, reads = self.probe("probe_textinput.qml")
        self.assertGreaterEqual(reads, 1)
        self.assertGreater(gap, 3000)


@unittest.skipUnless(os.environ.get("CLOCKIFY_WAYLAND_PROBE") == "1",
                     "set CLOCKIFY_WAYLAND_PROBE=1 (needs sway, wtype, dbus-run-session, at-spi and python gi Atspi)")
class AtspiLeakProbeTests(unittest.TestCase):
    """On a private headless sway with a private D-Bus session and AT-SPI bus, the same kind of
    secret is typed into v1.3.22's masked TextEdit (control) and into BoundedSecretField; every
    node of the app's AT-SPI tree is then read. The control must leak (the probe works), the
    new field must not."""

    def test_secret_edit_is_not_readable_over_atspi_but_the_old_password_field_is(self):
        proc = subprocess.run([str(PLUGIN_DIR / "test" / "wayland" / "run_atspi.sh")],
                              capture_output=True, text=True, timeout=120, check=False)
        out = proc.stdout
        self.assertEqual(proc.returncode, 0, out + proc.stderr)
        self.assertIn("typed control=16 fresh=16", out)
        self.assertRegex(out, r"RESULT leaks=\d+ nodes=\d+")
        leaked = {line.split()[1] for line in out.splitlines() if line.startswith("LEAK ")}
        self.assertEqual(leaked, {"control"}, out)
        self.assertRegex(out, r"NODE \S+ role=password text textIface=True chars=0")


if __name__ == "__main__":
    unittest.main()
