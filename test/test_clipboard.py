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
        result, elapsed = self.read(
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "open(%r, 'w').write(str(child.pid))\ntime.sleep(30)\n" % str(pidfile), timeout=0.5)
        self.assertEqual(result["reason"], "timeout")
        self.assertLess(elapsed, 2.5)
        deadline = time.monotonic() + 2
        while _pid_alive(int(pidfile.read_text())) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(_pid_alive(int(pidfile.read_text())))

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
        self.assertEqual(len(re.findall(r"\bBoundedTextField\s*\{", panel)), 13)
        self.assertEqual(len(re.findall(r"\bBoundedSearchableDropdown\s*\{", panel)), 9)
        self.assertEqual(len(re.findall(r"\bBoundedMultiSelect\s*\{", panel)), 3)
        self.assertEqual(len(re.findall(r"\bBoundedNumberField\s*\{", panel)), 12)

    def test_every_panel_text_field_sets_a_length_cap(self):
        panel = self.read("Panel.qml")
        fields = list(re.finditer(r"\bBoundedTextField\s*\{", panel))
        self.assertEqual(len(fields), 13)
        for m in fields:
            head = panel[m.end():m.end() + 120]
            self.assertRegex(head, r"maximumLength: \d+", head)

    def test_only_bounded_components_declare_raw_inputs(self):
        for name in self.QML:
            src = self.read(name)
            for raw in ("TextInput", "TextEdit", "TextArea", "SearchField"):
                found = re.findall(r"(?<![\w.])%s\s*\{" % raw, src)
                if name == "BoundedNumberField.qml" and raw == "TextInput":
                    self.assertEqual(len(found), 1)
                    continue
                self.assertEqual(found, [], "%s in %s" % (raw, name))
            fields = re.findall(r"(?<![\w.])TextField\s*\{", src)
            self.assertEqual(len(fields), 1 if name == "BoundedTextField.qml" else 0, name)

    def test_bounded_text_field_closes_every_native_paste_path(self):
        src = self.read("BoundedTextField.qml")
        self.assertIn("Keys.onPressed: function(event) { paster.handleKey(event) }", src)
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
            self.assertNotRegex(self.read(name), r"\.paste\(\)|clipboardText", name)

    def test_vendored_dropdowns_and_number_field_use_the_bounded_input(self):
        for name in ("BoundedSearchableDropdown.qml", "BoundedMultiSelect.qml"):
            src = self.read(name)
            self.assertRegex(src, r"BoundedTextField \{\n\s*id: searchField\n\s*maximumLength: \d+", name)
            self.assertIn("if (searchField.handlePasteKey(event)) return", src)
        num = self.read("BoundedNumberField.qml")
        block = num[num.index("contentItem: TextInput {"):]
        self.assertIn("maximumLength: 9", block)
        self.assertIn("Keys.onPressed: function(event) { numberPaste.handleKey(event) }", block)
        self.assertIn("BoundedPaste { id: numberPaste }", block)

    def test_qml_headless_paste_paths(self):
        runner = shutil.which("qmltestrunner6") or "/usr/lib/qt6/bin/qmltestrunner"
        if not os.path.exists(runner):
            self.skipTest("Qt 6 qmltestrunner not installed")
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        proc = subprocess.run([runner, "-import", str(PLUGIN_DIR / "test" / "qml" / "stubs"),
                               "-input", str(PLUGIN_DIR / "test" / "qml" / "tst_bounded_paste.qml")],
                              capture_output=True, text=True, env=env, timeout=120, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-2000:])
        self.assertRegex(proc.stdout, r"Totals: \d+ passed, 0 failed")


if __name__ == "__main__":
    unittest.main()
