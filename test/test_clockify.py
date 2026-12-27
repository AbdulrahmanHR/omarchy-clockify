#!/usr/bin/env python3
"""Unit tests for io.github.abdulrahmanhr.clockify backend and Model.js."""

import base64
import contextlib
import csv
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

import clockify  # noqa: E402


def _assert_only_target_reads(test, api, target_id, workspace_id="w1", msg=None):
    """No writes at all; the only allowed call is a GET of the bound target (already-applied check)."""
    for c in api.call.call_args_list:
        test.assertEqual(c.args[0], "GET", msg=msg)
        test.assertEqual(c.args[1], "/workspaces/%s/time-entries/%s" % (workspace_id, target_id), msg=msg)


class ClockifyHelperTests(unittest.TestCase):
    def test_parse_stamp_utc_and_offset(self):
        dt = clockify.parse_stamp("2026-11-17T14:10:53Z")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.year, 2026)
        self.assertEqual(dt.hour, 14)
        self.assertEqual(dt.tzinfo, timezone.utc)

        dt_off = clockify.parse_stamp("2026-11-17T17:10:53+03:00")
        self.assertEqual(dt_off.astimezone(timezone.utc), dt)

    def test_parse_user_datetime_hhmm(self):
        utc_dt = clockify.parse_user_datetime("09:30", date_hint="2026-11-17")
        local_dt = utc_dt.astimezone()
        self.assertEqual(local_dt.strftime("%Y-%m-%d %H:%M"), "2026-11-17 09:30")

    def test_parse_user_datetime_rejects_bad(self):
        with self.assertRaises(clockify.ApiError):
            clockify.parse_user_datetime("25:99", date_hint="today")
        with self.assertRaises(clockify.ApiError):
            clockify.parse_user_datetime("10:00", date_hint="not-a-date")

    def test_parse_local_date(self):
        d = clockify._parse_local_date("2026-11-17")
        self.assertEqual((d.year, d.month, d.day), (2026, 11, 17))
        with self.assertRaises(clockify.ApiError):
            clockify._parse_local_date("2026-99-99")

    def test_snappy_decompress_literal(self):
        compressed = bytes([0x05, 0x10]) + b"hello"
        self.assertEqual(clockify._snappy_decompress(compressed), b"hello")

    def test_decode_jwt_claims(self):
        header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
        payload = base64.urlsafe_b64encode(
            json.dumps({"type": "access", "iat": 100, "exp": 200}).encode()
        ).rstrip(b"=").decode()
        claims = clockify._decode_jwt_claims(f"{header}.{payload}.sig")
        self.assertEqual(claims["type"], "access")
        self.assertEqual(claims["exp"], 200)

    def test_entry_view_extracts_project_task_tags(self):
        projects_by_id = {
            "p1": {
                "id": "p1",
                "name": "Dev",
                "color": "#039BE5",
                "clientName": "Acme",
                "tasks": [{"id": "t1", "name": "Build"}],
            }
        }
        raw = {
            "id": "e1",
            "description": "Write plugin",
            "projectId": "p1",
            "taskId": "t1",
            "tagIds": ["g1"],
            "tags": [{"id": "g1", "name": "Urgent"}],
            "billable": True,
            "timeInterval": {
                "start": "2026-11-17T10:00:00Z",
                "end": "2026-11-17T11:30:00Z",
            },
        }
        view = clockify.entry_view(raw, projects_by_id, today_date=datetime(2026, 11, 17).date())
        self.assertEqual(view["seconds"], 5400)
        self.assertEqual(view["projectName"], "Dev")
        self.assertEqual(view["taskName"], "Build")
        self.assertEqual(view["tagNames"], ["Urgent"])
        self.assertTrue(view["billable"])
        self.assertFalse(view["running"])

    def test_export_csv_filters_and_writes(self):
        fake_snap = {
            "loadedStartDate": "2026-11-01",
            "loadedEndDate": "2026-11-17",
            "recentEntries": [
                {
                    "id": "e1",
                    "dateIso": "2026-11-17",
                    "startLocal": "09:00",
                    "endLocal": "10:30",
                    "seconds": 5400,
                    "description": "Ship dashboard",
                    "projectId": "p1",
                    "projectName": "Omarchy",
                    "clientName": "",
                    "taskId": "t1",
                    "taskName": "UI",
                    "tagIds": ["g1"],
                    "tagNames": ["Dev"],
                    "billable": True,
                    "dateLabel": "Today",
                },
                {
                    "id": "e2",
                    "dateIso": "2026-11-16",
                    "startLocal": "11:00",
                    "endLocal": "12:00",
                    "seconds": 3600,
                    "description": "Internal sync",
                    "projectId": "p2",
                    "projectName": "Ops",
                    "clientName": "",
                    "taskId": "",
                    "taskName": "",
                    "tagIds": [],
                    "tagNames": [],
                    "billable": False,
                    "dateLabel": "Yesterday",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_csv = Path(tmp) / "report.csv"
            args = clockify.build_parser().parse_args([
                "export-csv",
                "--start-date", "2026-11-01",
                "--end-date", "2026-11-17",
                "--billable", "billable",
                "--output", str(out_csv),
            ])
            ident = clockify.Identity("u1", "w1", "Tester")
            with mock.patch.object(clockify, "load_config", return_value={}), \
                 mock.patch.object(clockify, "open_client", return_value=(mock.MagicMock(), ident, "api-key")), \
                 mock.patch.object(clockify, "snapshot", return_value=fake_snap), \
                 mock.patch.object(clockify, "remember_host"):
                res = clockify.cmd_export_csv(args)

            self.assertTrue(res["ok"])
            self.assertIn("Exported 1 entries", res["note"])
            with open(out_csv, encoding="utf-8") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1][3], "1:30:00")
            self.assertEqual(rows[1][5], "Ship dashboard")
            self.assertEqual(rows[1][10], "Yes")

    def test_export_csv_private_permissions_and_overwrite_guard(self):
        fake_snap = {
            "loadedStartDate": "2026-11-01",
            "loadedEndDate": "2026-11-17",
            "recentEntries": [
                {
                    "id": "e1",
                    "dateIso": "2026-11-17",
                    "startLocal": "09:00",
                    "endLocal": "10:00",
                    "seconds": 3600,
                    "description": "Account A entry",
                    "projectId": "p1",
                    "projectName": "Proj",
                    "clientName": "",
                    "taskId": "",
                    "taskName": "",
                    "tagIds": [],
                    "tagNames": [],
                    "billable": False,
                    "dateLabel": "Today",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_csv = Path(tmp) / "report.csv"
            ident = clockify.Identity("u1", "w1", "Tester")
            old_umask = os.umask(0o022)
            try:
                args = clockify.build_parser().parse_args([
                    "export-csv",
                    "--start-date", "2026-11-01",
                    "--end-date", "2026-11-17",
                    "--output", str(out_csv),
                ])
                with mock.patch.object(clockify, "load_config", return_value={}), \
                     mock.patch.object(clockify, "open_client", return_value=(mock.MagicMock(), ident, "api-key")), \
                     mock.patch.object(clockify, "snapshot", return_value=fake_snap), \
                     mock.patch.object(clockify, "remember_host"):
                    res1 = clockify.cmd_export_csv(args)

                self.assertTrue(res1["ok"])
                self.assertEqual(stat.S_IMODE(out_csv.stat().st_mode), 0o600)
                original_content = out_csv.read_text(encoding="utf-8")

                # Without --overwrite, existing report must not be replaced
                fake_snap["recentEntries"][0]["description"] = "Account B entry"
                with mock.patch.object(clockify, "load_config", return_value={}), \
                     mock.patch.object(clockify, "open_client", return_value=(mock.MagicMock(), ident, "api-key")), \
                     mock.patch.object(clockify, "snapshot", return_value=fake_snap), \
                     mock.patch.object(clockify, "remember_host"):
                    res2 = clockify.cmd_export_csv(args)

                self.assertFalse(res2["ok"])
                self.assertTrue(res2.get("exportExists"))
                self.assertEqual(res2.get("exportPath"), str(out_csv))
                self.assertEqual(out_csv.read_text(encoding="utf-8"), original_content)

                # With --overwrite, report is replaced and keeps 0600 permissions
                os.chmod(out_csv, 0o644)
                args_overwrite = clockify.build_parser().parse_args([
                    "export-csv",
                    "--start-date", "2026-11-01",
                    "--end-date", "2026-11-17",
                    "--output", str(out_csv),
                    "--overwrite",
                ])
                with mock.patch.object(clockify, "load_config", return_value={}), \
                     mock.patch.object(clockify, "open_client", return_value=(mock.MagicMock(), ident, "api-key")), \
                     mock.patch.object(clockify, "snapshot", return_value=fake_snap), \
                     mock.patch.object(clockify, "remember_host"):
                    res3 = clockify.cmd_export_csv(args_overwrite)

                self.assertTrue(res3["ok"])
                self.assertIn("Account B entry", out_csv.read_text(encoding="utf-8"))
                self.assertEqual(stat.S_IMODE(out_csv.stat().st_mode), 0o600)
            finally:
                os.umask(old_umask)

    def test_manifest_meets_marketplace_field_limits(self):
        manifest = json.loads((PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))
        limits = {
            "id": 128,
            "name": 120,
            "version": 64,
            "author": 120,
            "description": 500,
            "license": 120,
        }
        for key, max_len in limits.items():
            if key in manifest:
                val = str(manifest[key]).strip()
                self.assertTrue(val, f"{key} must not be empty")
                self.assertLessEqual(len(val), max_len, f"{key} exceeds {max_len} chars ({len(val)})")

    def test_qml_plain_text_and_model_markup_safety(self):
        qml_text = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        text_blocks = list(re.finditer(r"\bText\s*\{", qml_text))
        self.assertGreater(len(text_blocks), 15)
        for m in text_blocks:
            snippet = qml_text[m.start():m.start() + 500]
            self.assertIn("textFormat: Text.PlainText", snippet)

    def test_model_js_dashboard_analytics(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        model_path = PLUGIN_DIR / "Model.js"
        script = f"""
        const fs = require('fs');
        const vm = require('vm');
        const ctx = {{}};
        vm.createContext(ctx);
        vm.runInContext(fs.readFileSync({json.dumps(str(model_path))}, 'utf8'), ctx);

        const now = new Date(2026, 10, 17, 15, 0, 0); // 2026-11-17
        const weekBounds = ctx.computePeriodBounds('week', 0, 'monday', '', '', now);
        if (weekBounds.startIso !== '2026-11-16' || weekBounds.endIso !== '2026-11-22') {{
          throw new Error('Bad week bounds: ' + JSON.stringify(weekBounds));
        }}
        const monthBounds = ctx.computePeriodBounds('month', 0, 'monday', '', '', now);
        if (monthBounds.startIso !== '2026-11-01' || monthBounds.endIso !== '2026-11-30') {{
          throw new Error('Bad month bounds: ' + JSON.stringify(monthBounds));
        }}

        const entries = [
          {{ id: '1', dateIso: '2026-11-17', dateLabel: 'Today', startLocal: '09:00', seconds: 3600, billable: true, projectId: 'p1', projectName: 'Alpha', projectColor: '#039BE5', taskId: 't1', taskName: 'Build', tagIds: ['g1'], tagNames: ['Code'], description: 'Work A' }},
          {{ id: '2', dateIso: '2026-11-16', dateLabel: 'Yesterday', startLocal: '14:00', seconds: 1800, billable: false, projectId: 'p2', projectName: 'Beta', projectColor: '#009688', taskId: '', taskName: '', tagIds: [], tagNames: [], description: 'Sync' }},
          {{ id: '3', dateIso: '2026-11-02', dateLabel: 'Mon, 02 Nov', startLocal: '10:00', seconds: 7200, billable: true, projectId: 'p1', projectName: 'Alpha', projectColor: '#039BE5', taskId: 't1', taskName: 'Build', tagIds: ['g1'], tagNames: ['Code'], description: 'Earlier' }}
        ];

        const filteredWeek = ctx.filterDashboardEntries(entries, weekBounds, {{ billableMode: 'all' }});
        if (filteredWeek.length !== 2) throw new Error('Expected 2 week entries, got ' + filteredWeek.length);

        const dashWeek = ctx.buildDashboard(filteredWeek, weekBounds, 'week', 'monday', now);
        if (dashWeek.totalSeconds !== 5400 || dashWeek.billableSeconds !== 3600 || dashWeek.billablePercent !== 67) {{
          throw new Error('Unexpected KPIs: ' + JSON.stringify(dashWeek));
        }}
        if (dashWeek.chartBars.length !== 7) throw new Error('Expected 7 week bars');
        if (dashWeek.groupedByDate.length !== 2) throw new Error('Expected 2 date groups');

        const dayBounds = ctx.computePeriodBounds('day', 0, 'monday', '', '', now);
        const dashDay = ctx.buildDashboard([entries[0]], dayBounds, 'day', 'monday', now);
        if (dashDay.chartBars.length !== 8 || dashDay.chartBars[3].seconds !== 3600) {{
          throw new Error('Expected 8 day bars with slot 3 = 3600');
        }}

        const safe = ctx.neutralizeMarkup('<img src="https://x.invalid/a">');
        if (safe.includes('<') || safe.includes('>')) throw new Error('Markup not neutralized');

        // Time/Date stepping, rounding, duration formatting, grouping & weekly timesheet
        if (ctx.stepTimeHhMm('09:00', 5, now) !== '09:05') throw new Error('step +5 failed');
        if (ctx.stepTimeHhMm('00:02', -5, now) !== '23:57') throw new Error('step wrap back failed');
        if (ctx.stepTimeHhMm('23:58', 10, now) !== '00:08') throw new Error('step wrap fwd failed');
        if (ctx.roundTimeHhMm('09:07', 5, now) !== '09:05') throw new Error('round down failed');
        if (ctx.roundTimeHhMm('09:08', 5, now) !== '09:10') throw new Error('round up failed');
        if (ctx.roundTimeHhMm('23:58', 15, now) !== '00:00') throw new Error('round midnight failed');
        if (ctx.stepDateIso('2026-11-18', 1, now) !== '2026-11-19') throw new Error('stepDateIso +1 failed');
        if (ctx.stepDateIso('today', -1, now) !== '2026-11-16') throw new Error('stepDateIso today -1 failed');
        if (ctx.formatDurationByMode(5400, 'compact') !== '1h 30m') throw new Error('compact fmt failed');
        if (ctx.formatDurationByMode(5400, 'full') !== '1:30:00') throw new Error('full fmt failed');
        if (ctx.formatDurationByMode(5400, 'decimal') !== '1.50h') throw new Error('decimal fmt failed');

        const dupEntries = [
          {{ id: 'a1', dateIso: '2026-11-17', dateLabel: 'Today', startLocal: '09:00', endLocal: '09:30', seconds: 1800, billable: true, projectId: 'p1', projectName: 'Alpha', taskId: '', taskName: '', tagIds: [], tagNames: [], description: 'API' }},
          {{ id: 'a2', dateIso: '2026-11-17', dateLabel: 'Today', startLocal: '11:00', endLocal: '12:00', seconds: 3600, billable: true, projectId: 'p1', projectName: 'Alpha', taskId: '', taskName: '', tagIds: [], tagNames: [], description: 'API' }}
        ];
        const grouped = ctx.groupSimilarDayEntries(dupEntries);
        if (grouped.length !== 1 || grouped[0].count !== 2 || grouped[0].totalSeconds !== 5400 || grouped[0].startLocal !== '09:00' || grouped[0].endLocal !== '12:00') {{
          throw new Error('groupSimilarDayEntries failed: ' + JSON.stringify(grouped));
        }}

        const ts = ctx.buildWeeklyTimesheet(entries, [{{ id: 'p1', name: 'Alpha', billable: true }}, {{ id: 'p2', name: 'Beta', billable: false }}], 'monday', 0, now);
        if (ts.days.length !== 7 || ts.grandTotalSeconds !== 5400 || ts.rows.length < 2) {{
          throw new Error('buildWeeklyTimesheet failed: ' + JSON.stringify(ts));
        }}

        // QML sequence-like tag arrays (where Array.isArray() is false) & workspace tag fallback
        const qmlSeq = {{ 0: 't1', 1: 't2', length: 2 }};
        const arr = ctx.toArray(qmlSeq);
        if (!Array.isArray(arr) || arr.length !== 2 || arr[0] !== 't1' || arr[1] !== 't2') {{
          throw new Error('toArray failed on array-like sequence: ' + JSON.stringify(arr));
        }}
        if (ctx.toArray('abc').length !== 0 || ctx.toArray(null).length !== 0) {{
          throw new Error('toArray should return [] for strings/null');
        }}
        const lbl = ctx.tagsLabel(
          {{ tagIds: {{ 0: 'g1', length: 1 }}, tagNames: [] }},
          [{{ id: 'g1', name: 'Translation' }}]
        );
        if (lbl !== 'Translation') {{
          throw new Error('tagsLabel fallback failed: ' + lbl);
        }}
        """
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_csv_safe_escapes_formula_prefixes(self):
        self.assertEqual(clockify._csv_safe("=CMD()"), "'=CMD()")
        self.assertEqual(clockify._csv_safe("+1+1"), "'+1+1")
        self.assertEqual(clockify._csv_safe("-2+3"), "'-2+3")
        self.assertEqual(clockify._csv_safe("@SUM"), "'@SUM")
        self.assertEqual(clockify._csv_safe("Normal task"), "Normal task")

    def test_set_config_and_time_step_preferences(self):
        fallback_one = clockify.base_payload()
        clockify._apply_prefs_to_payload(fallback_one, {"timeStepMinutes": 1})
        self.assertEqual(fallback_one["timeStepMinutes"], 1)
        self.assertEqual(fallback_one["quickStepMinutes"], 5)

        fallback_fifteen = clockify.base_payload()
        clockify._apply_prefs_to_payload(fallback_fifteen, {"timeStepMinutes": 15})
        self.assertEqual(fallback_fifteen["timeStepMinutes"], 15)
        self.assertEqual(fallback_fifteen["quickStepMinutes"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                args = clockify.build_parser().parse_args([
                    "set-config",
                    "--panel-width", "680",
                    "--panel-height", "820",
                    "--wrap-text", "false",
                    "--time-step-min", "15",
                    "--quick-step-min", "5",
                    "--duration-format", "decimal",
                    "--group-similar", "false",
                    "--pomodoro-auto-timer", "true",
                    "--daily-target-hours", "6.5",
                    "--weekly-target-hours", "32",
                ])
                res = clockify.cmd_set_config(args)
                self.assertTrue(res["ok"])
                self.assertEqual(res["panelWidth"], 680)
                self.assertEqual(res["panelHeight"], 820)
                self.assertFalse(res["wrapText"])
                self.assertEqual(res["timeStepMinutes"], 15)
                self.assertEqual(res["quickStepMinutes"], 5)
                self.assertEqual(res["durationFormat"], "decimal")
                self.assertFalse(res["groupSimilarEntries"])
                self.assertTrue(res["pomodoroAutoTimer"])
                self.assertEqual(res["dailyTargetHours"], 6.5)
                self.assertEqual(res["weeklyTargetHours"], 32.0)

                saved = json.loads((xdg / "omarchy" / "clockify.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["panelWidth"], 680)
                self.assertEqual(saved["panelHeight"], 820)
                self.assertFalse(saved["wrapText"])
                self.assertEqual(saved["timeStepMinutes"], 15)
                self.assertEqual(saved["quickStepMinutes"], 5)
                self.assertEqual(saved["durationFormat"], "decimal")

    def test_split_running_stops_and_starts_continuation(self):
        ident = clockify.Identity("u1", "w1", "Tester")
        running_entry = {
            "id": "run1",
            "description": "Build timesheet",
            "projectId": "p1",
            "taskId": "t1",
            "tagIds": ["g1"],
            "billable": True,
            "timeInterval": {"start": "2026-11-17T08:00:00Z"},
        }
        api = mock.MagicMock()
        api.call.return_value = {"id": "run2", "timeInterval": {"start": "2026-11-17T09:00:00Z"}}
        stopped = {"id": "run1", "timeInterval": {"start": "2026-11-17T08:00:00Z", "end": "2026-11-17T09:00:00Z"}}
        with mock.patch.object(clockify, "load_config", return_value={}), \
             mock.patch.object(clockify, "open_client", return_value=(api, ident, "api-key")), \
             mock.patch.object(clockify, "time_entries", return_value=[running_entry]), \
             mock.patch.object(clockify, "stop_running", return_value=stopped) as mock_stop, \
             mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}) as mock_fast, \
             mock.patch.object(clockify, "remember_host"):
            args = clockify.build_parser().parse_args(["split-running", "--minutes-ago", "10"])
            res = clockify.cmd_split_running(args)
        self.assertTrue(res["ok"])
        self.assertEqual(res["note"], "Timer split into new entry")
        mock_stop.assert_called_once()
        api.call.assert_called_once()
        mock_fast.assert_called_once()

    def test_cache_save_and_from_cache_contains_no_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "super-secret-key", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                clockify.save_cache({
                    "configured": True,
                    "userId": "u1",
                    "userName": "Tester",
                    "workspaceId": "w1",
                    "workspaceName": "Main",
                    "projects": [{"id": "p1", "name": "Alpha", "tasks": []}],
                    "tags": [],
                    "clients": [],
                    "workspaces": [{"id": "w1", "name": "Main"}],
                    "recentEntries": [],
                    "loadedStartDate": "2026-01-01",
                    "loadedEndDate": "2026-11-17",
                    "fullLoaded": True,
                })
                cfile = xdg / "omarchy" / "clockify-cache.json"
                self.assertTrue(cfile.exists())
                self.assertEqual(cfile.stat().st_mode & 0o777, 0o600)
                raw = cfile.read_text(encoding="utf-8")
                self.assertNotIn("super-secret-key", raw)
                self.assertNotIn("apiKey", raw)

                res = clockify.cmd_status(clockify.build_parser().parse_args(["status", "--from-cache"]))
                self.assertTrue(res["ok"])
                self.assertTrue(res["configured"])
                self.assertEqual(res["projects"][0]["name"], "Alpha")


class AuthIsolationTests(unittest.TestCase):
    @staticmethod
    def _make_jwt(typ, exp_offset=3600):
        import time as _time

        header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
        payload = base64.urlsafe_b64encode(
            json.dumps({
                "type": typ,
                "iat": int(_time.time()),
                "exp": int(_time.time()) + exp_offset,
            }).encode()
        ).rstrip(b"=").decode()
        return f"{header}.{payload}.sig"

    def test_status_does_not_read_desktop_leveldb_without_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            ldb_dir = xdg / "Clockify" / "Local Storage" / "leveldb"
            ldb_dir.mkdir(parents=True)
            access_jwt = self._make_jwt("access")
            (ldb_dir / "000001.log").write_text(f'_file://\x00\x01token"{access_jwt}"', encoding="utf-8")

            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                self.assertEqual(clockify.resolve_auth({}), ("", "", ""))
                res = clockify.cmd_status(clockify.build_parser().parse_args(["status"]))
                self.assertTrue(res["ok"])
                self.assertFalse(res["configured"])
                self.assertEqual(res["authSource"], "")
                # Once explicitly opted in, the active Desktop access token is read in memory.
                cred, hdr, src = clockify.resolve_auth({"useDesktopSession": True})
                self.assertEqual(cred, access_jwt)
                self.assertEqual(hdr, "X-Auth-Token")
                self.assertEqual(src, "desktop-app")

    def test_desktop_session_expired_flag_when_access_jwt_expired(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            ldb_dir = xdg / "Clockify" / "Local Storage" / "leveldb"
            ldb_dir.mkdir(parents=True)
            expired_access = self._make_jwt("access", exp_offset=-60)
            refresh_jwt = self._make_jwt("refresh", exp_offset=86400)
            (ldb_dir / "000001.log").write_text(
                f'token="{expired_access}" refreshToken="{refresh_jwt}"', encoding="utf-8"
            )
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False), \
                 mock.patch.object(clockify, "Api") as mock_api:
                # Not opted in: never flagged as an expired Desktop session.
                cfg_file.write_text(json.dumps({}), encoding="utf-8")
                res = clockify.cmd_status(clockify.build_parser().parse_args(["status"]))
                self.assertFalse(res["configured"])
                self.assertFalse(res["desktopSessionExpired"])

                # Opted in with only an expired access token: flagged, refresh token never used.
                cfg_file.write_text(json.dumps({"useDesktopSession": True}), encoding="utf-8")
                for argv in (["status"], ["status", "--from-cache"]):
                    res = clockify.cmd_status(clockify.build_parser().parse_args(argv))
                    self.assertTrue(res["ok"])
                    self.assertFalse(res["configured"])
                    self.assertTrue(res["desktopSessionExpired"])
                    self.assertEqual(res["authSource"], "")
                mock_api.assert_not_called()
                self.assertEqual(clockify.resolve_auth(clockify.load_config()), ("", "", ""))

                # Disconnect clears the opt-in, so the flag drops again.
                res = clockify.cmd_clear_key(clockify.build_parser().parse_args(["clear-key"]))
                self.assertFalse(res["desktopSessionExpired"])

                # A personal API key always wins over an expired Desktop session.
                cfg_file.write_text(json.dumps({"useDesktopSession": True, "apiKey": "k"}), encoding="utf-8")
                self.assertFalse(clockify._is_desktop_session_expired(clockify.load_config()))

    def test_connect_desktop_opts_in_without_storing_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            ldb_dir = xdg / "Clockify" / "Local Storage" / "leveldb"
            ldb_dir.mkdir(parents=True)
            access_jwt = self._make_jwt("access")
            refresh_jwt = self._make_jwt("refresh", exp_offset=86400)
            (ldb_dir / "000001.log").write_text(
                f'token="{access_jwt}" refreshToken="{refresh_jwt}"',
                encoding="utf-8",
            )
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(
                json.dumps({"desktopAccessToken": "legacy", "desktopRefreshToken": "legacy"}),
                encoding="utf-8",
            )

            ident = clockify.Identity("u1", "w1", "Tester")
            fake_snap = {"ok": True, "configured": True, "authSource": "desktop-app"}
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False), \
                 mock.patch.object(clockify, "Api") as mock_api, \
                 mock.patch.object(clockify, "identity", return_value=ident), \
                 mock.patch.object(clockify, "snapshot", return_value=fake_snap):
                mock_api.return_value.good_host = "1.2.3.4"
                res = clockify.cmd_connect_desktop(clockify.build_parser().parse_args(["connect-desktop"]))

            self.assertTrue(res["configured"])
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertTrue(saved.get("useDesktopSession"))
            self.assertNotIn("desktopAccessToken", saved)
            self.assertNotIn("desktopRefreshToken", saved)
            self.assertNotIn("token", saved)
            self.assertNotIn("apiKey", saved)

    def test_clear_key_disconnects_both_api_key_and_desktop_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(
                json.dumps({
                    "apiKey": "secret",
                    "useDesktopSession": True,
                    "desktopAccessToken": "legacy",
                    "desktopRefreshToken": "legacy",
                    "weekStart": "monday",
                }),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                res = clockify.cmd_clear_key(clockify.build_parser().parse_args(["clear-key"]))

            self.assertTrue(res["ok"])
            self.assertFalse(res["configured"])
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertNotIn("apiKey", saved)
            self.assertNotIn("useDesktopSession", saved)
            self.assertNotIn("desktopAccessToken", saved)
            self.assertNotIn("desktopRefreshToken", saved)
            self.assertEqual(saved.get("weekStart"), "monday")

    def test_in_flight_status_cannot_undo_disconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(
                json.dumps({"apiKey": "key-user-1", "workspaceId": "w1", "authEpoch": "e1"}),
                encoding="utf-8",
            )
            cache_file = xdg / "omarchy" / "clockify-cache.json"
            ident = clockify.Identity("u1", "w1", "Tester", week_start="sunday")
            api = mock.MagicMock()
            api.credential = "key-user-1"
            api.auth_source = "api-key"
            api.good_host = "1.2.3.4"

            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                stale_cfg = clockify.load_config()

                def disconnect_mid_flight(*_args, **_kwargs):
                    clockify.cmd_clear_key(clockify.build_parser().parse_args(["clear-key"]))
                    return []

                with mock.patch.object(clockify, "time_entries", side_effect=disconnect_mid_flight):
                    clockify.snapshot(stale_cfg, api, ident, full=False, auth_source="api-key")
                clockify.remember_host(stale_cfg, api)

            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertNotIn("apiKey", saved)
            self.assertNotIn("useDesktopSession", saved)
            self.assertNotIn("apiHost", saved)
            self.assertFalse(cache_file.exists())

            # Also verify weekStart / config update is rejected if disconnect happened before snapshot().
            self.assertFalse(
                clockify.update_config_guarded(clockify._auth_signature(stale_cfg), {"weekStart": "monday"})
            )
            saved_after = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_after.get("weekStart"), "sunday")

    def test_cached_history_is_isolated_across_external_credential_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "key-user-a", "workspaceId": "w1"}), encoding="utf-8")

            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                clockify.save_cache({
                    "configured": True,
                    "userId": "user-a",
                    "userName": "User A",
                    "workspaceId": "w1",
                    "workspaceName": "Shared WS",
                    "recentEntries": [{
                        "id": "e-a1",
                        "description": "User A secret work",
                        "start": "2026-11-17T08:00:00Z",
                        "end": "2026-11-17T09:00:00Z",
                        "seconds": 3600,
                        "dateIso": "2026-11-17",
                    }],
                    "loadedStartDate": "2026-11-01",
                    "loadedEndDate": "2026-11-17",
                    "fullLoaded": True,
                })

                # Externally switch credential to User B in the same workspace w1.
                cfg_file.write_text(json.dumps({"apiKey": "key-user-b", "workspaceId": "w1"}), encoding="utf-8")

                # 1. Startup cache path must not serve User A's cache.
                self.assertIsNone(clockify._payload_from_cache(clockify.load_config(), "api-key"))

                # 2. fast_identity must not reuse User A's userId.
                api_b = mock.MagicMock()
                api_b.credential = "key-user-b"
                api_b.auth_source = "api-key"
                ident_b = clockify.Identity("user-b", "w1", "User B")
                with mock.patch.object(clockify, "identity", return_value=ident_b) as mock_id:
                    resolved = clockify.fast_identity(clockify.load_config(), api_b, force_network=False)
                mock_id.assert_called_once()
                self.assertEqual(resolved.user_id, "user-b")

                # 3. snapshot (and export-csv) must not merge User A's cached entries.
                with mock.patch.object(clockify, "time_entries", return_value=[]):
                    snap_b = clockify.snapshot(clockify.load_config(), api_b, ident_b, full=False, auth_source="api-key")
                self.assertEqual(snap_b["recentEntries"], [])

    def test_desktop_session_enforces_read_only_at_api_boundary(self):
        api_ro = clockify.Api("jwt-tok", "X-Auth-Token", auth_source="desktop-app", addresses=[])
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.assertRaises(clockify.ApiError) as ctx:
                api_ro.call(method, "/workspaces/w1/time-entries", body={"start": "2026-11-17T08:00:00Z"})
            self.assertIn("read-only", str(ctx.exception).lower())

    def test_service_qml_clears_prior_account_on_external_account_change(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        service_path = PLUGIN_DIR / "Service.qml"
        model_path = PLUGIN_DIR / "Model.js"
        script = f"""
        const fs = require('fs');
        const vm = require('vm');
        const qml = fs.readFileSync({json.dumps(str(service_path))}, 'utf8');

        function extractFn(name) {{
          const start = qml.indexOf('function ' + name + '(');
          if (start === -1) throw new Error('Missing function ' + name);
          let depth = 0;
          let inBody = false;
          for (let i = start; i < qml.length; i++) {{
            const ch = qml[i];
            if (ch === '{{') {{ depth++; inBody = true; }}
            else if (ch === '}}') {{
              depth--;
              if (inBody && depth === 0) return qml.slice(start, i + 1);
            }}
          }}
          throw new Error('Unclosed function ' + name);
        }}

        const Model = {{}};
        vm.createContext(Model);
        vm.runInContext(fs.readFileSync({json.dumps(str(model_path))}, 'utf8'), Model);

        const refreshCalls = [];
        const actionCalls = [];
        const ctx = {{
          Model,
          noteTimer: {{ restart() {{}} }},
          Qt: {{ callLater(fn) {{ fn(); }} }},
          helperPath: '/tmp/clockify.py',
          ready: true,
          configured: false, desktopSessionExpired: false, authSource: '', userId: '', userName: '', userEmail: '',
          workspaceId: '', workspaceName: '', workspaces: [], projects: [], tags: [], clients: [],
          running: null, recentEntries: [], todaySeconds: 0, weekSeconds: 0, monthSeconds: 0,
          todayBillableSeconds: 0, weekBillableSeconds: 0, monthBillableSeconds: 0,
          loadedStartDate: '', loadedEndDate: '', fetchedAt: '',
          fullLoaded: false, lastFullRefreshMs: 0, lastRefreshMs: 0,
          rateLimitedUntilMs: 0, _rateLimitStrikes: 0, _nextIsCacheOnly: false,
          refreshRequestsPerHour: 10, refreshRequestsPerHourConfigured: false, hourlyRequestLimit: 30, showQuotaInFooter: true,
          quotaLimit: 30, quotaUsed: 0, quotaRemaining: 30, quotaResetSec: 0, quotaExhausted: false,
          pendingCount: 0,
          lastError: '', note: '', lastAutoStoppedId: '', pendingExportOverwritePath: '',
          pendingExportRequest: null,
          defaultProjectId: '', defaultTaskId: '', defaultTagIds: [], defaultBillable: false,
          weekStart: 'monday', panelWidth: 560, panelHeight: 740, wrapText: true,
          timeStepMinutes: 5, quickStepMinutes: 1, durationFormat: 'compact',
          groupSimilarEntries: true, pomodoroEnabled: false, pomodoroAutoTimer: true,
          pomodoroWorkMin: 25, pomodoroBreakMin: 5, dailyTargetHours: 8, weeklyTargetHours: 40,
          stopOnIdle: false, idleStopMin: 240, remindWhenIdle: false, idleRemindMin: 30,
          refresh(full) {{ refreshCalls.push(Boolean(full)); }},
          runAction(cmd) {{ actionCalls.push(cmd); }},
          actionProcess: {{ running: false }}, _actionQueue: [],
        }};
        ctx.root = ctx;
        vm.createContext(ctx);
        vm.runInContext(
          [
            extractFn('applyConfigPayload'),
            extractFn('_showSavedPrefs'),
            extractFn('_configSavePending'),
            extractFn('_applyQuotaAndPending'),
            extractFn('_engageRateLimitBackoff'),
            extractFn('clearAccountData'),
            extractFn('_identityChanged'),
            extractFn('applyPayload'),
            extractFn('clearPendingExportOverwrite'),
            extractFn('exportCsv'),
            extractFn('confirmPendingExportOverwrite'),
          ].join('\\n'),
          ctx
        );

        const accountA = {{
          ok: true, configured: true, authSource: 'desktop-app',
          userId: 'user-a', userName: 'Alice', userEmail: 'a@example.com',
          workspaceId: 'ws-a', workspaceName: 'Alice WS',
          workspaces: [{{ id: 'ws-a', name: 'Alice WS' }}],
          projects: [{{ id: 'p-a', name: 'Secret A' }}],
          tags: [{{ id: 't-a', name: 'Tag A' }}],
          clients: [{{ id: 'c-a', name: 'Client A' }}],
          recentEntries: [{{ id: 'e-a1', description: 'Alice work', start: '2026-11-18T09:00:00Z' }}],
          fullLoaded: true,
        }};

        // 1. Account A -> external switch to Account B via rangeOnly payload
        ctx.applyPayload(JSON.stringify(accountA));
        ctx.applyPayload(JSON.stringify({{
          ok: true, configured: true, authSource: 'desktop-app',
          userId: 'user-b', userName: 'Bob', userEmail: 'b@example.com',
          workspaceId: 'ws-b', rangeOnly: true, fullLoaded: false,
          recentEntries: [{{ id: 'e-b1', description: 'Bob work', start: '2026-11-18T10:00:00Z' }}],
          loadedStartDate: '2026-11-01', loadedEndDate: '2026-11-18',
        }}));
        if (ctx.recentEntries.length !== 1 || ctx.recentEntries[0].id !== 'e-b1') {{
          throw new Error('rangeOnly leaked prior entries: ' + JSON.stringify(ctx.recentEntries));
        }}
        if (ctx.projects.length || ctx.tags.length || ctx.clients.length || ctx.workspaces.length) {{
          throw new Error('rangeOnly leaked prior metadata');
        }}
        if (ctx.fullLoaded !== false || refreshCalls.pop() !== true) {{
          throw new Error('rangeOnly did not trigger full refresh after account change');
        }}

        // 2. Account A -> external switch to Account B via non-full status refresh
        ctx.applyPayload(JSON.stringify(accountA));
        ctx.applyPayload(JSON.stringify({{
          ok: true, configured: true, authSource: 'desktop-app',
          userId: 'user-b', userName: 'Bob', userEmail: 'b@example.com',
          workspaceId: 'ws-b', rangeOnly: false, fullLoaded: false,
          recentEntries: [{{ id: 'e-b2', description: 'Bob status', start: '2026-11-18T11:00:00Z' }}],
        }}));
        if (ctx.projects.length || ctx.tags.length || ctx.clients.length || ctx.workspaces.length || ctx.workspaceName !== '') {{
          throw new Error('non-full status kept prior metadata');
        }}
        if (ctx.fullLoaded !== false || refreshCalls.pop() !== true) {{
          throw new Error('non-full status did not trigger full refresh after account change');
        }}

        // 3. Account A -> failed refresh when authSource changes clears prior account data
        ctx.applyPayload(JSON.stringify(accountA));
        ctx.applyPayload(JSON.stringify({{
          ok: false, configured: true, authSource: 'api-key',
          error: 'Unauthorized',
        }}));
        if (ctx.recentEntries.length || ctx.projects.length || ctx.tags.length || ctx.clients.length || ctx.workspaces.length || ctx.userId !== '' || ctx.workspaceName !== '') {{
          throw new Error('failed refresh after authSource change kept prior account data');
        }}
        if (ctx.authSource !== 'api-key') {{
          throw new Error('failed refresh did not update authSource');
        }}

        // 3b. Desktop session expiry clears prior account data and raises the expired flag until a live snapshot arrives
        ctx.applyPayload(JSON.stringify(accountA));
        ctx.applyPayload(JSON.stringify({{ ok: true, configured: false, desktopSessionExpired: true, authSource: '' }}));
        if (ctx.configured !== false || ctx.desktopSessionExpired !== true) {{
          throw new Error('expired payload did not raise desktopSessionExpired');
        }}
        if (ctx.recentEntries.length || ctx.projects.length || ctx.userId !== '' || ctx.workspaceName !== '') {{
          throw new Error('expired payload kept prior account data');
        }}
        ctx.applyPayload(JSON.stringify(accountA));
        if (ctx.configured !== true || ctx.desktopSessionExpired !== false) {{
          throw new Error('active snapshot did not clear desktopSessionExpired');
        }}
        // restore the api-key failure state the export checks below build on
        ctx.applyPayload(JSON.stringify({{ ok: false, configured: true, authSource: 'api-key', error: 'Unauthorized' }}));

        // 4. exportExists sets pendingExportOverwritePath and confirmPendingExportOverwrite replays original params
        ctx.exportCsv('2026-11-01', '2026-11-07', 'p-1', 't-1', 'tag-1', 'billable', 'design', false);
        if (actionCalls.length !== 1) {{
          throw new Error('exportCsv did not invoke runAction');
        }}
        ctx.applyPayload(JSON.stringify({{
          ok: false, configured: true, authSource: 'api-key',
          exportExists: true, exportPath: '/tmp/clockify-report-2026-11-01_to_2026-11-07.csv',
          error: 'Report already exists',
        }}));
        if (ctx.pendingExportOverwritePath !== '/tmp/clockify-report-2026-11-01_to_2026-11-07.csv') {{
          throw new Error('exportExists did not set pendingExportOverwritePath');
        }}
        ctx.confirmPendingExportOverwrite();
        if (actionCalls.length !== 2) {{
          throw new Error('confirmPendingExportOverwrite did not invoke runAction');
        }}
        const confirmedCmd = actionCalls[1];
        if (!confirmedCmd.includes('--overwrite') || !confirmedCmd.includes('2026-11-01') || !confirmedCmd.includes('2026-11-07') || !confirmedCmd.includes('p-1') || !confirmedCmd.includes('design')) {{
          throw new Error('confirmPendingExportOverwrite did not replay original export params: ' + JSON.stringify(confirmedCmd));
        }}

        // 5. All Loaded History (empty dates) binds Replace to the exact exportPath and effective range
        ctx.exportCsv('', '', 'p-2', '', '', 'all', '', false);
        ctx.applyPayload(JSON.stringify({{
          ok: false, configured: true, authSource: 'api-key',
          exportExists: true,
          exportPath: '/tmp/clockify-report-2025-11-21_to_2026-11-21.csv',
          exportStartDate: '2025-11-21',
          exportEndDate: '2026-11-21',
          error: 'Report already exists',
        }}));
        // Simulate a rolling history refresh changing loadedStartDate/loadedEndDate while prompt is open
        ctx.applyPayload(JSON.stringify({{
          ok: true, configured: true, authSource: 'api-key',
          userId: 'user-a', userName: 'Alice', userEmail: 'a@example.com',
          workspaceId: 'ws-a', fullLoaded: true,
          loadedStartDate: '2025-11-22', loadedEndDate: '2026-11-22',
          recentEntries: [], workspaces: [], projects: [], tags: [], clients: [],
        }}));
        ctx.confirmPendingExportOverwrite();
        if (actionCalls.length !== 4) {{
          throw new Error('confirmPendingExportOverwrite did not run for All Loaded History');
        }}
        const allHistCmd = actionCalls[3];
        if (
          !allHistCmd.includes('--overwrite') ||
          !allHistCmd.includes('2025-11-21') ||
          !allHistCmd.includes('2026-11-21') ||
          !allHistCmd.includes('--output') ||
          !allHistCmd.includes('/tmp/clockify-report-2025-11-21_to_2026-11-21.csv')
        ) {{
          throw new Error('confirmPendingExportOverwrite did not bind to exact path and effective range: ' + JSON.stringify(allHistCmd));
        }}

        // 6. clearPendingExportOverwrite clears snapshot so confirmPendingExportOverwrite is a no-op
        ctx.exportCsv('2026-11-08', '2026-11-14', '', '', '', 'all', '', false);
        ctx.applyPayload(JSON.stringify({{
          ok: false, configured: true, authSource: 'api-key',
          exportExists: true, exportPath: '/tmp/clockify-report-2026-11-08_to_2026-11-14.csv',
          error: 'Report already exists',
        }}));
        ctx.clearPendingExportOverwrite();
        ctx.confirmPendingExportOverwrite();
        if (actionCalls.length !== 5) {{
          throw new Error('confirmPendingExportOverwrite ran after clearPendingExportOverwrite');
        }}
        """
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

        panel_src = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn("onClicked: clockify.confirmPendingExportOverwrite()", panel_src)
        for handler in (
            "onPeriodModeChanged: invalidatePendingExportOverwrite()",
            "onPeriodOffsetChanged: invalidatePendingExportOverwrite()",
            "onCustomFromChanged: invalidatePendingExportOverwrite()",
            "onCustomToChanged: invalidatePendingExportOverwrite()",
            "onFilterProjectIdChanged: invalidatePendingExportOverwrite()",
            "onFilterTaskIdChanged: invalidatePendingExportOverwrite()",
            "onFilterTagIdChanged: invalidatePendingExportOverwrite()",
            "onFilterBillableChanged: invalidatePendingExportOverwrite()",
            "onHistoryQueryChanged: invalidatePendingExportOverwrite()",
        ):
            self.assertIn(handler, panel_src)

    def test_rate_limit_message_payload_and_single_request_snapshot(self):
        custom_body = json.dumps({
            "message": "Too many requests!",
            "code": 429,
            "customMessage": "You have reached the limit of 30 requests per hour allowed on a Free plan.",
        })
        self.assertEqual(
            clockify.status_message(429, custom_body),
            "You have reached the limit of 30 requests per hour allowed on a Free plan.",
        )
        self.assertEqual(
            clockify.status_message(429, json.dumps({"message": "Too many requests!", "code": 429})),
            "Clockify rate limit reached, try again later",
        )
        self.assertEqual(clockify._parse_retry_after("120"), 120)
        self.assertEqual(clockify._parse_retry_after("99999"), 3600)
        self.assertEqual(clockify._parse_retry_after("invalid"), 0)

        # main() exposes httpStatus, rateLimited, and retryAfterSec on 429 ApiError
        buf = __import__("io").StringIO()
        with mock.patch.object(clockify, "load_config", return_value={}), \
             mock.patch.object(clockify, "resolve_auth", return_value=("k", "X-Api-Key", "api-key")), \
             mock.patch.object(clockify, "cmd_status", side_effect=clockify.ApiError("Free plan limit", 429, retry_after=300)), \
             mock.patch.object(sys, "stdout", buf):
            rc = clockify.main(["status"])
        self.assertEqual(rc, 0)
        err_payload = json.loads(buf.getvalue())
        self.assertFalse(err_payload["ok"])
        self.assertEqual(err_payload["httpStatus"], 429)
        self.assertTrue(err_payload["rateLimited"])
        self.assertEqual(err_payload["retryAfterSec"], 300)

        # snapshot(full=False) performs exactly one time_entries call and extracts running + finished entries
        ident = clockify.Identity("u1", "w1", "Tester")
        raw_entries = [
            {
                "id": "run-1",
                "description": "Active task",
                "projectId": "",
                "taskId": "",
                "tagIds": [],
                "billable": True,
                "timeInterval": {"start": "2026-11-22T12:00:00Z", "end": None},
            },
            {
                "id": "done-1",
                "description": "Finished task",
                "projectId": "",
                "taskId": "",
                "tagIds": [],
                "billable": False,
                "timeInterval": {"start": "2026-11-22T10:00:00Z", "end": "2026-11-22T11:00:00Z"},
            },
        ]
        api = mock.MagicMock()
        api.credential = "k"
        api.auth_source = "api-key"
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False), \
                 mock.patch.object(clockify, "time_entries", return_value=raw_entries) as mock_te:
                snap = clockify.snapshot({"workspaceId": "w1"}, api, ident, full=False, auth_source="api-key", use_cache=False)
        mock_te.assert_called_once()
        self.assertIsNotNone(snap["running"])
        self.assertEqual(snap["running"]["id"], "run-1")
        self.assertEqual([e["id"] for e in snap["recentEntries"]], ["done-1"])

        # Metadata fetchers re-raise 429 instead of returning empty lists
        api_429 = mock.MagicMock()
        api_429.call.side_effect = clockify.ApiError("Rate limited", 429)
        with self.assertRaises(clockify.ApiError) as ctx_tags:
            clockify.fetch_tags("w1", api_429)
        self.assertEqual(ctx_tags.exception.code, 429)
        with self.assertRaises(clockify.ApiError) as ctx_clients:
            clockify.fetch_clients("w1", api_429)
        self.assertEqual(ctx_clients.exception.code, 429)

        proj_api = mock.MagicMock()
        proj_api.call.side_effect = [
            [{"id": "p1", "name": "Alpha", "color": "#000", "clientId": "", "clientName": "", "billable": False, "public": True}],
            clockify.ApiError("Rate limited", 429),
        ]
        with self.assertRaises(clockify.ApiError) as ctx_proj:
            clockify.fetch_projects_with_tasks("w1", proj_api)
        self.assertEqual(ctx_proj.exception.code, 429)

    def test_service_qml_rate_limit_backoff_and_cache_timestamps(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        service_path = PLUGIN_DIR / "Service.qml"
        model_path = PLUGIN_DIR / "Model.js"
        script = f"""
        const fs = require('fs');
        const vm = require('vm');
        const qml = fs.readFileSync({json.dumps(str(service_path))}, 'utf8');

        function extractFn(name) {{
          const start = qml.indexOf('function ' + name + '(');
          if (start === -1) throw new Error('Missing function ' + name);
          let depth = 0;
          let inBody = false;
          for (let i = start; i < qml.length; i++) {{
            const ch = qml[i];
            if (ch === '{{') {{ depth++; inBody = true; }}
            else if (ch === '}}') {{
              depth--;
              if (inBody && depth === 0) return qml.slice(start, i + 1);
            }}
          }}
          throw new Error('Unclosed function ' + name);
        }}

        const Model = {{}};
        vm.createContext(Model);
        vm.runInContext(fs.readFileSync({json.dumps(str(model_path))}, 'utf8'), Model);

        const ctx = {{
          Model,
          noteTimer: {{ restart() {{}} }},
          Qt: {{ callLater(fn) {{ fn(); }} }},
          helperPath: '/tmp/clockify.py',
          ready: true,
          configured: true, desktopSessionExpired: false, authSource: 'api-key',
          userId: 'u1', userName: 'Tester', userEmail: 't@example.com',
          workspaceId: 'w1', workspaceName: 'Main', workspaces: [], projects: [], tags: [], clients: [],
          running: null, recentEntries: [], todaySeconds: 0, weekSeconds: 0, monthSeconds: 0,
          todayBillableSeconds: 0, weekBillableSeconds: 0, monthBillableSeconds: 0,
          loadedStartDate: '', loadedEndDate: '', fetchedAt: '',
          fullLoaded: false, lastFullRefreshMs: 0, lastRefreshMs: 0,
          rateLimitedUntilMs: 0, _rateLimitStrikes: 0, _nextIsCacheOnly: false,
          refreshRequestsPerHour: 10, refreshRequestsPerHourConfigured: false, hourlyRequestLimit: 30, showQuotaInFooter: true,
          quotaLimit: 30, quotaUsed: 0, quotaRemaining: 30, quotaResetSec: 0, quotaExhausted: false,
          pendingCount: 0,
          _mutationSeq: 0, _accountSeq: 0, refreshIntervalSec: 360,
          lastError: '', note: '', lastAutoStoppedId: '', pendingExportOverwritePath: '',
          pendingExportRequest: null,
          defaultProjectId: '', defaultTaskId: '', defaultTagIds: [], defaultBillable: false,
          weekStart: 'monday', panelWidth: 560, panelHeight: 740, wrapText: true,
          timeStepMinutes: 5, quickStepMinutes: 1, durationFormat: 'compact',
          groupSimilarEntries: true, pomodoroEnabled: false, pomodoroAutoTimer: true,
          pomodoroWorkMin: 25, pomodoroBreakMin: 5, dailyTargetHours: 8, weeklyTargetHours: 40,
          stopOnIdle: false, idleStopMin: 240, remindWhenIdle: false, idleRemindMin: 30,
          statusProcess: {{ running: false, seqAtStart: 0, accountSeqAtStart: 0, command: [] }},
          actionProcess: {{ running: false }}, keyProcess: {{ running: false }}, _actionQueue: [],
          pythonCommand(parts) {{ return ['python3'].concat(parts); }},
        }};
        ctx.root = ctx;
        vm.createContext(ctx);
        vm.runInContext(
          [
            extractFn('applyConfigPayload'),
            extractFn('_showSavedPrefs'),
            extractFn('_configSavePending'),
            extractFn('_applyQuotaAndPending'),
            extractFn('_engageRateLimitBackoff'),
            extractFn('clearAccountData'),
            extractFn('_identityChanged'),
            extractFn('applyPayload'),
            extractFn('isRateLimited'),
            extractFn('_helperBusy'),
            extractFn('refresh'),
            extractFn('refreshIfStale'),
          ].join('\\n'),
          ctx
        );

        // Cache-only boot payload populates lastRefreshMs and lastFullRefreshMs
        ctx._nextIsCacheOnly = true;
        ctx.applyPayload(JSON.stringify({{
          ok: true, configured: true, authSource: 'api-key',
          userId: 'u1', userName: 'Tester', workspaceId: 'w1',
          fullLoaded: true,
          fetchedAt: '2026-11-22T14:00:00Z',
          fullLoadedAt: '2026-11-22T13:30:00Z',
          workspaces: [{{ id: 'w1', name: 'Main' }}],
          projects: [{{ id: 'p1', name: 'Alpha' }}],
          tags: [], clients: [], recentEntries: [],
        }}));
        ctx._nextIsCacheOnly = false;
        if (ctx.lastRefreshMs !== Date.parse('2026-11-22T14:00:00Z')) {{
          throw new Error('Cache fetchedAt did not populate lastRefreshMs');
        }}
        if (ctx.lastFullRefreshMs !== Date.parse('2026-11-22T13:30:00Z')) {{
          throw new Error('Cache fullLoadedAt did not populate lastFullRefreshMs');
        }}

        // 429 payload engages cooldown, suppresses auto refresh, but allows manual refresh
        ctx.applyPayload(JSON.stringify({{
          ok: false, configured: true, authSource: 'api-key',
          httpStatus: 429, rateLimited: true,
          error: 'You have reached the limit of 30 requests per hour allowed on a Free plan.',
        }}));
        if (!ctx.isRateLimited() || ctx._rateLimitStrikes !== 1) {{
          throw new Error('429 did not activate rate limit backoff');
        }}
        if (!ctx.lastError.includes('background sync paused for 5m')) {{
          throw new Error('429 did not append pause duration to lastError: ' + ctx.lastError);
        }}

        ctx.statusProcess.running = false;
        ctx.refresh(false, true);
        if (ctx.statusProcess.running) {{
          throw new Error('Automatic refresh should be suppressed during rate-limit cooldown');
        }}
        ctx.lastRefreshMs = 0;
        ctx.refreshIfStale(true, 1000);
        if (ctx.statusProcess.running) {{
          throw new Error('refreshIfStale should be suppressed during rate-limit cooldown');
        }}
        ctx.refresh(true);
        if (!ctx.statusProcess.running) {{
          throw new Error('Manual refresh should still be allowed during rate-limit cooldown');
        }}
        ctx.statusProcess.running = false;

        // Live ok:true clears rate limit state
        ctx.applyPayload(JSON.stringify({{
          ok: true, configured: true, authSource: 'api-key',
          userId: 'u1', userName: 'Tester', workspaceId: 'w1',
          fullLoaded: false, recentEntries: [],
          quotaLimit: 30, quotaUsed: 5, quotaRemaining: 25, quotaResetSec: 1200, quotaExhausted: false,
          pendingCount: 0,
        }}));
        if (ctx.isRateLimited() || ctx._rateLimitStrikes !== 0 || ctx.lastError !== '') {{
          throw new Error('Live success did not clear rate limit state');
        }}
        if (ctx.quotaRemaining !== 25 || ctx.quotaLimit !== 30 || ctx.pendingCount !== 0) {{
          throw new Error('Live success did not apply quota/pending fields');
        }}

        // Queued mutation under 429 engages backoff WITHOUT setting lastError
        ctx.applyPayload(JSON.stringify({{
          ok: true, queued: true, rateLimited: true,
          configured: true, authSource: 'api-key',
          userId: 'u1', userName: 'Tester', workspaceId: 'w1',
          note: 'Timer started locally (Clockify quota reached) — will sync automatically',
          quotaLimit: 30, quotaUsed: 30, quotaRemaining: 0, quotaResetSec: 1800, quotaExhausted: true,
          pendingCount: 1,
          fullLoaded: false, recentEntries: [],
        }}));
        if (!ctx.isRateLimited() || ctx.lastError !== '' || ctx.pendingCount !== 1 || ctx.quotaRemaining !== 0) {{
          throw new Error('Queued 429 response did not update backoff/pending without error');
        }}

        // Local-only queued mutation (rateLimited: false) does NOT escalate backoff strikes or set rateLimitedUntilMs
        ctx.rateLimitedUntilMs = 0;
        ctx._rateLimitStrikes = 0;
        ctx.applyPayload(JSON.stringify({{
          ok: true, queued: true, rateLimited: false,
          configured: true, authSource: 'api-key',
          userId: 'u1', userName: 'Tester', workspaceId: 'w1',
          note: 'Entry updated locally — will sync when quota resets',
          pendingCount: 1, fullLoaded: false, recentEntries: [],
        }}));
        if (ctx.isRateLimited() || ctx._rateLimitStrikes !== 0) {{
          throw new Error('Local-only mutation escalated rate-limit backoff');
        }}

        // Partial-flush ok:true + rateLimited:true keeps backoff engaged
        ctx.applyPayload(JSON.stringify({{
          ok: true, rateLimited: true, retryAfterSec: 180,
          configured: true, authSource: 'api-key',
          userId: 'u1', userName: 'Tester', workspaceId: 'w1',
          note: 'Synced 1 queued change; 1 waiting for quota',
          pendingCount: 1, fullLoaded: false, recentEntries: [],
        }}));
        if (!ctx.isRateLimited() || ctx._rateLimitStrikes !== 1) {{
          throw new Error('Partial flush with rateLimited:true did not engage backoff');
        }}

        // Cache-only boot with quotaExhausted seeds rateLimitedUntilMs
        ctx.rateLimitedUntilMs = 0;
        ctx._rateLimitStrikes = 0;
        ctx._nextIsCacheOnly = true;
        ctx.applyPayload(JSON.stringify({{
          ok: true, configured: true, authSource: 'api-key',
          userId: 'u1', userName: 'Tester', workspaceId: 'w1',
          quotaLimit: 30, quotaUsed: 30, quotaRemaining: 0, quotaResetSec: 600, quotaExhausted: true,
          fullLoaded: false, recentEntries: [],
        }}));
        ctx._nextIsCacheOnly = false;
        if (!ctx.isRateLimited()) {{
          throw new Error('Cache boot with quotaExhausted did not seed rateLimitedUntilMs');
        }}
        """
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

        service_src = service_path.read_text(encoding="utf-8")
        self.assertIn("refreshRequestsPerHour > 0 ? Math.max(15, Math.min(3600, Math.round(3600 / refreshRequestsPerHour))) : 0", service_src)
        self.assertIn("if (rollback !== null && root.configured) root.running = rollback", service_src)
        self.assertIn("if (parsed && parsed.ok === false && rollback !== null && root.configured)", service_src)
        self.assertIn("if (root.isPrimaryMonitor) root.refresh(false, true)", service_src)

    def test_quota_ledger_rolling_window_and_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                now = 1000000
                clockify.record_workspace_request("w1", 200, now_ts=now - 3700)
                clockify.record_workspace_request("w1", 200, now_ts=now - 100)
                clockify.record_workspace_request("w1", 200, now_ts=now - 50)
                st = clockify.quota_status("w1", {"hourlyRequestLimit": 30}, now_ts=now)
                self.assertEqual(st["quotaUsed"], 2)
                self.assertEqual(st["quotaRemaining"], 28)
                self.assertFalse(st["quotaExhausted"])
                self.assertEqual(st["quotaResetSec"], 3500)

                clockify.record_workspace_request("w1", 429, retry_after=180, now_ts=now)
                st_ex = clockify.quota_status("w1", {"hourlyRequestLimit": 30}, now_ts=now + 10)
                self.assertEqual(st_ex["quotaRemaining"], 0)
                self.assertTrue(st_ex["quotaExhausted"])
                self.assertGreater(st_ex["quotaResetSec"], 0)

                clockify.record_workspace_request("w1", 200, now_ts=now + 20)
                st_ok = clockify.quota_status("w1", {"hourlyRequestLimit": 30}, now_ts=now + 21)
                self.assertFalse(st_ok["quotaExhausted"])
                self.assertEqual(st_ok["quotaRemaining"], 27)

                st_unlim = clockify.quota_status("w1", {"hourlyRequestLimit": 0}, now_ts=now + 21)
                self.assertEqual(st_unlim["quotaRemaining"], -1)
                self.assertFalse(st_unlim["quotaExhausted"])

    def test_set_config_refresh_per_hour_and_hourly_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                args = clockify.build_parser().parse_args([
                    "set-config", "--refresh-per-hour", "99", "--hourly-limit", "50", "--show-quota-footer", "false",
                ])
                res = clockify.cmd_set_config(args)
                self.assertTrue(res["ok"])
                self.assertEqual(res["refreshRequestsPerHour"], 60)
                self.assertEqual(res["hourlyRequestLimit"], 50)
                self.assertEqual(res["quotaLimit"], 50)
                self.assertFalse(res["showQuotaInFooter"])

                args_zero = clockify.build_parser().parse_args([
                    "set-config", "--refresh-per-hour", "0", "--hourly-limit", "0", "--show-quota-footer", "true",
                ])
                res_zero = clockify.cmd_set_config(args_zero)
                self.assertEqual(res_zero["refreshRequestsPerHour"], 0)
                self.assertEqual(res_zero["quotaRemaining"], -1)
                self.assertTrue(res_zero["showQuotaInFooter"])

    def test_pending_queue_compaction_overlay_and_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                api = mock.MagicMock()
                api.credential = "k1"
                api.auth_source = "api-key"
                api.good_host = "1.2.3.4"
                api.call.side_effect = clockify.ApiError("Free plan limit", 429, retry_after=300)

                clockify.save_cache({
                    "configured": True,
                    "userId": "u1",
                    "userName": "Tester",
                    "workspaceId": "w1",
                    "workspaceName": "Main",
                    "projects": [{"id": "p1", "name": "Alpha", "color": "#039BE5", "tasks": []}],
                    "tags": [],
                    "clients": [],
                    "workspaces": [{"id": "w1", "name": "Main"}],
                    "recentEntries": [],
                    "loadedStartDate": "2026-11-01",
                    "loadedEndDate": "2026-11-22",
                    "fullLoaded": True,
                })

                fixed_now = datetime.now().astimezone().replace(hour=14, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
                with mock.patch.object(clockify, "open_client", return_value=(api, ident, "api-key")), \
                     mock.patch.object(clockify, "now_utc", return_value=fixed_now), \
                     mock.patch.object(clockify, "stop_running", side_effect=clockify.ApiError("Free plan limit", 429, retry_after=300)):
                    # 1. Start while 429 -> queued local running timer
                    r1 = clockify.cmd_start(clockify.build_parser().parse_args([
                        "start", "--description", "Initial", "--project", "p1", "--start", "09:00",
                    ]))
                    self.assertTrue(r1["ok"])
                    self.assertTrue(r1["queued"])
                    self.assertEqual(r1["pendingCount"], 1)
                    self.assertIsNotNone(r1["running"])
                    self.assertTrue(r1["running"]["id"].startswith("local:"))
                    self.assertTrue(r1["running"]["pendingSync"])

                    # 2. Update local running timer -> merges into start op (still 1 op, 0 extra calls)
                    api.call.reset_mock()
                    r2 = clockify.cmd_update_running(clockify.build_parser().parse_args([
                        "update-running", "--description", "Updated work",
                    ]))
                    self.assertEqual(r2["pendingCount"], 1)
                    self.assertEqual(r2["running"]["description"], "Updated work")
                    api.call.assert_not_called()

                    # 3. Stop local running timer -> collapses start+stop into 1 add-manual op
                    r3 = clockify.cmd_stop(clockify.build_parser().parse_args(["stop", "--at", "10:30"]))
                    self.assertEqual(r3["pendingCount"], 1)
                    self.assertIsNone(r3["running"])
                    self.assertEqual(len(r3["recentEntries"]), 1)
                    self.assertEqual(r3["recentEntries"][0]["description"], "Updated work")
                    self.assertEqual(r3["recentEntries"][0]["seconds"], 5400)
                    self.assertGreaterEqual(r3["todaySeconds"], 5400)
                    api.call.assert_not_called()

                    # Verify server cache stays clean (no synthetic local: entries leaked into clockify-cache.json)
                    clean_cache = clockify.load_cache("w1", user_id="u1")
                    self.assertEqual(clean_cache["recentEntries"], [])

                    # 4. Start + Discard cancels out completely (0 ops)
                    r4 = clockify.cmd_start(clockify.build_parser().parse_args(["start", "--description", "Temp"]))
                    self.assertEqual(r4["pendingCount"], 2)
                    r5 = clockify.cmd_discard(clockify.build_parser().parse_args(["discard"]))
                    self.assertEqual(r5["pendingCount"], 1)
                    self.assertIsNone(r5["running"])

                    # 5. Add manual while 429, update in place, then delete local entry
                    r6 = clockify.cmd_add_manual(clockify.build_parser().parse_args([
                        "add-manual", "--start", "11:00", "--end", "12:00", "--description", "Manual",
                    ]))
                    self.assertEqual(r6["pendingCount"], 2)
                    manual_id = next(e["id"] for e in r6["recentEntries"] if e["description"] == "Manual")
                    r7 = clockify.cmd_update_entry(clockify.build_parser().parse_args([
                        "update-entry", "--id", manual_id, "--description", "Manual v2",
                    ]))
                    self.assertEqual(r7["pendingCount"], 2)
                    self.assertTrue(any(e["description"] == "Manual v2" for e in r7["recentEntries"]))
                    r8 = clockify.cmd_delete_entry(clockify.build_parser().parse_args([
                        "delete-entry", "--id", manual_id,
                    ]))
                    self.assertEqual(r8["pendingCount"], 1)

                # 6. Flush remaining 1 op: first simulate 429 still active, then success
                api_flush = mock.MagicMock()
                api_flush.credential = "k1"
                api_flush.auth_source = "api-key"
                api_flush.call.side_effect = clockify.ApiError("Still limited", 429)
                res_fail = clockify.flush_pending(clockify.load_config(), api_flush, ident, "api-key")
                self.assertEqual(res_fail["synced"], 0)
                self.assertEqual(res_fail["remaining"], 1)
                self.assertTrue(res_fail["rateLimited"])

                api_flush.call.side_effect = None
                api_flush.call.return_value = {"id": "srv-1"}
                res_ok = clockify.flush_pending(clockify.load_config(), api_flush, ident, "api-key")
                self.assertEqual(res_ok["synced"], 1)
                self.assertEqual(res_ok["remaining"], 0)
                self.assertFalse(clockify.pending_path().exists())

                # 7. Disconnect clears pending file
                clockify.enqueue_pending_op(clockify.load_config(), ident, clockify._credential_fingerprint("k1", "api-key"), {
                    "opId": "x1", "kind": "stop", "end": "2026-11-22T12:00:00Z", "queuedAt": "2026-11-22T12:00:00Z",
                })
                self.assertTrue(clockify.pending_path().exists())
                clockify.cmd_clear_key(clockify.build_parser().parse_args(["clear-key", *discard_queue_args()]))
                self.assertFalse(clockify.pending_path().exists())

    def test_v131_server_running_cache_compaction_concurrency_and_config_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "ep1"}), encoding="utf-8")
            local_tz = datetime.now().astimezone().tzinfo
            today_date = datetime.now().astimezone().date()
            today_iso = today_date.strftime("%Y-%m-%d")
            loaded_start_iso = (today_date - timedelta(days=21)).strftime("%Y-%m-%d")
            start_local_dt = datetime(today_date.year, today_date.month, today_date.day, 11, 0, 0, tzinfo=local_tz)
            start_utc_iso = clockify.utc_stamp(start_local_dt.astimezone(timezone.utc))
            fixed_now_utc = datetime(today_date.year, today_date.month, today_date.day, 15, 0, 0, tzinfo=local_tz).astimezone(timezone.utc)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False), \
                 mock.patch.object(clockify, "now_utc", return_value=fixed_now_utc):
                # 1. Malformed desktop JWT fingerprint does not crash
                fp_bad = clockify._credential_fingerprint("not.a.valid.jwt", "desktop-app")
                self.assertTrue(fp_bad)

                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                server_running = {
                    "id": "srv-run-1",
                    "description": "Server active",
                    "projectId": "p1",
                    "projectName": "Alpha",
                    "projectColor": "#039BE5",
                    "clientName": "",
                    "taskId": "",
                    "taskName": "",
                    "tagIds": [],
                    "tagNames": [],
                    "billable": True,
                    "isLocked": False,
                    "start": start_utc_iso,
                    "end": "",
                    "startLocal": "11:00",
                    "endLocal": "",
                    "dateIso": today_iso,
                    "dateLabel": "Today",
                    "seconds": 0,
                    "running": True,
                }
                clockify.save_cache({
                    "configured": True,
                    "userId": "u1",
                    "userName": "Tester",
                    "workspaceId": "w1",
                    "workspaceName": "Main",
                    "projects": [{"id": "p1", "name": "Alpha", "color": "#039BE5", "tasks": []}],
                    "tags": [],
                    "clients": [],
                    "workspaces": [{"id": "w1", "name": "Main"}],
                    "running": server_running,
                    "recentEntries": [{"id": "local:leak", "description": "Must strip", "pendingSync": True}],
                    "loadedStartDate": loaded_start_iso,
                    "loadedEndDate": today_iso,
                    "fullLoaded": True,
                })
                restored = clockify._payload_from_cache(clockify.load_config(), "api-key", fp)
                self.assertIsNotNone(restored["running"])
                self.assertEqual(restored["running"]["id"], "srv-run-1")
                self.assertEqual(restored["recentEntries"], [])

                api_429 = mock.MagicMock()
                api_429.credential = "k1"
                api_429.auth_source = "api-key"
                api_429.good_host = "1.2.3.4"
                api_429.call.side_effect = clockify.ApiError("Free plan limit", 429, retry_after=300)

                with mock.patch.object(clockify, "open_client", return_value=(api_429, ident, "api-key")), \
                     mock.patch.object(clockify, "stop_running", side_effect=clockify.ApiError("Free plan limit", 429, retry_after=300)):
                    # 2. update-running on cached server timer queues instead of raising 429
                    r_upd = clockify.cmd_update_running(clockify.build_parser().parse_args([
                        "update-running", "--description", "Server active edited",
                    ]))
                    self.assertTrue(r_upd["ok"])
                    self.assertTrue(r_upd["queued"])
                    self.assertEqual(r_upd["running"]["description"], "Server active edited")
                    self.assertEqual(r_upd["pendingCount"], 1)

                    # 3. cmd_set_config preserves pendingCount in returned payload
                    cfg_res = clockify.cmd_set_config(clockify.build_parser().parse_args(["set-config", "--show-quota-footer", "false"]))
                    self.assertEqual(cfg_res["pendingCount"], 1)
                    self.assertFalse(cfg_res["showQuotaInFooter"])

                    # 4. stop on cached server timer adds finished entry + todaySeconds immediately
                    r_stop = clockify.cmd_stop(clockify.build_parser().parse_args(["stop", "--at", "12:00"]))
                    self.assertIsNone(r_stop["running"])
                    self.assertEqual(len(r_stop["recentEntries"]), 1)
                    self.assertEqual(r_stop["recentEntries"][0]["seconds"], 3600)
                    self.assertGreaterEqual(r_stop["todaySeconds"], 3600)

                    # Clear queue and test start(local:A) -> start(local:B) compaction + local:A edit/delete
                    clockify.clear_pending()
                    r_a = clockify.cmd_start(clockify.build_parser().parse_args(["start", "--description", "Task A", "--start", "09:00"]))
                    id_a = r_a["running"]["id"]
                    r_b = clockify.cmd_start(clockify.build_parser().parse_args(["start", "--description", "Task B", "--start", "10:00"]))
                    self.assertEqual(r_b["pendingCount"], 3)  # stop(srv-run-1) + add-manual(A) + start(B)
                    self.assertEqual(r_b["running"]["description"], "Task B")
                    r_edit_a = clockify.cmd_update_entry(clockify.build_parser().parse_args(["update-entry", "--id", id_a, "--description", "Task A edited"]))
                    self.assertEqual(r_edit_a["pendingCount"], 3)
                    self.assertTrue(any(e["description"] == "Task A edited" for e in r_edit_a["recentEntries"]))
                    r_del_a = clockify.cmd_delete_entry(clockify.build_parser().parse_args(["delete-entry", "--id", id_a]))
                    self.assertEqual(r_del_a["pendingCount"], 2)  # stop(srv-run-1) + start(B) remain

                    # Missing local: ID raises ApiError on continue-entry/duplicate-entry
                    with self.assertRaises(clockify.ApiError):
                        clockify.cmd_continue_entry(clockify.build_parser().parse_args(["continue-entry", "--id", "local:missing"]))
                    with self.assertRaises(clockify.ApiError):
                        clockify.cmd_duplicate_entry(clockify.build_parser().parse_args(["duplicate-entry", "--id", "local:missing"]))

                # 5. Mid-split 429 during flush_pending converts split-running -> start and completes on retry
                clockify.clear_pending()
                clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                    "opId": "split1",
                    "kind": "split-running",
                    "targetEntryId": "srv-run-1",
                    "splitAt": f"{today_iso}T09:00:00Z",
                    "newLocalId": "local:split2",
                    "queuedAt": f"{today_iso}T09:00:00Z",
                })
                api_split = mock.MagicMock()
                api_split.credential = "k1"
                api_split.auth_source = "api-key"
                api_split.call.side_effect = [
                    [{"id": "srv-run-1", "description": "Split base", "billable": True, "projectId": "p1", "tagIds": []}],
                    clockify.ApiError("429 on POST", 429),
                ]
                with mock.patch.object(clockify, "stop_running", return_value={"id": "srv-run-1"}):
                    res_split_429 = clockify.flush_pending(clockify.load_config(), api_split, ident, "api-key")
                self.assertEqual(res_split_429["remaining"], 1)
                saved_ops = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)
                self.assertEqual(saved_ops[0]["kind"], "start")
                self.assertFalse(saved_ops[0]["stopBeforeStart"])

                # 6. Concurrent enqueue_pending_op while flush_pending is mid-HTTP call is preserved
                enqueued = [False]
                def _call_with_concurrent_enqueue(*_args, **_kwargs):
                    if not enqueued[0]:
                        enqueued[0] = True
                        clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                            "opId": "concurrent-op",
                            "kind": "add-manual",
                            "localId": "local:conc",
                            "body": {"start": "2026-11-22T10:00:00Z", "end": "2026-11-22T10:30:00Z", "description": "Concurrent", "billable": False, "tagIds": []},
                            "queuedAt": "2026-11-22T10:30:00Z",
                        })
                    return {"id": "srv-2"}

                api_conc = mock.MagicMock()
                api_conc.credential = "k1"
                api_conc.auth_source = "api-key"
                api_conc.call.side_effect = _call_with_concurrent_enqueue
                res_conc = clockify.flush_pending(clockify.load_config(), api_conc, ident, "api-key")
                self.assertEqual(res_conc["synced"], 2)
                self.assertEqual(res_conc["remaining"], 0)

                # 7. cmd_switch_workspace rotates authEpoch
                before_epoch = clockify.load_config().get("authEpoch")
                with mock.patch.object(clockify, "open_client", return_value=(FakeClockify(), ident, "api-key")), \
                     mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}), \
                     mock.patch.object(clockify, "Api", return_value=FakeClockify()):
                    clockify.cmd_switch_workspace(clockify.build_parser().parse_args(["switch-workspace", "--workspace", "w2"]))
                after_epoch = clockify.load_config().get("authEpoch")
                self.assertNotEqual(before_epoch, after_epoch)

    def test_v132_queued_conflict_blocks_mutating_replaced_server_timer(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                local_tz = datetime.now().astimezone().tzinfo
                today_date = datetime.now().astimezone().date()
                today_iso = today_date.strftime("%Y-%m-%d")
                fixed_now = datetime(today_date.year, today_date.month, today_date.day, 15, 0, 0, tzinfo=local_tz).astimezone(timezone.utc)
                start_iso = clockify.utc_stamp(datetime(today_date.year, today_date.month, today_date.day, 11, 0, 0, tzinfo=local_tz).astimezone(timezone.utc))

                cache_seed = {
                    "configured": True,
                    "userId": "u1",
                    "userName": "Tester",
                    "workspaceId": "w1",
                    "workspaceName": "Main",
                    "projects": [{"id": "p1", "name": "Alpha", "color": "#039BE5", "tasks": []}],
                    "tags": [],
                    "clients": [],
                    "workspaces": [{"id": "w1", "name": "Main"}],
                    "running": {
                        "id": "srv-run-1",
                        "description": "Original task",
                        "projectId": "p1",
                        "projectName": "Alpha",
                        "projectColor": "#039BE5",
                        "clientName": "",
                        "taskId": "",
                        "taskName": "",
                        "tagIds": [],
                        "tagNames": [],
                        "billable": False,
                        "isLocked": False,
                        "start": start_iso,
                        "end": "",
                        "startLocal": "11:00",
                        "endLocal": "",
                        "dateIso": today_iso,
                        "dateLabel": "Today",
                        "seconds": 0,
                        "running": True,
                    },
                    "recentEntries": [{"id": "old-1", "description": "Previous", "start": start_iso, "end": start_iso, "dateIso": today_iso, "seconds": 0, "billable": False, "running": False}],
                    "loadedStartDate": today_iso,
                    "loadedEndDate": today_iso,
                    "fullLoaded": True,
                }
                clockify.save_cache(cache_seed)

                replacement_entry = {
                    "id": "srv-run-2",
                    "description": "Web replacement",
                    "billable": True,
                    "projectId": "p1",
                    "tagIds": [],
                    "timeInterval": {"start": start_iso},
                }

                api_429 = mock.MagicMock()
                api_429.credential = "k1"
                api_429.auth_source = "api-key"
                api_429.good_host = "1.2.3.4"
                api_429.call.side_effect = clockify.ApiError("Free plan limit", 429, retry_after=300)

                def _queue_cmd(argv):
                    clockify.clear_pending()
                    with mock.patch.object(clockify, "open_client", return_value=(api_429, ident, "api-key")), \
                         mock.patch.object(clockify, "stop_running", side_effect=clockify.ApiError("Free plan limit", 429, retry_after=300)):
                        return getattr(clockify, {
                            "discard": "cmd_discard",
                            "stop": "cmd_stop",
                            "update-running": "cmd_update_running",
                            "split-running": "cmd_split_running",
                            "start": "cmd_start",
                            "continue-entry": "cmd_continue_entry",
                        }[argv[0]])(clockify.build_parser().parse_args(argv))

                with mock.patch.object(clockify, "now_utc", return_value=fixed_now):
                    # Verify queue-time target binding + 409 conflict for all 5 op types (plus continue-entry)
                    scenarios = [
                        (["discard", "--expected-id", "srv-run-1"], "targetEntryId"),
                        (["stop", "--at", "12:00", "--expected-id", "srv-run-1"], "targetEntryId"),
                        (["update-running", "--description", "Edited", "--expected-id", "srv-run-1"], "targetEntryId"),
                        (["split-running", "--at", "12:00", "--expected-id", "srv-run-1"], "targetEntryId"),
                        (["start", "--description", "Next", "--expected-id", "srv-run-1"], "stopTargetEntryId"),
                        (["continue-entry", "--id", "old-1", "--expected-running-id", "srv-run-1"], "stopTargetEntryId"),
                    ]
                    for argv, target_key in scenarios:
                        res_q = _queue_cmd(argv)
                        self.assertTrue(res_q["queued"], msg=argv)
                        ops = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)
                        self.assertEqual(ops[0][target_key], "srv-run-1", msg=f"{argv}: {ops}")

                        api_replay = mock.MagicMock()
                        api_replay.credential = "k1"
                        api_replay.auth_source = "api-key"
                        api_replay.good_host = "1.2.3.4"
                        with mock.patch.object(clockify, "time_entries", return_value=[replacement_entry]), \
                             mock.patch.object(clockify, "stop_running") as mock_stop, \
                             mock.patch.object(clockify, "open_client", return_value=(api_replay, ident, "api-key")):
                            flush_res = clockify.flush_pending(clockify.load_config(), api_replay, ident, "api-key")
                            self.assertTrue(flush_res["conflict"], msg=argv)
                            self.assertFalse(flush_res["rateLimited"], msg=argv)
                            self.assertEqual(flush_res["synced"], 0, msg=argv)
                            self.assertGreaterEqual(flush_res["remaining"], 1, msg=argv)
                            _assert_only_target_reads(self, api_replay, "srv-run-1", msg=argv)
                            mock_stop.assert_not_called()

                            persisted = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)
                            self.assertTrue(persisted[0].get("conflict"), msg=argv)

                            sync_res = clockify.cmd_sync_pending(clockify.build_parser().parse_args(["sync-pending"]))
                            self.assertFalse(sync_res["ok"], msg=argv)
                            self.assertEqual(sync_res["httpStatus"], 409, msg=argv)
                            self.assertTrue(sync_res["pendingConflict"], msg=argv)
                            self.assertIn("srv-run-1", sync_res["pendingConflict"], msg=argv)
                            self.assertIn("srv-run-2", sync_res["pendingConflict"], msg=argv)

                            status_res = clockify.cmd_status(clockify.build_parser().parse_args(["status"]))
                            self.assertFalse(status_res["ok"], msg=argv)
                            self.assertEqual(status_res["httpStatus"], 409, msg=argv)
                            self.assertTrue(status_res["pendingConflict"], msg=argv)

                    # Also verify raw split-running (cold cache) conflict
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                        "opId": "raw-split",
                        "kind": "split-running",
                        "targetEntryId": "srv-run-1",
                        "targetDescription": "Original task",
                        "splitAt": start_iso,
                        "newLocalId": "local:s2",
                        "queuedAt": start_iso,
                    })
                    api_raw = mock.MagicMock()
                    api_raw.credential = "k1"
                    api_raw.auth_source = "api-key"
                    with mock.patch.object(clockify, "time_entries", return_value=[replacement_entry]), \
                         mock.patch.object(clockify, "stop_running") as mock_stop:
                        res_raw = clockify.flush_pending(clockify.load_config(), api_raw, ident, "api-key")
                        self.assertTrue(res_raw["conflict"])
                        _assert_only_target_reads(self, api_raw, "srv-run-1")
                        mock_stop.assert_not_called()

                    # Partial flush (op1 add-manual succeeds, op2 discard hits 409) must NOT report waiting for quota
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                        "opId": "m1",
                        "kind": "add-manual",
                        "localId": "local:m1",
                        "body": {"start": start_iso, "end": start_iso, "description": "Manual", "billable": False, "tagIds": []},
                        "queuedAt": start_iso,
                    })
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                        "opId": "d1",
                        "kind": "discard",
                        "targetEntryId": "srv-run-1",
                        "targetDescription": "Original task",
                        "queuedAt": start_iso,
                    })
                    api_partial = mock.MagicMock()
                    api_partial.credential = "k1"
                    api_partial.auth_source = "api-key"
                    api_partial.good_host = "1.2.3.4"
                    api_partial.call.return_value = {"id": "created-m1"}
                    with mock.patch.object(clockify, "open_client", return_value=(api_partial, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[replacement_entry]):
                        sync_partial = clockify.cmd_sync_pending(clockify.build_parser().parse_args(["sync-pending"]))
                        self.assertFalse(sync_partial["ok"])
                        self.assertEqual(sync_partial["httpStatus"], 409)
                        self.assertEqual(sync_partial["pendingCount"], 1)
                        self.assertTrue(sync_partial["pendingConflict"])
                        self.assertIn("Synced 1 queued change", sync_partial["error"])
                        self.assertNotIn("waiting for quota", sync_partial.get("note", ""))

                    # cmd_clear_pending clears pendingConflict and pendingCount
                    cleared = clockify.cmd_clear_pending(clockify.build_parser().parse_args(["clear-pending"]))
                    self.assertTrue(cleared["ok"])
                    self.assertEqual(cleared["pendingCount"], 0)
                    self.assertEqual(cleared["pendingConflict"], "")

    def test_v132_absent_server_timer_vs_start_stop_before_start_and_unbound_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                stamp = "2026-12-02T10:00:00Z"

                # 1. When server has no running timer (in-progress=[]), stop/discard/update-running/split-running raise 409
                for op in (
                    {"opId": "o1", "kind": "discard", "targetEntryId": "srv-run-1", "queuedAt": stamp},
                    {"opId": "o2", "kind": "stop", "end": stamp, "targetEntryId": "srv-run-1", "queuedAt": stamp},
                    {"opId": "o3", "kind": "update-running", "targetEntryId": "srv-run-1", "body": {"start": stamp, "description": "X", "billable": False, "tagIds": []}, "queuedAt": stamp},
                    {"opId": "o4", "kind": "split-running", "targetEntryId": "srv-run-1", "splitAt": stamp, "newLocalId": "local:s", "queuedAt": stamp},
                ):
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, op)
                    api_absent = mock.MagicMock()
                    api_absent.credential = "k1"
                    api_absent.auth_source = "api-key"
                    with mock.patch.object(clockify, "time_entries", return_value=[]), \
                         mock.patch.object(clockify, "stop_running") as mock_stop:
                        res = clockify.flush_pending(clockify.load_config(), api_absent, ident, "api-key")
                        self.assertTrue(res["conflict"], msg=op["kind"])
                        self.assertEqual(res["remaining"], 1, msg=op["kind"])
                        # v1.3.5: stop/split may read the target by ID to detect an already-applied
                        # stop (crash after PATCH), but nothing is ever written.
                        for c in api_absent.call.call_args_list:
                            self.assertEqual(c.args[0], "GET", msg=op["kind"])
                            self.assertEqual(c.args[1], "/workspaces/w1/time-entries/srv-run-1", msg=op["kind"])
                        if op["kind"] not in ("stop", "split-running"):
                            api_absent.call.assert_not_called()
                        mock_stop.assert_not_called()

                # 2. start(stopBeforeStart=True) proceeds cleanly when in-progress=[] (skips stop_running and POSTs)
                clockify.clear_pending()
                clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                    "opId": "st1",
                    "kind": "start",
                    "localId": "local:st1",
                    "stopBeforeStart": True,
                    "stopTargetEntryId": "srv-run-1",
                    "stopTargetDescription": "Already stopped",
                    "body": {"start": stamp, "description": "New work", "billable": False, "tagIds": []},
                    "queuedAt": stamp,
                })
                api_start = mock.MagicMock()
                api_start.credential = "k1"
                api_start.auth_source = "api-key"
                api_start.call.return_value = {"id": "srv-new-1"}
                with mock.patch.object(clockify, "time_entries", return_value=[]), \
                     mock.patch.object(clockify, "stop_running") as mock_stop:
                    res_st = clockify.flush_pending(clockify.load_config(), api_start, ident, "api-key")
                    self.assertEqual(res_st["synced"], 1)
                    self.assertEqual(res_st["remaining"], 0)
                    self.assertFalse(res_st["conflict"])
                    mock_stop.assert_not_called()
                    api_start.call.assert_called_once()

                # 3. Unbound legacy ops (no targetEntryId) raise 409 when a timer is running (and start proceeds only if absent)
                running_srv = [{"id": "srv-run-2", "description": "Active", "timeInterval": {"start": stamp}}]
                for op in (
                    {"opId": "u1", "kind": "discard", "queuedAt": stamp},
                    {"opId": "u2", "kind": "stop", "end": stamp, "queuedAt": stamp},
                    {"opId": "u3", "kind": "update-running", "body": {"start": stamp, "description": "X", "billable": False, "tagIds": []}, "queuedAt": stamp},
                    {"opId": "u4", "kind": "split-running", "splitAt": stamp, "newLocalId": "local:s", "queuedAt": stamp},
                    {"opId": "u5", "kind": "start", "localId": "local:u5", "stopBeforeStart": True, "body": {"start": stamp, "description": "New"}, "queuedAt": stamp},
                ):
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, op)
                    api_unbound = mock.MagicMock()
                    api_unbound.credential = "k1"
                    api_unbound.auth_source = "api-key"
                    with mock.patch.object(clockify, "time_entries", return_value=running_srv), \
                         mock.patch.object(clockify, "stop_running") as mock_stop:
                        res_un = clockify.flush_pending(clockify.load_config(), api_unbound, ident, "api-key")
                        self.assertTrue(res_un["conflict"], msg=op["kind"])
                        api_unbound.call.assert_not_called()
                        mock_stop.assert_not_called()

    def test_v132_compaction_preserves_target_and_matching_replay_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                stamp = "2026-12-02T10:00:00Z"
                end_stamp = "2026-12-02T11:00:00Z"

                base_start = {
                    "opId": "s1",
                    "kind": "start",
                    "localId": "local:1",
                    "stopBeforeStart": True,
                    "stopTargetEntryId": "srv-run-1",
                    "stopTargetDescription": "Server orig",
                    "body": {"start": stamp, "description": "Local 1", "billable": False, "tagIds": []},
                    "queuedAt": stamp,
                }

                # Compaction preserves targetEntryId + targetDescription across stop, discard, split-running, and second start
                for next_op, expected_kinds in (
                    ({"opId": "n1", "kind": "stop", "end": end_stamp, "queuedAt": end_stamp}, ["stop", "add-manual"]),
                    ({"opId": "n2", "kind": "discard", "queuedAt": end_stamp}, ["stop"]),
                    ({"opId": "n3", "kind": "split-running", "splitAt": end_stamp, "newLocalId": "local:2", "queuedAt": end_stamp}, ["stop", "add-manual", "start"]),
                    ({"opId": "n4", "kind": "start", "localId": "local:2", "stopBeforeStart": True, "stopTargetEntryId": "", "body": {"start": end_stamp, "description": "Local 2"}, "queuedAt": end_stamp}, ["stop", "add-manual", "start"]),
                ):
                    compacted = clockify._compact_and_append_op([base_start], next_op)
                    self.assertEqual([o["kind"] for o in compacted], expected_kinds, msg=next_op["kind"])
                    self.assertEqual(compacted[0]["targetEntryId"], "srv-run-1", msg=next_op["kind"])
                    self.assertEqual(compacted[0]["targetDescription"], "Server orig", msg=next_op["kind"])

                # update-running coalesces ONLY when targetEntryId matches
                upd1 = {"opId": "u1", "kind": "update-running", "targetEntryId": "srv-run-1", "body": {"start": stamp, "description": "A", "billable": False, "tagIds": []}}
                upd2 = {"opId": "u2", "kind": "update-running", "targetEntryId": "srv-run-1", "body": {"description": "B"}}
                upd3 = {"opId": "u3", "kind": "update-running", "targetEntryId": "srv-run-2", "body": {"description": "C"}}
                same_coalesced = clockify._compact_and_append_op([upd1], upd2)
                self.assertEqual(len(same_coalesced), 1)
                self.assertEqual(same_coalesced[0]["body"]["description"], "B")
                diff_kept = clockify._compact_and_append_op([upd1], upd3)
                self.assertEqual(len(diff_kept), 2)

                # Matching targetEntryId == srv-run-1 replays cleanly for all 5 op types
                fp = clockify._credential_fingerprint("k1", "api-key")
                matching_srv = [{"id": "srv-run-1", "description": "Server orig", "billable": False, "projectId": "p1", "tagIds": [], "timeInterval": {"start": stamp}}]
                for op in (
                    {"opId": "m-stop", "kind": "stop", "end": end_stamp, "targetEntryId": "srv-run-1", "queuedAt": end_stamp},
                    {"opId": "m-disc", "kind": "discard", "targetEntryId": "srv-run-1", "queuedAt": end_stamp},
                    {"opId": "m-upd", "kind": "update-running", "targetEntryId": "srv-run-1", "body": {"start": stamp, "description": "Edited", "billable": False, "tagIds": []}, "changes": {"description": "Edited"}, "base": {"description": "Server orig"}, "queuedAt": end_stamp},
                    {"opId": "m-split", "kind": "split-running", "targetEntryId": "srv-run-1", "splitAt": end_stamp, "newLocalId": "local:s2", "queuedAt": end_stamp},
                    {"opId": "m-start", "kind": "start", "localId": "local:s3", "stopBeforeStart": True, "stopTargetEntryId": "srv-run-1", "body": {"start": end_stamp, "description": "Next", "billable": False, "tagIds": []}, "queuedAt": end_stamp},
                ):
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, op)
                    api_ok = mock.MagicMock()
                    api_ok.credential = "k1"
                    api_ok.auth_source = "api-key"
                    api_ok.call.return_value = {"id": "ok-1"}
                    with mock.patch.object(clockify, "time_entries", return_value=matching_srv), \
                         mock.patch.object(clockify, "stop_running", return_value={"id": "srv-run-1"}):
                        res = clockify.flush_pending(clockify.load_config(), api_ok, ident, "api-key")
                        self.assertEqual(res["synced"], 1, msg=op["kind"])
                        self.assertEqual(res["remaining"], 0, msg=op["kind"])
                        self.assertFalse(res["conflict"], msg=op["kind"])

                # v1.3.6: a pre-1.3.6 update-running op (full body, no change tracking) pauses with a
                # conflict instead of overwriting newer server values; an explicit user retry applies it.
                clockify.clear_pending()
                clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                    "opId": "legacy-upd", "kind": "update-running", "targetEntryId": "srv-run-1",
                    "body": {"start": stamp, "description": "Edited", "billable": False, "tagIds": []}, "queuedAt": end_stamp,
                })
                api_l = mock.MagicMock()
                api_l.credential = "k1"
                api_l.auth_source = "api-key"
                api_l.call.return_value = {"id": "srv-run-1"}
                with mock.patch.object(clockify, "time_entries", return_value=matching_srv):
                    res_l = clockify.flush_pending(clockify.load_config(), api_l, ident, "api-key")
                    self.assertTrue(res_l["conflict"])
                    api_l.call.assert_not_called()
                    res_l2 = answer_conflict(api_l, ident, user_retry=True)
                    self.assertEqual(res_l2["remaining"], 0)
                    self.assertEqual(api_l.call.call_args_list[0].args[0], "PUT")

    def test_v132_online_expected_id_mismatch_and_qml_conflict_ui(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                stamp = "2026-12-02T09:00:00Z"
                replacement = [{"id": "srv-run-2", "description": "Replaced", "billable": False, "tagIds": [], "timeInterval": {"start": stamp}}]

                # Online mismatch raises 409 without mutating replacement timer
                for argv in (
                    ["discard", "--expected-id", "srv-run-1"],
                    ["update-running", "--description", "Hack", "--expected-id", "srv-run-1"],
                    ["split-running", "--expected-id", "srv-run-1"],
                    ["stop", "--expected-id", "srv-run-1"],
                    ["stop", "--minutes-ago", "5", "--expected-id", "srv-run-1"],
                ):
                    api = mock.MagicMock()
                    api.credential = "k1"
                    api.auth_source = "api-key"
                    with mock.patch.object(clockify, "open_client", return_value=(api, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=replacement), \
                         mock.patch.object(clockify, "stop_running") as mock_stop:
                        with self.assertRaises(clockify.ApiError) as ctx_err:
                            getattr(clockify, {
                                "discard": "cmd_discard",
                                "update-running": "cmd_update_running",
                                "split-running": "cmd_split_running",
                                "stop": "cmd_stop",
                            }[argv[0]])(clockify.build_parser().parse_args(argv))
                        self.assertEqual(ctx_err.exception.code, 409, msg=argv)
                        api.call.assert_not_called()
                        mock_stop.assert_not_called()

                # Online cmd_stop with default expected_id == "" fetches running entry and binds stop to its ID
                api_plain_stop = mock.MagicMock()
                api_plain_stop.credential = "k1"
                api_plain_stop.auth_source = "api-key"
                api_plain_stop.good_host = "1.2.3.4"
                running_plain = {"id": "srv-run-1", "description": "Active", "billable": False, "tagIds": [], "timeInterval": {"start": stamp}}
                with mock.patch.object(clockify, "open_client", return_value=(api_plain_stop, ident, "api-key")), \
                     mock.patch.object(clockify, "time_entries", return_value=[running_plain]) as mock_te, \
                     mock.patch.object(clockify, "stop_running", return_value={"id": "srv-run-1", "timeInterval": {"start": stamp, "end": "2026-12-02T10:00:00Z"}}) as mock_stop, \
                     mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                    res_plain = clockify.cmd_stop(clockify.build_parser().parse_args(["stop"]))
                    self.assertTrue(res_plain["ok"])
                    mock_te.assert_called_once_with(ident, api_plain_stop, {"in-progress": "true"})
                    mock_stop.assert_called_once_with(
                        ident,
                        api_plain_stop,
                        end_dt=None,
                        entry=running_plain,
                        require_running=True,
                        clamp_end=True,
                    )

                # main() surfaces 409 + pendingConflict in JSON when _flush_before_mutation hits conflict
                clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                    "opId": "c1", "kind": "discard", "targetEntryId": "srv-run-1", "queuedAt": stamp,
                })
                api_main = mock.MagicMock()
                api_main.credential = "k1"
                api_main.auth_source = "api-key"
                with mock.patch.object(clockify, "open_client", return_value=(api_main, ident, "api-key")), \
                     mock.patch.object(clockify, "time_entries", return_value=replacement):
                    buf = mock.MagicMock()
                    written = []
                    buf.write.side_effect = written.append
                    with mock.patch.object(sys, "stdout", buf):
                        rc = clockify.main(["discard"])
                    self.assertEqual(rc, 0)
                    out_payload = json.loads("".join(written))
                    self.assertFalse(out_payload["ok"])
                    self.assertEqual(out_payload["httpStatus"], 409)
                    self.assertTrue(out_payload["pendingConflict"])

        # Service.qml + Panel.qml checks
        service_src = (PLUGIN_DIR / "Service.qml").read_text(encoding="utf-8")
        panel_src = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn('property string pendingConflict: ""', service_src)
        self.assertIn('root.pendingConflict === ""', service_src)
        self.assertIn('--expected-id', service_src)
        self.assertIn('--expected-running-id', service_src)
        self.assertIn('clockify.pendingConflict !== ""', panel_src)
        self.assertIn('Retry Sync', panel_src)
        self.assertIn('root.urgent', panel_src)

        node = shutil.which("node")
        if node:
            service_path = PLUGIN_DIR / "Service.qml"
            model_path = PLUGIN_DIR / "Model.js"
            script = f"""
            const fs = require('fs');
            const vm = require('vm');
            const qml = fs.readFileSync({json.dumps(str(service_path))}, 'utf8');
            function extractFn(name) {{
              const start = qml.indexOf('function ' + name + '(');
              if (start === -1) throw new Error('Missing function ' + name);
              let depth = 0, inBody = false;
              for (let i = start; i < qml.length; i++) {{
                if (qml[i] === '{{') {{ depth++; inBody = true; }}
                else if (qml[i] === '}}') {{ depth--; if (inBody && depth === 0) return qml.slice(start, i + 1); }}
              }}
              throw new Error('Unclosed ' + name);
            }}
            const Model = {{}};
            vm.createContext(Model);
            vm.runInContext(fs.readFileSync({json.dumps(str(model_path))}, 'utf8'), Model);
            const calls = [];
            const ctx = {{
              Model,
              helperPath: '/tmp/clockify.py',
              ready: true,
              configured: true, authSource: 'api-key', readOnly: false,
              running: {{ id: 'srv-run-1', description: 'Work' }},
              tags: [], defaultTagIds: [],
              actionProcess: {{ running: false }},
              pendingCount: 0, pendingConflict: '',
              workspaces: [], projects: [], clients: [], recentEntries: [],
              todaySeconds: 0, weekSeconds: 0, monthSeconds: 0,
              todayBillableSeconds: 0, weekBillableSeconds: 0, monthBillableSeconds: 0,
              loadedStartDate: '', loadedEndDate: '', fetchedAt: '',
              fullLoaded: false, lastFullRefreshMs: 0, rateLimitedUntilMs: 0, _rateLimitStrikes: 0,
              quotaUsed: 0, quotaRemaining: 30, hourlyRequestLimit: 30, quotaResetSec: 0, quotaExhausted: false,
              workspaceName: '', workspaceId: '', userName: '', userEmail: '', userId: '',
              lastAutoStoppedId: '', pendingExportOverwritePath: '', pendingExportRequest: null,
              note: '', lastError: '',
              tagCsv(t) {{ return Model.toArray(t).join(','); }},
              runAction(cmd) {{ calls.push(cmd); }},
            }};
            vm.createContext(ctx);
            vm.runInContext([
              extractFn('_boundRunningId'),
              extractFn('_refuseReadOnly'),
              extractFn('start'),
              extractFn('stopAt'),
              extractFn('discard'),
              extractFn('splitRunning'),
              extractFn('updateRunning'),
              extractFn('continueEntry'),
              extractFn('_applyQuotaAndPending'),
              extractFn('clearAccountData'),
            ].join('\\n'), ctx);

            ctx.start('T', '', '', [], false);
            ctx.splitRunning(0, '');
            ctx.updateRunning('T2', '', '', [], false, 0, '');
            ctx.continueEntry('old-1');
            ctx.stopAt(0, '');
            ctx.running = {{ id: 'srv-run-1', description: 'Work' }};
            ctx.discard();

            const expectedFlags = ['--expected-id', '--expected-id', '--expected-id', '--expected-running-id', '--expected-id', '--expected-id'];
            if (calls.length !== expectedFlags.length) throw new Error('Unexpected call count: ' + calls.length);
            for (let i = 0; i < calls.length; i++) {{
              const idx = calls[i].indexOf(expectedFlags[i]);
              if (idx === -1 || calls[i][idx + 1] !== 'srv-run-1') {{
                throw new Error('Missing expected flag in call ' + i + ': ' + JSON.stringify(calls[i]));
              }}
            }}
            // v1.3.5: actions bound to an armed/opened entry ID refuse when the running entry changed.
            calls.length = 0;
            ctx.running = {{ id: 'srv-run-2', description: 'Replacement' }};
            ctx.discard('srv-run-1');
            ctx.stopAt(5, '', 'srv-run-1');
            ctx.updateRunning('T3', '', '', [], false, 0, '', 'srv-run-1');
            if (calls.length !== 0) throw new Error('Bound action ran against replaced timer: ' + JSON.stringify(calls));
            if (!ctx.running || ctx.running.id !== 'srv-run-2' || ctx.running.description !== 'Replacement') throw new Error('Optimistic state touched on refusal');
            if (ctx.lastError.indexOf('the running timer was not changed') === -1) throw new Error('Refusal not surfaced');
            ctx.discard('srv-run-2');
            if (calls.length !== 1 || calls[0][calls[0].indexOf('--expected-id') + 1] !== 'srv-run-2') throw new Error('Bound discard did not send armed ID: ' + JSON.stringify(calls));
            ctx._applyQuotaAndPending({{ pendingCount: 1, pendingConflict: 'Conflict details' }});
            if (ctx.pendingConflict !== 'Conflict details') throw new Error('pendingConflict not set');
            ctx.clearAccountData();
            if (ctx.pendingConflict !== '') throw new Error('pendingConflict not cleared');
            """
            proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_v136_stop_running_entry_addressed_put_no_patch_no_restore(self):
        ident = clockify.Identity("u1", "w1", "Tester")
        path = "/workspaces/w1/time-entries/srv-run-1"
        orig_entry = {
            "id": "srv-run-1",
            "description": "Deep work",
            "billable": True,
            "projectId": "p1",
            "taskId": "t1",
            "tagIds": ["g1", "g2"],
            "type": "REGULAR",
            "customFieldValues": [{"customFieldId": "cf1", "value": "v", "name": "Ticket"}],
            "timeInterval": {"start": "2026-12-03T10:00:00Z"},
        }
        stopped = dict(orig_entry, timeInterval={"start": "2026-12-03T10:00:00Z", "end": "2026-12-03T10:05:00Z"})
        end_dt = datetime(2026, 12, 3, 10, 5, 0, tzinfo=timezone.utc)

        # 1. GET the same entry immediately before, then one PUT addressed to that ID only.
        api = mock.MagicMock()
        api.call.side_effect = [dict(orig_entry), dict(stopped)]
        res = clockify.stop_running(ident, api, end_dt=end_dt, entry={"id": "srv-run-1"})
        self.assertEqual(res["id"], "srv-run-1")
        self.assertEqual(
            api.call.call_args_list,
            [
                mock.call("GET", path),
                mock.call(
                    "PUT",
                    path,
                    body={
                        "start": "2026-12-03T10:00:00Z",
                        "end": "2026-12-03T10:05:00Z",
                        "description": "Deep work",
                        "billable": True,
                        "tagIds": ["g1", "g2"],
                        "projectId": "p1",
                        "taskId": "t1",
                        "type": "REGULAR",
                        "customFields": [{"customFieldId": "cf1", "value": "v"}],
                    },
                    no_resend=True,
                ),
            ],
        )
        # Never the user-scoped PATCH, never a write to another entry.
        self.assertFalse(any(c.args[0] == "PATCH" for c in api.call.call_args_list))

        # 2. Clamp end > start on clock skew / sub-second tie.
        for skew_end in (
            datetime(2026, 12, 3, 9, 59, 58, tzinfo=timezone.utc),
            datetime(2026, 12, 3, 10, 0, 0, 400000, tzinfo=timezone.utc),
        ):
            api_clamp = mock.MagicMock()
            api_clamp.call.side_effect = [dict(orig_entry), dict(stopped)]
            clockify.stop_running(ident, api_clamp, end_dt=skew_end, entry=orig_entry, clamp_end=True)
            self.assertEqual(api_clamp.call.call_args_list[-1].kwargs["body"]["end"], "2026-12-03T10:00:01Z")

        # 3. Deleted (404) or already stopped elsewhere: no write; 409 when require_running.
        for first in (clockify.ApiError("Not found", 404), dict(orig_entry, timeInterval={"start": "2026-12-03T10:00:00Z", "end": "2026-12-03T10:02:00Z"})):
            for require in (True, False):
                api_gone = mock.MagicMock()
                api_gone.call.side_effect = [first]
                if require:
                    with self.assertRaises(clockify.ApiError) as ctx:
                        clockify.stop_running(ident, api_gone, end_dt=end_dt, entry=orig_entry, require_running=True)
                    self.assertEqual(ctx.exception.code, 409)
                else:
                    self.assertIsNone(clockify.stop_running(ident, api_gone, end_dt=end_dt, entry=orig_entry))
                self.assertEqual([c.args[0] for c in api_gone.call.call_args_list], ["GET"])

        # 4. Lost PUT response: re-read first; our end landed -> success without re-sending.
        api_amb = mock.MagicMock()
        api_amb.call.side_effect = [dict(orig_entry), clockify.ApiError("lost", 0, ambiguous=True), dict(stopped)]
        res_amb = clockify.stop_running(ident, api_amb, end_dt=end_dt, entry=orig_entry, require_running=True)
        self.assertEqual(res_amb["id"], "srv-run-1")
        self.assertEqual([c.args[0] for c in api_amb.call.call_args_list], ["GET", "PUT", "GET"])

        # 5. Lost PUT response and the entry is still running: rebuild from the new read (keeping a
        #    concurrent edit seen there) and send once more; a second unknown outcome is surfaced.
        edited = dict(orig_entry, description="Edited on web")
        api_amb2 = mock.MagicMock()
        api_amb2.call.side_effect = [dict(orig_entry), clockify.ApiError("lost", 0, ambiguous=True), dict(edited), dict(stopped, description="Edited on web")]
        clockify.stop_running(ident, api_amb2, end_dt=end_dt, entry=orig_entry)
        self.assertEqual([c.args[0] for c in api_amb2.call.call_args_list], ["GET", "PUT", "GET", "PUT"])
        self.assertEqual(api_amb2.call.call_args_list[3].kwargs["body"]["description"], "Edited on web")
        api_amb3 = mock.MagicMock()
        api_amb3.call.side_effect = [dict(orig_entry), clockify.ApiError("lost", 0, ambiguous=True), dict(orig_entry), clockify.ApiError("lost", 0, ambiguous=True)]
        with self.assertRaises(clockify.ApiError) as ctx:
            clockify.stop_running(ident, api_amb3, end_dt=end_dt, entry=orig_entry)
        self.assertTrue(ctx.exception.ambiguous)
        self.assertEqual([c.args[0] for c in api_amb3.call.call_args_list], ["GET", "PUT", "GET", "PUT"])

        # 6. Lost PUT response and someone else stopped it with another end: 409, no further write.
        api_amb4 = mock.MagicMock()
        api_amb4.call.side_effect = [dict(orig_entry), clockify.ApiError("lost", 0, ambiguous=True),
                                     dict(orig_entry, timeInterval={"start": "2026-12-03T10:00:00Z", "end": "2026-12-03T10:03:00Z"})]
        with self.assertRaises(clockify.ApiError) as ctx:
            clockify.stop_running(ident, api_amb4, end_dt=end_dt, entry=orig_entry, require_running=True)
        self.assertEqual(ctx.exception.code, 409)

        api_500 = mock.MagicMock()
        api_500.call.side_effect = [dict(orig_entry), clockify.ApiError("Server error", 500)]
        with self.assertRaises(clockify.ApiError) as err_ctx:
            clockify.stop_running(ident, api_500, end_dt=end_dt, entry=orig_entry)
        self.assertEqual(err_ctx.exception.code, 500)

        # 7. entry=None fetches in-progress and returns None when empty
        api_empty = mock.MagicMock()
        with mock.patch.object(clockify, "time_entries", return_value=[]):
            self.assertIsNone(clockify.stop_running(ident, api_empty))
            api_empty.call.assert_not_called()

    def test_v136_api_put_with_no_resend_is_never_replayed_after_send(self):
        api = clockify.Api("k1", addresses=[(2, ("1.1.1.1", 443)), (2, ("2.2.2.2", 443))], ssl_context=mock.MagicMock())
        conn = mock.MagicMock()
        conn.getresponse.side_effect = TimeoutError("timed out")
        with mock.patch.object(api, "_open", return_value=conn):
            with self.assertRaises(clockify.ApiError) as ctx:
                api.call("PUT", "/workspaces/w1/time-entries/e1", body={"start": "x"}, no_resend=True)
        self.assertTrue(ctx.exception.ambiguous)
        self.assertEqual(conn.request.call_count, 1)

    def test_v133_queued_replay_stop_split_and_stop_before_start_use_bound_put(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                start_stamp = "2026-12-03T10:00:00Z"
                end_stamp = "2026-12-03T11:00:00Z"
                srv_entry = {
                    "id": "srv-run-1",
                    "description": "Original work",
                    "billable": True,
                    "projectId": "p1",
                    "taskId": "t1",
                    "tagIds": ["g1"],
                    "timeInterval": {"start": start_stamp},
                }
                stopped_entry = dict(srv_entry, timeInterval={"start": start_stamp, "end": end_stamp})
                entry_path = "/workspaces/w1/time-entries/srv-run-1"
                cases = [
                    (
                        {"opId": "q-stop", "kind": "stop", "end": end_stamp, "targetEntryId": "srv-run-1", "queuedAt": end_stamp},
                        [("GET", entry_path), ("PUT", entry_path)],
                        [dict(srv_entry), dict(stopped_entry)],
                    ),
                    (
                        {"opId": "q-split", "kind": "split-running", "targetEntryId": "srv-run-1", "splitAt": end_stamp, "newLocalId": "local:s2", "queuedAt": end_stamp},
                        [
                            ("GET", entry_path),
                            ("PUT", entry_path),
                            ("POST", "/workspaces/w1/time-entries"),
                        ],
                        [dict(srv_entry), dict(stopped_entry), {"id": "srv-res"}],
                    ),
                    (
                        {"opId": "q-start", "kind": "start", "localId": "local:s3", "stopBeforeStart": True, "stopTargetEntryId": "srv-run-1", "body": {"start": end_stamp, "description": "Next"}, "queuedAt": end_stamp},
                        [
                            ("GET", entry_path),
                            ("PUT", entry_path),
                            ("POST", "/workspaces/w1/time-entries"),
                        ],
                        [dict(srv_entry), dict(stopped_entry), {"id": "srv-res"}],
                    ),
                ]
                for op, expected_calls, side_effects in cases:
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, op)
                    api = mock.MagicMock()
                    api.credential = "k1"
                    api.auth_source = "api-key"
                    api.call.side_effect = side_effects
                    with mock.patch.object(clockify, "time_entries", return_value=[srv_entry]):
                        res = clockify.flush_pending(clockify.load_config(), api, ident, "api-key")
                    self.assertEqual(res["synced"], 1, msg=op["kind"])
                    self.assertEqual(res["remaining"], 0, msg=op["kind"])
                    actual_calls = [(c.args[0], c.args[1]) for c in api.call.call_args_list]
                    self.assertEqual(actual_calls, expected_calls, msg=op["kind"])
                    # v1.3.6: the stop is an entry-addressed PUT (never the user-scoped PATCH), sent without resend.
                    self.assertFalse(any(m == "PATCH" for m, _ in actual_calls), msg=op["kind"])
                    self.assertEqual(api.call.call_args_list[1].kwargs["body"]["end"], end_stamp, msg=op["kind"])
                    self.assertTrue(api.call.call_args_list[1].kwargs["no_resend"], msg=op["kind"])
                    if op["kind"] == "split-running":
                        self.assertEqual(api.call.call_args_list[2].kwargs["body"]["start"], end_stamp)

    def test_v133_online_stop_split_start_continue_entry_bound_put_and_expected_id_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                stamp = "2026-12-03T09:00:00Z"
                fixed_now = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
                running_1 = {
                    "id": "srv-run-1",
                    "description": "Original",
                    "billable": True,
                    "projectId": "p1",
                    "tagIds": ["g1"],
                    "timeInterval": {"start": stamp},
                }
                running_2 = {
                    "id": "srv-run-2",
                    "description": "Replacement",
                    "billable": False,
                    "tagIds": [],
                    "timeInterval": {"start": stamp},
                }
                old_entry = {
                    "id": "old-1",
                    "description": "Previous task",
                    "billable": False,
                    "projectId": "p1",
                    "tagIds": [],
                    "timeInterval": {"start": "2026-12-03T07:00:00Z", "end": "2026-12-03T08:00:00Z"},
                }
                stopped_1 = dict(running_1, timeInterval={"start": stamp, "end": "2026-12-03T10:00:00Z"})

                with mock.patch.object(clockify, "now_utc", return_value=fixed_now):
                    # 1. v1.3.6: online cmd_stop / cmd_split_running re-read the verified entry by ID and
                    #    stop it with a PUT addressed to that ID only (never the user-scoped PATCH).
                    entry_path = "/workspaces/w1/time-entries/srv-run-1"
                    stopped_split = dict(running_1, timeInterval={"start": stamp, "end": "2026-12-03T09:50:00Z"})
                    for cmd_fn, argv, exp_calls, side_effects in (
                        (
                            clockify.cmd_stop,
                            ["stop", "--expected-id", "srv-run-1"],
                            [("GET", entry_path), ("PUT", entry_path)],
                            [dict(running_1), dict(stopped_1)],
                        ),
                        (
                            clockify.cmd_split_running,
                            ["split-running", "--expected-id", "srv-run-1", "--minutes-ago", "10"],
                            [
                                ("GET", entry_path),
                                ("PUT", entry_path),
                                ("POST", "/workspaces/w1/time-entries"),
                            ],
                            [dict(running_1), dict(stopped_split), {"id": "srv-res", "timeInterval": {"start": "2026-12-03T09:50:00Z"}}],
                        ),
                    ):
                        api = mock.MagicMock()
                        api.credential = "k1"
                        api.auth_source = "api-key"
                        api.good_host = "1.2.3.4"
                        api.call.side_effect = side_effects
                        with mock.patch.object(clockify, "open_client", return_value=(api, ident, "api-key")), \
                             mock.patch.object(clockify, "time_entries", return_value=[running_1]), \
                             mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                            res = cmd_fn(clockify.build_parser().parse_args(argv))
                            self.assertTrue(res["ok"], msg=argv)
                            actual = [(c.args[0], c.args[1]) for c in api.call.call_args_list]
                            self.assertEqual(actual, exp_calls, msg=argv)

                    # cmd_stop returns error when nothing is running on server
                    api_none = mock.MagicMock()
                    api_none.credential = "k1"
                    api_none.auth_source = "api-key"
                    with mock.patch.object(clockify, "open_client", return_value=(api_none, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[]), \
                         mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                        res_none = clockify.cmd_stop(clockify.build_parser().parse_args(["stop"]))
                        self.assertEqual(res_none["error"], "No timer is running")
                        api_none.call.assert_not_called()

                    # 2. Online cmd_start with --expected-id: mismatch -> 409; match -> GET+PUT+POST; none -> POST only
                    api_start_bad = mock.MagicMock()
                    api_start_bad.credential = "k1"
                    api_start_bad.auth_source = "api-key"
                    with mock.patch.object(clockify, "open_client", return_value=(api_start_bad, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[running_2]):
                        with self.assertRaises(clockify.ApiError) as err_start:
                            clockify.cmd_start(clockify.build_parser().parse_args(["start", "--description", "New", "--expected-id", "srv-run-1"]))
                        self.assertEqual(err_start.exception.code, 409)
                        api_start_bad.call.assert_not_called()

                    api_start_ok = mock.MagicMock()
                    api_start_ok.credential = "k1"
                    api_start_ok.auth_source = "api-key"
                    api_start_ok.good_host = "1.2.3.4"
                    api_start_ok.call.side_effect = [
                        dict(running_1),
                        dict(stopped_1),
                        {"id": "srv-new", "timeInterval": {"start": "2026-12-03T10:00:00Z"}},
                    ]
                    with mock.patch.object(clockify, "open_client", return_value=(api_start_ok, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[running_1]), \
                         mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                        res_start_ok = clockify.cmd_start(clockify.build_parser().parse_args(["start", "--description", "New", "--expected-id", "srv-run-1"]))
                        self.assertTrue(res_start_ok["ok"])
                        self.assertEqual(
                            [(c.args[0], c.args[1]) for c in api_start_ok.call.call_args_list],
                            [
                                ("GET", entry_path),
                                ("PUT", entry_path),
                                ("POST", "/workspaces/w1/time-entries"),
                            ],
                        )

                    api_start_idle = mock.MagicMock()
                    api_start_idle.credential = "k1"
                    api_start_idle.auth_source = "api-key"
                    api_start_idle.good_host = "1.2.3.4"
                    api_start_idle.call.return_value = {"id": "srv-new", "timeInterval": {"start": "2026-12-03T10:00:00Z"}}
                    with mock.patch.object(clockify, "open_client", return_value=(api_start_idle, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[]), \
                         mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                        res_start_idle = clockify.cmd_start(clockify.build_parser().parse_args(["start", "--description", "New", "--expected-id", "srv-run-1"]))
                        self.assertTrue(res_start_idle["ok"])
                        self.assertEqual(
                            [(c.args[0], c.args[1]) for c in api_start_idle.call.call_args_list],
                            [("POST", "/workspaces/w1/time-entries")],
                        )

                    # If server has no running timer and POST hits 429, queued op has stopBeforeStart=False
                    clockify.clear_pending()
                    api_start_429 = mock.MagicMock()
                    api_start_429.credential = "k1"
                    api_start_429.auth_source = "api-key"
                    api_start_429.call.side_effect = clockify.ApiError("Free plan limit", 429, retry_after=300)
                    with mock.patch.object(clockify, "open_client", return_value=(api_start_429, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[]):
                        res_q = clockify.cmd_start(clockify.build_parser().parse_args(["start", "--description", "New", "--expected-id", "srv-run-1"]))
                        self.assertTrue(res_q["queued"])
                        ops = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)
                        self.assertFalse(ops[0]["stopBeforeStart"])
                    clockify.clear_pending()

                    # 3. Online cmd_continue_entry with --expected-running-id: mismatch -> 409; match -> GET+GET+PUT+POST; none -> GET+POST
                    api_cont_bad = mock.MagicMock()
                    api_cont_bad.credential = "k1"
                    api_cont_bad.auth_source = "api-key"
                    with mock.patch.object(clockify, "open_client", return_value=(api_cont_bad, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[running_2]):
                        with self.assertRaises(clockify.ApiError) as err_cont:
                            clockify.cmd_continue_entry(clockify.build_parser().parse_args(["continue-entry", "--id", "old-1", "--expected-running-id", "srv-run-1"]))
                        self.assertEqual(err_cont.exception.code, 409)
                        # Source entry is read first so the in-progress read is the last read before the stop write.
                        self.assertTrue(all(c.args[0] == "GET" for c in api_cont_bad.call.call_args_list))

                    api_cont_ok = mock.MagicMock()
                    api_cont_ok.credential = "k1"
                    api_cont_ok.auth_source = "api-key"
                    api_cont_ok.good_host = "1.2.3.4"
                    api_cont_ok.call.side_effect = [
                        old_entry,
                        dict(running_1),
                        dict(stopped_1),
                        {"id": "srv-cont-new", "timeInterval": {"start": "2026-12-03T10:00:00Z"}},
                    ]
                    with mock.patch.object(clockify, "open_client", return_value=(api_cont_ok, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[running_1]), \
                         mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                        res_cont_ok = clockify.cmd_continue_entry(clockify.build_parser().parse_args(["continue-entry", "--id", "old-1", "--expected-running-id", "srv-run-1"]))
                        self.assertTrue(res_cont_ok["ok"])
                        self.assertEqual(
                            [(c.args[0], c.args[1]) for c in api_cont_ok.call.call_args_list],
                            [
                                ("GET", "/workspaces/w1/time-entries/old-1"),
                                ("GET", entry_path),
                                ("PUT", entry_path),
                                ("POST", "/workspaces/w1/time-entries"),
                            ],
                        )

                    api_cont_idle = mock.MagicMock()
                    api_cont_idle.credential = "k1"
                    api_cont_idle.auth_source = "api-key"
                    api_cont_idle.good_host = "1.2.3.4"
                    api_cont_idle.call.side_effect = [
                        old_entry,
                        {"id": "srv-cont-new", "timeInterval": {"start": "2026-12-03T10:00:00Z"}},
                    ]
                    with mock.patch.object(clockify, "open_client", return_value=(api_cont_idle, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[]), \
                         mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                        res_cont_idle = clockify.cmd_continue_entry(clockify.build_parser().parse_args(["continue-entry", "--id", "old-1", "--expected-running-id", "srv-run-1"]))
                        self.assertTrue(res_cont_idle["ok"])
                        self.assertEqual(
                            [(c.args[0], c.args[1]) for c in api_cont_idle.call.call_args_list],
                            [
                                ("GET", "/workspaces/w1/time-entries/old-1"),
                                ("POST", "/workspaces/w1/time-entries"),
                            ],
                        )

    def test_v134_stop_running_preserves_concurrent_edits_and_rejects_already_stopped(self):
        # v1.3.6 form: the entry is re-read by ID immediately before the PUT, so any edit made
        # before that read is carried into the body instead of being overwritten with stale values.
        ident = clockify.Identity("u1", "w1", "Tester")
        stale_entry = {
            "id": "srv-run-1",
            "description": "Stale desc",
            "billable": False,
            "projectId": "p-old",
            "tagIds": ["g-old"],
            "timeInterval": {"start": "2026-12-03T09:00:00Z"},
        }
        fresh_entry = {
            "id": "srv-run-1",
            "description": "Concurrent mobile edit",
            "billable": True,
            "projectId": "p-new",
            "taskId": "t-new",
            "tagIds": ["g-new-1", "g-new-2"],
            "type": "REGULAR",
            "customFieldValues": [{"customFieldId": "cf1", "value": "abc"}],
            "timeInterval": {"start": "2026-12-03T09:05:00Z"},
        }
        end_dt = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
        api = mock.MagicMock()
        api.call.side_effect = [
            dict(fresh_entry),
            dict(fresh_entry, timeInterval={"start": "2026-12-03T09:05:00Z", "end": "2026-12-03T10:00:00Z"}),
        ]
        res = clockify.stop_running(ident, api, end_dt=end_dt, entry=stale_entry, require_running=True, clamp_end=False)
        self.assertEqual(res["description"], "Concurrent mobile edit")
        put_body = api.call.call_args_list[1].kwargs["body"]
        self.assertEqual(put_body["description"], "Concurrent mobile edit")
        self.assertEqual(put_body["projectId"], "p-new")
        self.assertEqual(put_body["start"], "2026-12-03T09:05:00Z")
        self.assertEqual(put_body["end"], "2026-12-03T10:00:00Z")
        self.assertEqual(put_body["customFields"], [{"customFieldId": "cf1", "value": "abc"}])

        # Already stopped concurrently -> 409 when require_running=True, None when False, no write issued
        already_stopped = dict(fresh_entry, timeInterval={"start": "2026-12-03T09:05:00Z", "end": "2026-12-03T09:45:00Z"})
        for require in (True, False):
            api_gone = mock.MagicMock()
            api_gone.call.return_value = already_stopped
            if require:
                with self.assertRaises(clockify.ApiError) as err_stop:
                    clockify.stop_running(ident, api_gone, end_dt=end_dt, entry=stale_entry, require_running=True)
                self.assertEqual(err_stop.exception.code, 409)
            else:
                self.assertIsNone(clockify.stop_running(ident, api_gone, end_dt=end_dt, entry=stale_entry, require_running=False))
            api_gone.call.assert_called_once_with("GET", "/workspaces/w1/time-entries/srv-run-1")

        # Concurrent start moved past explicit stop time with clamp_end=False -> 409 without any write
        moved_start = dict(fresh_entry, timeInterval={"start": "2026-12-03T10:15:00Z"})
        api_moved = mock.MagicMock()
        api_moved.call.return_value = moved_start
        with self.assertRaises(clockify.ApiError) as err_moved:
            clockify.stop_running(ident, api_moved, end_dt=end_dt, entry=stale_entry, require_running=True, clamp_end=False)
        self.assertEqual(err_moved.exception.code, 409)
        api_moved.call.assert_called_once_with("GET", "/workspaces/w1/time-entries/srv-run-1")

    def test_v134_split_and_stop_require_confirmed_stop_and_preserve_concurrent_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                fixed_now = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
                stale_running = {
                    "id": "srv-run-1",
                    "description": "Old task",
                    "billable": False,
                    "projectId": "p1",
                    "tagIds": [],
                    "timeInterval": {"start": "2026-12-03T09:00:00Z"},
                }
                fresh_running = {
                    "id": "srv-run-1",
                    "description": "Updated remotely",
                    "billable": True,
                    "projectId": "p2",
                    "taskId": "t2",
                    "tagIds": ["g2"],
                    "type": "REGULAR",
                    "customFieldValues": [{"customFieldId": "cf1", "value": "val"}],
                    "timeInterval": {"start": "2026-12-03T09:00:00Z"},
                }
                fresh_stopped = dict(
                    fresh_running,
                    timeInterval={"start": "2026-12-03T09:00:00Z", "end": "2026-12-03T09:50:00Z"},
                )

                with mock.patch.object(clockify, "now_utc", return_value=fixed_now):
                    # 1. Online cmd_split_running aborts with 409 and does NOT POST when stop returns 404
                    api_404 = mock.MagicMock()
                    api_404.credential = "k1"
                    api_404.auth_source = "api-key"
                    api_404.call.side_effect = [dict(stale_running), clockify.ApiError("Not found", 404)]
                    with mock.patch.object(clockify, "open_client", return_value=(api_404, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[stale_running]):
                        with self.assertRaises(clockify.ApiError) as err_split_404:
                            clockify.cmd_split_running(clockify.build_parser().parse_args(["split-running", "--minutes-ago", "10"]))
                        self.assertEqual(err_split_404.exception.code, 409)
                        self.assertEqual(
                            [(c.args[0], c.args[1]) for c in api_404.call.call_args_list],
                            [("GET", "/workspaces/w1/time-entries/srv-run-1"), ("PUT", "/workspaces/w1/time-entries/srv-run-1")],
                        )

                    # 2. Online cmd_split_running preserves concurrent edits in successor POST body
                    api_ok = mock.MagicMock()
                    api_ok.credential = "k1"
                    api_ok.auth_source = "api-key"
                    api_ok.good_host = "1.2.3.4"
                    api_ok.call.side_effect = [
                        dict(fresh_running),
                        dict(fresh_stopped),
                        {"id": "srv-run-2", "timeInterval": {"start": "2026-12-03T09:50:00Z"}},
                    ]
                    with mock.patch.object(clockify, "open_client", return_value=(api_ok, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[stale_running]), \
                         mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
                        res_ok = clockify.cmd_split_running(clockify.build_parser().parse_args(["split-running", "--minutes-ago", "10"]))
                        self.assertTrue(res_ok["ok"])
                        post_call = api_ok.call.call_args_list[2]
                        self.assertEqual(post_call.args[0], "POST")
                        self.assertEqual(
                            post_call.kwargs["body"],
                            {
                                "start": "2026-12-03T09:50:00Z",
                                "description": "Updated remotely",
                                "billable": True,
                                "projectId": "p2",
                                "taskId": "t2",
                                "tagIds": ["g2"],
                                "type": "REGULAR",
                                "customFields": [{"customFieldId": "cf1", "value": "val"}],
                            },
                        )

                    # 3. Queued split-running aborts with 409 (conflict) on 404 stop, does NOT convert to start or POST
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                        "opId": "q-split-404",
                        "kind": "split-running",
                        "targetEntryId": "srv-run-1",
                        "splitAt": "2026-12-03T09:50:00Z",
                        "newLocalId": "local:s2",
                        "queuedAt": "2026-12-03T09:50:00Z",
                    })
                    api_q_404 = mock.MagicMock()
                    api_q_404.credential = "k1"
                    api_q_404.auth_source = "api-key"
                    api_q_404.call.side_effect = clockify.ApiError("Not found", 404)
                    with mock.patch.object(clockify, "time_entries", return_value=[stale_running]):
                        res_q_404 = clockify.flush_pending(clockify.load_config(), api_q_404, ident, "api-key")
                    self.assertTrue(res_q_404["conflict"])
                    self.assertEqual(res_q_404["remaining"], 1)
                    # Entry read (404) then the already-applied check; never a write.
                    self.assertEqual(
                        [(c.args[0], c.args[1]) for c in api_q_404.call.call_args_list],
                        [("GET", "/workspaces/w1/time-entries/srv-run-1"), ("GET", "/workspaces/w1/time-entries/srv-run-1")],
                    )
                    saved_q = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)
                    self.assertEqual(saved_q[0]["kind"], "split-running")

                    # 4. Queued split-running preserves concurrent edits in successor POST body
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                        "opId": "q-split-ok",
                        "kind": "split-running",
                        "targetEntryId": "srv-run-1",
                        "splitAt": "2026-12-03T09:50:00Z",
                        "newLocalId": "local:s3",
                        "queuedAt": "2026-12-03T09:50:00Z",
                    })
                    api_q_ok = mock.MagicMock()
                    api_q_ok.credential = "k1"
                    api_q_ok.auth_source = "api-key"
                    api_q_ok.call.side_effect = [
                        dict(fresh_running),
                        dict(fresh_stopped),
                        {"id": "srv-run-3"},
                    ]
                    with mock.patch.object(clockify, "time_entries", return_value=[stale_running]):
                        res_q_ok = clockify.flush_pending(clockify.load_config(), api_q_ok, ident, "api-key")
                    self.assertEqual(res_q_ok["synced"], 1)
                    self.assertEqual(res_q_ok["remaining"], 0)
                    q_post_call = api_q_ok.call.call_args_list[2]
                    self.assertEqual(q_post_call.args[0], "POST")
                    self.assertEqual(q_post_call.kwargs["body"]["description"], "Updated remotely")
                    self.assertEqual(q_post_call.kwargs["body"]["customFields"], [{"customFieldId": "cf1", "value": "val"}])
                    self.assertEqual(q_post_call.kwargs["body"]["type"], "REGULAR")

                    # 5. Online cmd_stop and queued stop raise 409 when stop returns None (404)
                    api_stop_404 = mock.MagicMock()
                    api_stop_404.credential = "k1"
                    api_stop_404.auth_source = "api-key"
                    api_stop_404.call.side_effect = clockify.ApiError("Not found", 404)
                    with mock.patch.object(clockify, "open_client", return_value=(api_stop_404, ident, "api-key")), \
                         mock.patch.object(clockify, "time_entries", return_value=[stale_running]):
                        with self.assertRaises(clockify.ApiError) as err_stop_404:
                            clockify.cmd_stop(clockify.build_parser().parse_args(["stop"]))
                        self.assertEqual(err_stop_404.exception.code, 409)

                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                        "opId": "q-stop-404",
                        "kind": "stop",
                        "targetEntryId": "srv-run-1",
                        "end": "2026-12-03T10:00:00Z",
                        "queuedAt": "2026-12-03T10:00:00Z",
                    })
                    with mock.patch.object(clockify, "time_entries", return_value=[stale_running]):
                        res_q_stop_404 = clockify.flush_pending(clockify.load_config(), api_stop_404, ident, "api-key")
                    self.assertTrue(res_q_stop_404["conflict"])

    def test_v134_api_call_never_retries_post_after_request_attempted(self):
        addr1 = (2, ("1.1.1.1", 443))
        addr2 = (2, ("2.2.2.2", 443))

        def _make_response(status, payload):
            resp = mock.MagicMock()
            resp.status = status
            resp.read.return_value = json.dumps(payload).encode("utf-8")
            resp.getheader.return_value = None
            return resp

        # 1. Reused connection RemoteDisconnected on POST -> NEVER retries, raises ambiguous=True
        api_reused = clockify.Api("k1", addresses=[addr1, addr2])
        reused_conn = mock.MagicMock()
        reused_conn.request.side_effect = http.client.RemoteDisconnected("closed")
        api_reused.connection = reused_conn
        api_reused.address = addr1
        with mock.patch.object(api_reused, "_open") as mock_open:
            with self.assertRaises(clockify.ApiError) as err_reused:
                api_reused.call("POST", "/workspaces/w1/time-entries", body={"start": "2026-12-03T10:00:00Z"})
            self.assertTrue(err_reused.exception.ambiguous)
            self.assertEqual(err_reused.exception.code, 0)
            mock_open.assert_not_called()
            reused_conn.request.assert_called_once()
            reused_conn.close.assert_called_once()

        # 2. TimeoutError during getresponse on POST -> NEVER retries, raises ambiguous=True
        api_timeout = clockify.Api("k1", addresses=[addr1, addr2])
        conn_to = mock.MagicMock()
        conn_to.getresponse.side_effect = TimeoutError("timed out")
        with mock.patch.object(api_timeout, "_open", return_value=conn_to) as mock_open_to:
            with self.assertRaises(clockify.ApiError) as err_to:
                api_timeout.call("POST", "/workspaces/w1/time-entries", body={"start": "2026-12-03T10:00:00Z"})
            self.assertTrue(err_to.exception.ambiguous)
            mock_open_to.assert_called_once()
            conn_to.request.assert_called_once()

        # 3. 502/503/504 on POST -> ambiguous=True; 429 on POST -> ambiguous=False
        for status, exp_ambig in ((500, True), (502, True), (503, True), (504, True), (524, True), (429, False), (400, False)):
            api_http = clockify.Api("k1", addresses=[addr1])
            conn_http = mock.MagicMock()
            conn_http.getresponse.return_value = _make_response(status, {"message": "err"})
            with mock.patch.object(api_http, "_open", return_value=conn_http), \
                 mock.patch.object(clockify, "record_workspace_request"):
                with self.assertRaises(clockify.ApiError) as err_http:
                    api_http.call("POST", "/workspaces/w1/time-entries", body={"start": "2026-12-03T10:00:00Z"})
                self.assertEqual(err_http.exception.code, status)
                self.assertEqual(err_http.exception.ambiguous, exp_ambig, msg=f"status={status}")

        # 4. Pre-connect _open() failure on POST DOES fail over to second candidate and succeeds
        api_open_fail = clockify.Api("k1", addresses=[addr1, addr2])
        conn_ok = mock.MagicMock()
        conn_ok.getresponse.return_value = _make_response(201, {"id": "created-1"})
        with mock.patch.object(api_open_fail, "_open", side_effect=[OSError("connect refused"), conn_ok]) as mock_open2, \
             mock.patch.object(clockify, "record_workspace_request"):
            res_post = api_open_fail.call("POST", "/workspaces/w1/time-entries", body={"start": "2026-12-03T10:00:00Z"})
        self.assertEqual(res_post["id"], "created-1")
        self.assertEqual(mock_open2.call_count, 2)

        # 5. Reused connection RemoteDisconnected on GET (a read) DOES retry and succeed
        for method in ("GET",):
            api_idem = clockify.Api("k1", addresses=[addr1])
            stale_conn = mock.MagicMock()
            stale_conn.request.side_effect = http.client.RemoteDisconnected("stale")
            fresh_conn = mock.MagicMock()
            fresh_conn.getresponse.return_value = _make_response(200, {"ok": True})
            api_idem.connection = stale_conn
            api_idem.address = addr1
            with mock.patch.object(api_idem, "_open", return_value=fresh_conn) as mock_open_idem, \
                 mock.patch.object(clockify, "record_workspace_request"):
                res_idem = api_idem.call(method, "/workspaces/w1/time-entries/e1")
            self.assertEqual(res_idem, {"ok": True}, msg=method)
            mock_open_idem.assert_called_once()

        # 6. v1.3.7: PUT/DELETE/PATCH writes are never re-sent once the request may have been sent
        for method in ("PUT", "DELETE", "PATCH"):
            api_w = clockify.Api("k1", addresses=[addr1, addr2])
            stale_w = mock.MagicMock()
            stale_w.request.side_effect = http.client.RemoteDisconnected("stale")
            api_w.connection = stale_w
            api_w.address = addr1
            with mock.patch.object(api_w, "_open") as mock_open_w:
                with self.assertRaises(clockify.ApiError) as err_w:
                    api_w.call(method, "/workspaces/w1/time-entries/e1", body={"description": "x"})
            self.assertTrue(err_w.exception.ambiguous, msg=method)
            mock_open_w.assert_not_called()
            stale_w.request.assert_called_once()
            # A timeout after sending: one request only, no failover to the second address.
            api_t = clockify.Api("k1", addresses=[addr1, addr2])
            conn_t = mock.MagicMock()
            conn_t.getresponse.side_effect = TimeoutError("timed out")
            with mock.patch.object(api_t, "_open", return_value=conn_t) as mock_open_t:
                with self.assertRaises(clockify.ApiError) as err_t:
                    api_t.call(method, "/workspaces/w1/time-entries/e1", body={"description": "x"})
            self.assertTrue(err_t.exception.ambiguous, msg=method)
            mock_open_t.assert_called_once()
            conn_t.request.assert_called_once()
            # 502 after sending a write is ambiguous too.
            api_g = clockify.Api("k1", addresses=[addr1])
            conn_g = mock.MagicMock()
            conn_g.getresponse.return_value = _make_response(502, {"message": "bad gateway"})
            with mock.patch.object(api_g, "_open", return_value=conn_g), \
                 mock.patch.object(clockify, "record_workspace_request"):
                with self.assertRaises(clockify.ApiError) as err_g:
                    api_g.call(method, "/workspaces/w1/time-entries/e1", body={"description": "x"})
            self.assertTrue(err_g.exception.ambiguous, msg=method)
        # Pre-connect failure on a write still fails over (nothing was sent).
        api_pc = clockify.Api("k1", addresses=[addr1, addr2])
        conn_pc = mock.MagicMock()
        conn_pc.getresponse.return_value = _make_response(200, {"id": "e1"})
        with mock.patch.object(api_pc, "_open", side_effect=[OSError("connect refused"), conn_pc]) as mock_open_pc, \
             mock.patch.object(clockify, "record_workspace_request"):
            self.assertEqual(api_pc.call("PUT", "/workspaces/w1/time-entries/e1", body={})["id"], "e1")
        self.assertEqual(mock_open_pc.call_count, 2)

    def test_v134_flush_pending_reconciles_ambiguous_creates(self):
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp)
            cfg_file = xdg / "omarchy" / "clockify.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg), "CLOCKIFY_API_KEY": ""}, clear=False):
                ident = clockify.Identity("u1", "w1", "Tester")
                fp = clockify._credential_fingerprint("k1", "api-key")
                start_iso = "2026-12-03T10:00:00Z"
                end_iso = "2026-12-03T11:00:00Z"

                start_body = {
                    "start": start_iso,
                    "description": "Focus block",
                    "billable": True,
                    "projectId": "p1",
                    "taskId": "t1",
                    "tagIds": ["g1", "g2"],
                }
                manual_body = dict(start_body, end=end_iso, description="Manual block")

                # Case A: start / add-manual / split-running ambiguous POST -> createAmbiguous persisted;
                # reconciliation finds entry on next flush -> completes WITHOUT second POST!
                op_cases = [
                    ("start", {"opId": "op-st", "kind": "start", "localId": "local:1", "stopBeforeStart": False, "body": start_body, "queuedAt": start_iso}, start_body),
                    ("add-manual", {"opId": "op-man", "kind": "add-manual", "localId": "local:2", "body": manual_body, "queuedAt": end_iso}, manual_body),
                    ("split-running", {"opId": "op-spl", "kind": "split-running", "targetEntryId": "srv-run-1", "splitAt": start_iso, "newLocalId": "local:3", "queuedAt": start_iso}, None),
                ]
                for label, op, body_hint in op_cases:
                    clockify.clear_pending()
                    clockify.enqueue_pending_op(clockify.load_config(), ident, fp, op)
                    api1 = mock.MagicMock()
                    api1.credential = "k1"
                    api1.auth_source = "api-key"
                    if label == "split-running":
                        srv_base = {
                            "id": "srv-run-1",
                            "description": "Split base",
                            "billable": True,
                            "projectId": "p1",
                            "taskId": "t1",
                            "tagIds": ["g2", "g1"],
                            "timeInterval": {"start": "2026-12-03T09:00:00Z"},
                        }
                        srv_stopped = dict(srv_base, timeInterval={"start": "2026-12-03T09:00:00Z", "end": start_iso})
                        api1.call.side_effect = [
                            [srv_base],          # in-progress read binding the queued split
                            dict(srv_base),      # v1.3.6: GET the entry immediately before the stop PUT
                            dict(srv_stopped),   # entry-addressed stop PUT
                            [],                  # pre-POST snapshot: in-progress
                            [],                  # pre-POST snapshot: window
                            clockify.ApiError("Timeout after POST", 0, ambiguous=True),
                        ]
                        expected_body = dict(start_body, description="Split base", tagIds=["g2", "g1"])
                    else:
                        def _snapshot_then_504(method, path, body=None, params=None, no_resend=False):
                            if method == "GET":
                                return []  # pre-POST snapshot: nothing matching exists yet
                            raise clockify.ApiError("Gateway timeout", 504, ambiguous=True)

                        api1.call.side_effect = _snapshot_then_504
                        expected_body = body_hint

                    res1 = clockify.flush_pending(clockify.load_config(), api1, ident, "api-key")
                    self.assertEqual(res1["remaining"], 1, msg=label)
                    saved = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)
                    self.assertTrue(saved[0].get("createAmbiguous"), msg=label)
                    self.assertEqual(saved[0]["kind"], "add-manual" if label == "add-manual" else "start", msg=label)

                    # If reconciliation fails (429 / network), keep createAmbiguous=True and do NOT POST
                    api_rec_err = mock.MagicMock()
                    api_rec_err.credential = "k1"
                    api_rec_err.auth_source = "api-key"
                    api_rec_err.call.side_effect = clockify.ApiError("429 during reconcile", 429)
                    res_rec_err = clockify.flush_pending(clockify.load_config(), api_rec_err, ident, "api-key")
                    self.assertEqual(res_rec_err["remaining"], 1, msg=label)
                    self.assertTrue(res_rec_err["rateLimited"], msg=label)
                    self.assertFalse(any(c.args[0] == "POST" for c in api_rec_err.call.call_args_list), msg=label)
                    saved_after_err = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)
                    self.assertTrue(saved_after_err[0].get("createAmbiguous"), msg=label)

                    # v1.3.7: a new matching entry is only a candidate. It is listed in a conflict
                    # (never adopted automatically); the op completes WITHOUT a POST only after the
                    # user confirms "this is my entry".
                    server_created = {
                        "id": "srv-created-" + label,
                        "description": expected_body["description"],
                        "billable": expected_body["billable"],
                        "projectId": expected_body["projectId"],
                        "taskId": expected_body["taskId"],
                        "tagIds": list(reversed(expected_body["tagIds"])),
                        "timeInterval": {
                            "start": expected_body["start"],
                            **({"end": expected_body["end"]} if expected_body.get("end") else {}),
                        },
                    }
                    api_found = mock.MagicMock()
                    api_found.credential = "k1"
                    api_found.auth_source = "api-key"
                    api_found.call.side_effect = lambda method, path, body=None, params=None, no_resend=False: (
                        dict(server_created) if path.endswith("/time-entries/" + server_created["id"]) else [server_created]
                    )
                    res_found = clockify.flush_pending(clockify.load_config(), api_found, ident, "api-key")
                    self.assertTrue(res_found["conflict"], msg=label)
                    self.assertEqual(res_found["synced"], 0, msg=label)
                    self.assertEqual(res_found["remaining"], 1, msg=label)
                    listed = clockify.load_pending("w1", user_id="u1", auth_fingerprint=fp)[0]
                    self.assertEqual([c["id"] for c in listed.get("createCandidates") or []], [server_created["id"]], msg=label)
                    res_adopt = answer_conflict(api_found, ident, adopt_entry_id=server_created["id"]
                    )
                    self.assertEqual(res_adopt["synced"], 1, msg=label)
                    self.assertEqual(res_adopt["remaining"], 0, msg=label)
                    self.assertFalse(any(c.args[0] == "POST" for c in api_found.call.call_args_list), msg=label)

                # Case B (v1.3.6): no new matching entry -> surfaced as a conflict, never re-POSTed
                # automatically; only an explicit user retry re-sends it (with a fresh snapshot).
                clockify.clear_pending()
                clockify.enqueue_pending_op(clockify.load_config(), ident, fp, {
                    "opId": "op-absent",
                    "kind": "add-manual",
                    "localId": "local:absent",
                    "body": manual_body,
                    "createAmbiguous": True,
                    "queuedAt": end_iso,
                })
                api_absent = mock.MagicMock()
                api_absent.credential = "k1"
                api_absent.auth_source = "api-key"
                api_absent.call.side_effect = lambda method, path, body=None, params=None, no_resend=False: (
                    [] if method == "GET" else {"id": "srv-new-manual"}
                )
                res_absent = clockify.flush_pending(clockify.load_config(), api_absent, ident, "api-key")
                self.assertTrue(res_absent["conflict"])
                self.assertEqual(res_absent["remaining"], 1)
                self.assertIn("Retry Sync", res_absent["error"])
                self.assertFalse(any(c.args[0] == "POST" for c in api_absent.call.call_args_list))
                api_absent.call.reset_mock()
                res_retry = answer_conflict(api_absent, ident, user_retry=True)
                self.assertEqual(res_retry["synced"], 1)
                self.assertEqual(res_retry["remaining"], 0)
                self.assertEqual(
                    [(c.args[0], c.args[1]) for c in api_absent.call.call_args_list],
                    [
                        ("GET", "/workspaces/w1/user/u1/time-entries"),
                        ("GET", "/workspaces/w1/user/u1/time-entries"),
                        ("POST", "/workspaces/w1/time-entries"),
                    ],
                )


def answer_conflict(api, ident, **kw):
    """The user's answer to the conflict currently shown, bound to its op and token (v1.3.8)."""
    fp = clockify._credential_fingerprint(api.credential, "api-key")
    op = clockify._conflict_op(clockify.load_pending(ident.workspace_id, user_id=ident.user_id, auth_fingerprint=fp))
    return clockify.flush_pending(
        clockify.load_config(), api, ident, "api-key",
        expected_op=str((op or {}).get("opId") or ""), conflict_token_arg=clockify.conflict_token(op), **kw
    )


class FakeClockify:
    """Minimal in-memory Clockify for v1.3.5 race tests (no network)."""

    def __init__(self, entries=None):
        self.entries = {e["id"]: json.loads(json.dumps(e)) for e in (entries or [])}
        self.calls = []
        self.credential = "k1"
        self.auth_source = "api-key"
        self.good_host = "1.2.3.4"
        self.hooks = {}
        self.workspaces = [{"id": w, "name": w.upper()} for w in ("w1", "w2", "w5")]
        self._n = 0

    def running(self):
        return [e for e in self.entries.values() if not (e.get("timeInterval") or {}).get("end")]

    def call(self, method, path, body=None, params=None, no_resend=False):
        self.calls.append((method, path, json.loads(json.dumps(body)) if body is not None else None))
        hook = self.hooks.get(method)
        if hook is not None:
            res = hook(method, path, body, params)
            if res is not None:
                return res
        if method == "GET" and path == "/workspaces":
            return json.loads(json.dumps(self.workspaces))
        if method == "GET" and path.endswith("/user/u1/time-entries"):
            if (params or {}).get("in-progress") == "true":
                return [json.loads(json.dumps(e)) for e in self.running()]
            return [json.loads(json.dumps(e)) for e in self.entries.values()]
        if method == "GET" and "/time-entries/" in path:
            eid = path.rsplit("/", 1)[1]
            if eid not in self.entries:
                raise clockify.ApiError("Not found", 404)
            return json.loads(json.dumps(self.entries[eid]))
        if method == "POST" and path.endswith("/time-entries"):
            self._n += 1
            eid = "srv-new-%d" % self._n
            entry = {k: v for k, v in (body or {}).items() if k not in ("start", "end")}
            entry["id"] = eid
            entry["timeInterval"] = {"start": body.get("start"), "end": body.get("end")}
            self.entries[eid] = entry
            return json.loads(json.dumps(entry))
        if method == "PATCH" and path.endswith("/user/u1/time-entries"):
            run = self.running()
            if not run:
                raise clockify.ApiError("No running timer", 404)
            run[0]["timeInterval"]["end"] = body["end"]
            return json.loads(json.dumps(run[0]))
        if method == "PUT" and "/time-entries/" in path:
            eid = path.rsplit("/", 1)[1]
            if eid not in self.entries:
                raise clockify.ApiError("Not found", 404)
            entry = {k: v for k, v in (body or {}).items() if k not in ("start", "end")}
            entry["id"] = eid
            entry["timeInterval"] = {"start": body.get("start"), "end": body.get("end")}
            self.entries[eid] = entry
            return json.loads(json.dumps(entry))
        if method == "DELETE" and "/time-entries/" in path:
            eid = path.rsplit("/", 1)[1]
            if eid not in self.entries:
                raise clockify.ApiError("Not found", 404)
            del self.entries[eid]
            return None
        raise AssertionError("unexpected call %s %s" % (method, path))

    def writes(self, method=None):
        return [c for c in self.calls if c[0] != "GET" and (method is None or c[0] == method)]


def discard_queue_args():
    """The user's confirmation that switching may delete the unsent queue as it is now (or as an
    interrupted transition archived it)."""
    path = clockify.pending_path()
    if not path.exists():
        path = clockify._archive_path(path)
    return ["--discard-queue", clockify._queue_token_of(path.read_bytes())] if path.exists() else []


class V135RaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        xdg = Path(self._tmp.name)
        cfg_file = xdg / "omarchy" / "clockify.json"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text(json.dumps({"apiKey": "k1", "workspaceId": "w1"}), encoding="utf-8")
        (xdg / "run").mkdir()
        self._env = mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": str(xdg), "XDG_RUNTIME_DIR": str(xdg / "run"), "CLOCKIFY_API_KEY": ""}, clear=False
        )
        self._env.start()
        self.ident = clockify.Identity("u1", "w1", "Tester")
        self.fp = clockify._credential_fingerprint("k1", "api-key")
        self.now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
        self._now = mock.patch.object(clockify, "now_utc", return_value=self.now)
        self._now.start()

    def tearDown(self):
        self._now.stop()
        self._env.stop()
        self._tmp.cleanup()

    def _seed_cache(self, running=None, recent=None):
        clockify.save_cache({
            "configured": True, "userId": "u1", "userName": "Tester", "workspaceId": "w1", "workspaceName": "Main",
            "projects": [{"id": "p1", "name": "Alpha", "tasks": []}, {"id": "p2", "name": "Beta", "tasks": []}],
            "tags": [], "clients": [], "workspaces": [{"id": "w1", "name": "Main"}],
            "running": running, "recentEntries": recent or [],
            "loadedStartDate": "2026-12-01", "loadedEndDate": "2026-12-04", "fullLoaded": True,
        })

    def _view(self, raw):
        return clockify.entry_view(raw, {"p1": {"id": "p1"}, "p2": {"id": "p2"}})

    def _run(self, api, argv):
        fn = {
            "discard": clockify.cmd_discard, "stop": clockify.cmd_stop, "start": clockify.cmd_start,
            "add-manual": clockify.cmd_add_manual, "update-entry": clockify.cmd_update_entry,
            "update-running": clockify.cmd_update_running, "split-running": clockify.cmd_split_running,
            "continue-entry": clockify.cmd_continue_entry, "duplicate-entry": clockify.cmd_duplicate_entry,
            "delete-entry": clockify.cmd_delete_entry,
        }[argv[0]]
        with mock.patch.object(clockify, "open_client", return_value=(api, self.ident, "api-key")), \
             mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
            return fn(clockify.build_parser().parse_args(argv))

    def _pending(self):
        return clockify.load_pending("w1", user_id="u1", auth_fingerprint=self.fp)

    def _flush(self, api):
        return clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key")

    def _confirm_listed_candidate(self, api, expected_id):
        """v1.3.7: an unconfirmed create is never adopted automatically. The flush lists the match
        as a candidate (conflict, no write); the user then confirms it and the queue continues."""
        res = self._flush(api)
        self.assertTrue(res["conflict"], msg=res)
        self.assertEqual(res["synced"], 0)
        self.assertEqual(api.writes(), [])
        head = self._pending()[0]
        self.assertTrue(head["createUnresolved"])
        self.assertEqual([c["id"] for c in head["createCandidates"]], [expected_id])
        return answer_conflict(api, self.ident, adopt_entry_id=expected_id)

    # ---- Finding 1: confirmation bound to the displayed entry ID -------------------------------

    def test_armed_discard_with_replaced_timer_is_refused_without_delete(self):
        run_a = {"id": "srv-A", "description": "Armed", "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
        run_b = {"id": "srv-B", "description": "Replacement", "timeInterval": {"start": "2026-12-04T11:59:00Z"}}
        self._seed_cache(running=self._view(run_b))
        api = FakeClockify([run_b])
        with self.assertRaises(clockify.ApiError) as ctx:
            self._run(api, ["discard", "--expected-id", "srv-A"])
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(api.writes(), [])
        self.assertIn("srv-B", api.entries)

    def test_armed_discard_of_local_timer_never_hits_other_timer(self):
        # Armed on queued local timer; it has since synced/changed, server timer srv-B is running.
        run_b = {"id": "srv-B", "description": "Other", "timeInterval": {"start": "2026-12-04T11:00:00Z"}}
        self._seed_cache(running=self._view(run_b))
        api = FakeClockify([run_b])
        with self.assertRaises(clockify.ApiError) as ctx:
            self._run(api, ["discard", "--expected-id", "local:gone"])
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(api.calls, [])
        # Armed on local:A, but the overlay's local timer is now local:B -> refused, queue untouched.
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "s-b", "kind": "start", "localId": "local:B", "stopBeforeStart": False,
            "body": {"start": "2026-12-04T11:30:00Z", "description": "Local B"}, "queuedAt": "2026-12-04T11:30:00Z",
        })
        before = self._pending()
        with self.assertRaises(clockify.ApiError) as ctx2:
            self._run(api, ["discard", "--expected-id", "local:A"])
        self.assertEqual(ctx2.exception.code, 409)
        self.assertEqual(self._pending(), before)
        # Matching local ID still works (local discard drops the queued start).
        res = self._run(api, ["discard", "--expected-id", "local:B"])
        self.assertTrue(res["ok"])
        self.assertEqual(self._pending(), [])

    def test_stop_update_split_refuse_stale_local_expected_id(self):
        run_b = {"id": "srv-B", "description": "Other", "timeInterval": {"start": "2026-12-04T11:00:00Z"}}
        self._seed_cache(running=self._view(run_b))
        for argv in (
            ["stop", "--expected-id", "local:gone"],
            ["split-running", "--expected-id", "local:gone"],
            ["update-running", "--description", "x", "--expected-id", "local:gone"],
            ["start", "--description", "y", "--expected-id", "local:gone"],
        ):
            api = FakeClockify([run_b])
            with self.assertRaises(clockify.ApiError, msg=argv) as ctx:
                self._run(api, argv)
            self.assertEqual(ctx.exception.code, 409, msg=argv)
            self.assertEqual(api.writes(), [], msg=argv)

    def test_qml_binds_discard_confirm_and_live_edit_to_displayed_id(self):
        panel = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        service = (PLUGIN_DIR / "Service.qml").read_text(encoding="utf-8")
        self.assertIn('property string confirmDiscardId: ""', panel)
        self.assertIn("root.confirmDiscardId = shownId", panel)
        self.assertIn("clockify.discard(armedId)", panel)
        self.assertIn('if (root.confirmDiscardId !== "" && root.confirmDiscardId !== rid) root.confirmDiscardId = ""', panel)
        self.assertIn("editRunningId = String(r.id || \"\")", panel)
        self.assertIn("root.editRunningId !== rid", panel)
        self.assertRegex(panel, r"explicitStart,\s*editRunningId\s*\)")
        self.assertIn("clockify.stopAt(clockify.timeStepMinutes, \"\", boundId)", panel)
        self.assertNotRegex(panel, r"root\.confirmDiscard\s*=\s*(true|false)")
        self.assertIn("function discard(boundId)", service)
        self.assertIn("function stopAt(minutesAgo, atTime, boundId)", service)
        self.assertIn("startTime, boundId)", service)
        self.assertIn("function _boundRunningId(boundId)", service)

    # ---- Finding 2: stop writes only `end`; edits never overwrite concurrent server changes -------

    def test_stop_rereads_entry_and_never_writes_another_entry(self):
        run = {"id": "srv-A", "description": "Mine", "projectId": "p1", "tagIds": ["g1"], "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
        self._seed_cache(running=self._view(run))
        api = FakeClockify([run])
        orig_te = clockify.time_entries

        def _te_then_edit(ident, a, params, hydrated=True):
            res = orig_te(ident, a, params, hydrated)
            # Concurrent edit on another client lands after the in-progress read; the stop re-reads
            # the entry by ID right before its PUT, so the edit is carried, not overwritten.
            api.entries["srv-A"]["description"] = "Edited on web"
            api.entries["srv-A"]["tagIds"] = ["g2"]
            return res

        with mock.patch.object(clockify, "time_entries", side_effect=_te_then_edit):
            res = self._run(api, ["stop", "--expected-id", "srv-A"])
        self.assertTrue(res["ok"])
        self.assertEqual([(c[0], c[1]) for c in api.writes()], [("PUT", "/workspaces/w1/time-entries/srv-A")])
        self.assertEqual(api.entries["srv-A"]["description"], "Edited on web")
        self.assertEqual(api.entries["srv-A"]["tagIds"], ["g2"])
        self.assertEqual(api.entries["srv-A"]["timeInterval"]["end"], "2026-12-04T12:00:00Z")

    def test_stop_when_timer_replaced_touches_nothing_and_reports_conflict(self):
        run_a = {"id": "srv-A", "description": "Mine", "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
        run_b = {"id": "srv-B", "description": "Phone", "projectId": "p2", "timeInterval": {"start": "2026-12-04T11:59:30Z"}}
        self._seed_cache(running=self._view(run_a))
        api = FakeClockify([run_a])
        orig_te = clockify.time_entries

        def _te_then_replace(ident, a, params, hydrated=True):
            res = orig_te(ident, a, params, hydrated)
            api.entries["srv-A"]["timeInterval"]["end"] = "2026-12-04T11:59:30Z"
            api.entries["srv-B"] = json.loads(json.dumps(run_b))
            return res

        with mock.patch.object(clockify, "time_entries", side_effect=_te_then_replace):
            with self.assertRaises(clockify.ApiError) as ctx:
                self._run(api, ["stop", "--expected-id", "srv-A"])
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(api.writes(), [])  # no PATCH, no restore, nothing written anywhere
        self.assertIsNone(api.entries["srv-B"]["timeInterval"].get("end"))
        self.assertEqual(api.entries["srv-A"]["timeInterval"]["end"], "2026-12-04T11:59:30Z")

    def test_online_update_entry_merges_only_changed_fields(self):
        entry = {"id": "e1", "description": "Old", "projectId": "p1", "billable": False, "tagIds": [],
                 "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}
        self._seed_cache(recent=[self._view(entry)])
        api = FakeClockify([entry])
        api.entries["e1"]["description"] = "Renamed on web"  # concurrent edit after the panel loaded
        start_l = self._view(entry)["startLocal"]
        end_l = self._view(entry)["endLocal"]
        date_iso = self._view(entry)["dateIso"]
        # User changes only the project; description arg is the stale one the panel showed.
        res = self._run(api, ["update-entry", "--id", "e1", "--description", "Old", "--project", "p2", "--task", "",
                              "--tags", "", "--no-billable", "--date", date_iso, "--start", start_l, "--end", end_l])
        self.assertTrue(res["ok"])
        self.assertEqual(api.entries["e1"]["description"], "Renamed on web")
        self.assertEqual(api.entries["e1"]["projectId"], "p2")
        # User also changed the description that the server changed -> 409, no PUT.
        api.calls.clear()
        api.entries["e1"]["description"] = "Renamed again"
        with self.assertRaises(clockify.ApiError) as ctx:
            self._run(api, ["update-entry", "--id", "e1", "--description", "Mine", "--project", "p2", "--task", "",
                            "--tags", "", "--no-billable", "--date", date_iso, "--start", start_l, "--end", end_l])
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(api.writes(), [])

    def test_online_update_running_merges_and_skips_noop_write(self):
        run = {"id": "srv-A", "description": "Mine", "projectId": "p1", "billable": False, "tagIds": [],
               "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
        self._seed_cache(running=self._view(run))
        api = FakeClockify([run])
        api.entries["srv-A"]["description"] = "Edited on phone"
        res = self._run(api, ["update-running", "--description", "Mine", "--project", "p1", "--task", "",
                              "--tags", "g7", "--no-billable", "--expected-id", "srv-A"])
        self.assertTrue(res["ok"])
        self.assertEqual(api.entries["srv-A"]["description"], "Edited on phone")
        self.assertEqual(api.entries["srv-A"]["tagIds"], ["g7"])
        self.assertIsNone(api.entries["srv-A"]["timeInterval"]["end"])
        # Re-saving exactly what the panel shows issues no write at all.
        self._seed_cache(running=self._view(api.entries["srv-A"]))
        api.calls.clear()
        self._run(api, ["update-running", "--description", "Edited on phone", "--project", "p1", "--task", "",
                        "--tags", "g7", "--no-billable", "--expected-id", "srv-A"])
        self.assertEqual(api.writes(), [])

    def test_queued_update_entry_replay_is_three_way(self):
        entry = {"id": "e1", "description": "Old", "projectId": "p1", "billable": False, "tagIds": [],
                 "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}
        self._seed_cache(recent=[self._view(entry)])
        api_429 = mock.MagicMock()
        api_429.credential, api_429.auth_source = "k1", "api-key"
        api_429.call.side_effect = clockify.ApiError("quota", 429)
        res = self._run(api_429, ["update-entry", "--id", "e1", "--project", "p2"])
        self.assertTrue(res["queued"])
        op = self._pending()[0]
        self.assertEqual(op["changes"], {"projectId": "p2", "taskId": ""})
        self.assertEqual(op["base"], {"projectId": "p1", "taskId": ""})
        # Hours later the server has a different description: merged, not overwritten.
        api = FakeClockify([dict(entry, description="Renamed on web")])
        self.assertEqual(self._flush(api)["remaining"], 0)
        self.assertEqual(api.entries["e1"]["description"], "Renamed on web")
        self.assertEqual(api.entries["e1"]["projectId"], "p2")
        # Same field changed on the server -> conflict, no PUT.
        self._run(api_429, ["update-entry", "--id", "e1", "--project", "p2"])
        api2 = FakeClockify([dict(entry, projectId="p3")])
        res2 = self._flush(api2)
        self.assertTrue(res2["conflict"])
        self.assertEqual(api2.writes(), [])

    def test_queued_delete_refuses_if_entry_changed_since_seen(self):
        entry = {"id": "e1", "description": "Old", "projectId": "p1", "billable": False, "tagIds": [],
                 "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}
        self._seed_cache(recent=[self._view(entry)])
        api_429 = mock.MagicMock()
        api_429.credential, api_429.auth_source = "k1", "api-key"
        api_429.call.side_effect = clockify.ApiError("quota", 429)
        self._run(api_429, ["delete-entry", "--id", "e1"])
        api = FakeClockify([dict(entry, description="Edited after you deleted")])
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertEqual(api.writes(), [])
        api_same = FakeClockify([entry])
        self.assertEqual(self._flush(api_same)["remaining"], 0)
        self.assertNotIn("e1", api_same.entries)

    # ---- Finding 3: durable create checkpoint before every POST -----------------------------------

    def test_online_create_checkpoint_is_durable_before_post_and_cleared_after(self):
        self._seed_cache()
        api = FakeClockify()
        seen = {}

        def _post_hook(method, path, body, params):
            if path.endswith("/time-entries"):
                seen["ops"] = self._pending()
            return None

        api.hooks["POST"] = _post_hook
        with mock.patch.object(clockify.os, "fsync", wraps=os.fsync) as mock_fsync:
            res = self._run(api, ["add-manual", "--description", "Block", "--date", "2026-12-04", "--start", "08:00", "--end", "09:00"])
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen["ops"]), 1)
        self.assertTrue(seen["ops"][0]["createAmbiguous"])
        self.assertEqual(seen["ops"][0]["kind"], "add-manual")
        self.assertGreaterEqual(mock_fsync.call_count, 2)  # file + directory
        self.assertEqual(self._pending(), [])

    def test_crash_after_online_post_is_reconciled_without_duplicate(self):
        run = {"id": "srv-A", "description": "Prev", "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
        self._seed_cache(running=self._view(run))
        api = FakeClockify([run])
        orig_call = api.call

        def _crash_after_server_commit(method, path, body=None, params=None, no_resend=False):
            res = orig_call(method, path, body=body, params=params)
            if method == "POST":
                raise SystemExit("helper killed after Clockify committed the create")
            return res

        api.call = _crash_after_server_commit
        with self.assertRaises(SystemExit):
            self._run(api, ["start", "--description", "Next", "--expected-id", "srv-A"])
        ops = self._pending()
        self.assertEqual(len(ops), 1)
        self.assertTrue(ops[0]["createAmbiguous"])
        created = [e for e in api.entries.values() if e.get("description") == "Next"]
        self.assertEqual(len(created), 1)
        api.call = orig_call
        api.calls.clear()
        created_id = created[0]["id"]
        res = self._confirm_listed_candidate(api, created_id)
        self.assertEqual(res["remaining"], 0)
        self.assertEqual(api.writes("POST"), [])
        self.assertEqual(len([e for e in api.entries.values() if e.get("description") == "Next"]), 1)

    def test_lost_online_response_returns_unconfirmed_and_never_reposts_blindly(self):
        self._seed_cache()
        api = FakeClockify()
        orig_call = api.call

        def _lost(method, path, body=None, params=None, no_resend=False):
            res = orig_call(method, path, body=body, params=params)
            if method == "POST":
                raise clockify.ApiError("Clockify did not answer after sending request", 0, ambiguous=True)
            return res

        api.call = _lost
        res = self._run(api, ["add-manual", "--description", "Block", "--date", "2026-12-04", "--start", "08:00", "--end", "09:00"])
        self.assertTrue(res["createUnconfirmed"])
        self.assertTrue(self._pending()[0]["createAmbiguous"])
        api.call = orig_call
        api.calls.clear()
        self.assertEqual(self._confirm_listed_candidate(api, list(api.entries)[0])["remaining"], 0)
        self.assertEqual(api.writes("POST"), [])
        self.assertEqual(len(api.entries), 1)

    def test_definitive_post_failure_clears_checkpoint(self):
        self._seed_cache()
        api = FakeClockify()
        api.hooks["POST"] = lambda *a: (_ for _ in ()).throw(clockify.ApiError("Bad request", 400))
        with self.assertRaises(clockify.ApiError):
            self._run(api, ["add-manual", "--description", "Block", "--date", "2026-12-04", "--start", "08:00", "--end", "09:00"])
        self.assertEqual(self._pending(), [])

    def test_checkpoint_write_failure_means_no_post(self):
        self._seed_cache()
        api = FakeClockify()
        real_write = clockify._write_private_json

        def _fail_pending(path, data, indent=2, durable=False):
            if path == clockify.pending_path():
                raise OSError("disk full")
            return real_write(path, data, indent=indent, durable=durable)

        with mock.patch.object(clockify, "_write_private_json", side_effect=_fail_pending):
            with self.assertRaises(clockify.ApiError) as ctx:
                self._run(api, ["add-manual", "--description", "Block", "--date", "2026-12-04", "--start", "08:00", "--end", "09:00"])
        self.assertIn("checkpoint", str(ctx.exception))
        self.assertEqual(api.writes(), [])

    def test_crash_during_queued_post_is_reconciled_on_next_flush(self):
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Queued", "billable": False, "tagIds": []}
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": body, "queuedAt": "2026-12-04T09:00:00Z",
        })
        api = FakeClockify()
        orig_call = api.call

        def _crash(method, path, body=None, params=None, no_resend=False):
            res = orig_call(method, path, body=body, params=params)
            if method == "POST":
                raise SystemExit("killed mid-flush")
            return res

        api.call = _crash
        with self.assertRaises(SystemExit):
            self._flush(api)
        self.assertTrue(self._pending()[0]["createAmbiguous"])
        api.call = orig_call
        api.calls.clear()
        self.assertEqual(self._confirm_listed_candidate(api, list(api.entries)[0])["remaining"], 0)
        self.assertEqual(api.writes("POST"), [])
        self.assertEqual(len(api.entries), 1)

    def test_split_successor_checkpoint_persists_stop_progress(self):
        run = {"id": "srv-A", "description": "Work", "projectId": "p1", "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "sp", "kind": "split-running", "targetEntryId": "srv-A", "splitAt": "2026-12-04T11:00:00Z",
            "newLocalId": "local:succ", "queuedAt": "2026-12-04T11:00:00Z",
        })
        api = FakeClockify([run])
        orig_call = api.call

        def _crash(method, path, body=None, params=None, no_resend=False):
            if method == "POST":
                raise SystemExit("killed before POST was sent")
            return orig_call(method, path, body=body, params=params)

        api.call = _crash
        with self.assertRaises(SystemExit):
            self._flush(api)
        op = self._pending()[0]
        self.assertEqual(op["kind"], "start")
        self.assertEqual(op["localId"], "local:succ")
        self.assertTrue(op["createAmbiguous"])
        self.assertEqual(op["body"]["start"], "2026-12-04T11:00:00Z")
        api.call = orig_call
        api.calls.clear()
        # v1.3.6: nothing new found -> conflict for the user, never an automatic re-POST.
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertEqual(api.writes(), [])
        self.assertTrue(self._pending()[0]["createUnresolved"])
        res_retry = answer_conflict(api, self.ident, user_retry=True)
        self.assertEqual(res_retry["remaining"], 0)
        self.assertEqual([c[0] for c in api.writes()], ["POST"])  # explicit retry -> one POST, no re-stop

    def test_split_crash_after_stop_before_checkpoint_resumes_without_conflict(self):
        run = {"id": "srv-A", "description": "Work", "projectId": "p1", "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "sp", "kind": "split-running", "targetEntryId": "srv-A", "splitAt": "2026-12-04T11:00:00Z",
            "newLocalId": "local:succ", "queuedAt": "2026-12-04T11:00:00Z",
        })
        api = FakeClockify([run])
        api.entries["srv-A"]["timeInterval"]["end"] = "2026-12-04T11:00:00Z"  # earlier attempt's PATCH landed
        res = self._flush(api)
        self.assertEqual(res["remaining"], 0)
        self.assertEqual([c[0] for c in api.writes()], ["POST"])
        succ = [e for e in api.entries.values() if e["id"] != "srv-A"][0]
        self.assertEqual(succ["timeInterval"]["start"], "2026-12-04T11:00:00Z")

    def test_ops_after_unconfirmed_create_are_bound_not_folded(self):
        # An unconfirmed start must not be rewritten by later local actions (its body is the
        # reconciliation key); later ops are bound to it and rebound to the server ID once confirmed.
        start_body = {"start": "2026-12-04T11:00:00Z", "description": "Maybe created", "billable": False, "tagIds": []}
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "st", "kind": "start", "localId": "local:L", "stopBeforeStart": False,
            "body": dict(start_body), "createAmbiguous": True, "queuedAt": "2026-12-04T11:00:00Z",
        })
        self._seed_cache()
        api_off = FakeClockify()
        res_edit = self._run(api_off, ["update-running", "--description", "Renamed", "--expected-id", "local:L"])
        self.assertTrue(res_edit["ok"])
        res_stop = self._run(api_off, ["stop", "--expected-id", "local:L"])
        self.assertTrue(res_stop["ok"])
        ops = self._pending()
        self.assertEqual(ops[0]["body"], start_body)
        self.assertTrue(ops[0]["createAmbiguous"])
        self.assertEqual([o["kind"] for o in ops], ["start", "update-running", "stop"])
        self.assertTrue(all(o.get("targetLocalId") == "local:L" for o in ops[1:]))
        # The create did reach Clockify: the user confirms the listed entry, then the bound edit + stop
        # apply to that same entry; no duplicate. Before confirmation nothing touches it.
        api = FakeClockify([{"id": "srv-L", "description": "Maybe created", "billable": False, "tagIds": [],
                             "timeInterval": {"start": "2026-12-04T11:00:00Z", "end": None}}])
        res = self._confirm_listed_candidate(api, "srv-L")
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual(api.writes("POST"), [])
        self.assertEqual(api.entries["srv-L"]["description"], "Renamed")
        self.assertEqual(api.entries["srv-L"]["timeInterval"]["end"], "2026-12-04T12:00:00Z")

    def test_duplicate_reconcile_excludes_source_entry(self):
        src = {"id": "e1", "description": "Same", "billable": False, "tagIds": [],
               "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}
        self._seed_cache(recent=[self._view(src)])
        api = FakeClockify([src])

        def _dup(method, path, body, params):
            if path.endswith("/duplicate"):
                raise clockify.ApiError("lost", 0, ambiguous=True)  # never reached Clockify
            return None

        api.hooks["POST"] = _dup
        res = self._run(api, ["duplicate-entry", "--id", "e1"])
        self.assertTrue(res["createUnconfirmed"])
        self.assertEqual(self._pending()[0]["reconcileExcludeIds"], ["e1"])
        api.hooks.clear()
        api.calls.clear()
        # The source matches the body but is excluded: "absent" -> conflict, not adoption of the source.
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertEqual(api.writes(), [])
        res_retry = answer_conflict(api, self.ident, user_retry=True)
        self.assertEqual(res_retry["remaining"], 0)
        self.assertEqual(len(api.writes("POST")), 1)  # source is not mistaken for the copy
        self.assertEqual(len(api.entries), 2)


class V136RaceTests(unittest.TestCase):
    """v1.3.6: entry-addressed stop, snapshot-based create reconciliation, confirmed local IDs."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _view = V135RaceTests._view
    _run = V135RaceTests._run
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush

    def _enqueue(self, op):
        return clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, op)

    @staticmethod
    def _oid(dt, suffix="0000000000000001"):
        return "%08x%s" % (int(dt.timestamp()), suffix)

    # ---- Finding 2: never adopt a pre-existing identical entry ------------------------------------

    def test_preexisting_identical_entry_is_never_adopted_or_rebound(self):
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Standup", "billable": False, "tagIds": []}
        twin = {"id": "srv-twin", "description": "Standup", "billable": False, "tagIds": [],
                "timeInterval": {"start": body["start"], "end": body["end"]}}
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(body), "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify([twin])
        orig_call = api.call

        def _lost_before_server(method, path, body=None, params=None, no_resend=False):
            if method == "POST":
                raise clockify.ApiError("connection reset after send", 0, ambiguous=True)  # never reached Clockify
            return orig_call(method, path, body=body, params=params)

        api.call = _lost_before_server
        self._flush(api)
        # A later edit of the (unconfirmed) local entry is queued behind it, bound to local:m1.
        self._enqueue({"opId": "u1", "kind": "update-entry", "entryId": "local:m1", "body": dict(body, description="Standup notes"),
                       "changes": {"description": "Standup notes"}, "base": {"description": "Standup"}, "queuedAt": "2026-12-04T09:01:00Z"})
        ops = self._pending()
        self.assertEqual(ops[0]["preexistingIds"], ["srv-twin"])
        self.assertTrue(ops[0]["createAmbiguous"])
        api.call = orig_call
        api.calls.clear()
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertEqual(api.writes(), [])  # no PUT to the twin, no re-POST
        ops = self._pending()
        self.assertEqual(ops[1]["entryId"], "local:m1")  # not rebound to the pre-existing twin
        self.assertEqual(api.entries["srv-twin"]["description"], "Standup")
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {})

    def test_new_match_next_to_twin_is_listed_and_adopted_only_on_user_confirmation(self):
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Standup", "billable": False, "tagIds": []}
        twin = {"id": "srv-twin", "description": "Standup", "billable": False, "tagIds": [],
                "timeInterval": {"start": body["start"], "end": body["end"]}}
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(body), "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify([twin])
        orig_call = api.call

        def _lost_after_server(method, path, body=None, params=None, no_resend=False):
            res = orig_call(method, path, body=body, params=params)
            if method == "POST":
                raise clockify.ApiError("response lost", 0, ambiguous=True)
            return res

        api.call = _lost_after_server
        self._flush(api)
        self._enqueue({"opId": "u1", "kind": "update-entry", "entryId": "local:m1", "body": dict(body, description="Standup notes"),
                       "changes": {"description": "Standup notes"}, "base": {"description": "Standup"}, "queuedAt": "2026-12-04T09:01:00Z"})
        self.assertEqual([o["kind"] for o in self._pending()], ["add-manual", "update-entry"])
        api.call = orig_call
        api.calls.clear()
        ours = [k for k in api.entries if k != "srv-twin"][0]
        # v1.3.7: the unique new match is NOT adopted automatically: listed (twin excluded), no write,
        # the bound edit stays paused on local:m1 and nothing is recorded as confirmed.
        res = self._flush(api)
        self.assertTrue(res["conflict"], msg=res)
        self.assertEqual(api.writes(), [])
        ops = self._pending()
        self.assertEqual([c["id"] for c in ops[0]["createCandidates"]], [ours])
        self.assertEqual(ops[1]["entryId"], "local:m1")
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {})
        # The twin is not offered, so it cannot be confirmed either.
        res_bad = answer_conflict(api, self.ident, adopt_entry_id="srv-twin")
        self.assertTrue(res_bad["conflict"])
        self.assertEqual(api.writes(), [])
        res = answer_conflict(api, self.ident, adopt_entry_id=ours)
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual(api.writes("POST"), [])
        self.assertEqual(api.entries[ours]["description"], "Standup notes")  # edit went to OUR entry
        self.assertEqual(api.entries["srv-twin"]["description"], "Standup")
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {"local:m1": ours})

    def test_several_new_matches_are_a_conflict(self):
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Dup", "billable": False, "tagIds": []}
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(body), "createAmbiguous": True,
                       "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        mk = lambda i: {"id": "srv-%d" % i, "description": "Dup", "billable": False, "tagIds": [],
                        "timeInterval": {"start": body["start"], "end": body["end"]}}
        api = FakeClockify([mk(1), mk(2)])
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertIn("2 matching entries", res["error"])
        self.assertEqual(api.writes(), [])
        self.assertEqual(sorted(c["id"] for c in self._pending()[0]["createCandidates"]), ["srv-1", "srv-2"])
        payload = clockify.apply_pending_overlay({"workspaceId": "w1", "userId": "u1"}, clockify.load_config(), self.fp)
        self.assertEqual(sorted(c["id"] for c in payload["pendingCandidates"]), ["srv-1", "srv-2"])
        # Never guessed: the user picks one; only then is it bound.
        res_pick = answer_conflict(api, self.ident, adopt_entry_id="srv-2")
        self.assertEqual(res_pick["remaining"], 0)
        self.assertEqual(api.writes(), [])
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {"local:m1": "srv-2"})

    def test_legacy_checkpoint_without_snapshot_uses_id_creation_time(self):
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Old twin", "billable": False, "tagIds": []}
        old_id = self._oid(datetime(2026, 11, 1, tzinfo=timezone.utc))
        new_id = self._oid(self.now - timedelta(seconds=30), "0000000000000002")
        legacy = {"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(body), "createAmbiguous": True,
                  "queuedAt": "2026-12-04T11:59:00Z"}
        mk = lambda eid: {"id": eid, "description": "Old twin", "billable": False, "tagIds": [],
                          "timeInterval": {"start": body["start"], "end": body["end"]}}
        self._enqueue(dict(legacy))
        api_old = FakeClockify([mk(old_id)])
        self.assertTrue(self._flush(api_old)["conflict"])  # created weeks before the checkpoint: not ours
        clockify.clear_pending()
        self._enqueue(dict(legacy))
        api_both = FakeClockify([mk(old_id), mk(new_id)])
        res = self._flush(api_both)
        self.assertTrue(res["conflict"])
        self.assertEqual([c["id"] for c in self._pending()[0]["createCandidates"]], [new_id])  # old one filtered
        res = answer_conflict(api_both, self.ident, adopt_entry_id=new_id)
        self.assertEqual(res["remaining"], 0)
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {"local:m1": new_id})

    def test_online_create_snapshots_preexisting_twin(self):
        twin = {"id": "srv-twin", "description": "Block", "billable": False, "tagIds": [],
                "timeInterval": {"start": clockify.utc_stamp(clockify.parse_user_datetime("08:00", date_hint="2026-12-04")),
                                 "end": clockify.utc_stamp(clockify.parse_user_datetime("09:00", date_hint="2026-12-04"))}}
        self._seed_cache()
        api = FakeClockify([twin])
        orig_call = api.call

        def _lost(method, path, body=None, params=None, no_resend=False):
            if method == "POST":
                raise clockify.ApiError("lost before reaching Clockify", 0, ambiguous=True)
            return orig_call(method, path, body=body, params=params)

        api.call = _lost
        res = self._run(api, ["add-manual", "--description", "Block", "--date", "2026-12-04", "--start", "08:00", "--end", "09:00"])
        self.assertTrue(res["createUnconfirmed"])
        self.assertEqual(self._pending()[0]["preexistingIds"], ["srv-twin"])
        api.call = orig_call
        self.assertTrue(self._flush(api)["conflict"])
        self.assertEqual(api.writes(), [])

    # ---- Finding 3: confirmed local IDs survive; replacements are never folded away -----------------

    def test_discard_bound_to_replaced_local_timer_never_drops_replacement(self):
        # Panel showed local:L; before our enqueue another action queued local:M replacing it.
        self._enqueue({"opId": "sL", "kind": "start", "localId": "local:L", "stopBeforeStart": False,
                       "body": {"start": "2026-12-04T11:00:00Z", "description": "L"}, "queuedAt": "2026-12-04T11:00:00Z"})
        self._enqueue({"opId": "sM", "kind": "start", "localId": "local:M", "stopBeforeStart": True, "stopTargetLocalId": "local:L",
                       "body": {"start": "2026-12-04T11:30:00Z", "description": "M"}, "queuedAt": "2026-12-04T11:30:00Z"})
        before = self._pending()
        self.assertEqual([o["kind"] for o in before], ["add-manual", "start"])
        with self.assertRaises(clockify.ApiError) as ctx:
            self._enqueue({"opId": "d", "kind": "discard", "targetLocalId": "local:L", "queuedAt": "2026-12-04T11:31:00Z"})
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(self._pending(), before)
        for kind in ("stop", "split-running", "update-running"):
            with self.assertRaises(clockify.ApiError, msg=kind):
                self._enqueue({"opId": "x-" + kind, "kind": kind, "targetLocalId": "local:L", "end": "2026-12-04T11:31:00Z",
                               "splitAt": "2026-12-04T11:31:00Z", "body": {"description": "x"}, "queuedAt": "2026-12-04T11:31:00Z"})
            self.assertEqual(self._pending(), before, msg=kind)
        # Bound to the replacement itself: folds as before.
        self._enqueue({"opId": "d2", "kind": "discard", "targetLocalId": "local:M", "queuedAt": "2026-12-04T11:32:00Z"})
        self.assertEqual([o["kind"] for o in self._pending()], ["add-manual"])

    def test_confirmed_local_id_survives_and_binds_late_actions_to_server_id(self):
        self._seed_cache()
        self._enqueue({"opId": "sL", "kind": "start", "localId": "local:L", "stopBeforeStart": False,
                       "body": {"start": "2026-12-04T11:00:00Z", "description": "L", "billable": False, "tagIds": []},
                       "queuedAt": "2026-12-04T11:00:00Z"})
        api = FakeClockify()
        self.assertEqual(self._flush(api)["remaining"], 0)
        server_id = [k for k in api.entries][0]
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {"local:L": server_id})
        self.assertFalse(clockify.pending_path().exists())  # map outlives the emptied queue
        # A replacement local timer is queued, then a late discard still bound to local:L arrives.
        self._enqueue({"opId": "sM", "kind": "start", "localId": "local:M", "stopBeforeStart": False,
                       "body": {"start": "2026-12-04T11:40:00Z", "description": "M"}, "queuedAt": "2026-12-04T11:40:00Z"})
        self._enqueue({"opId": "d", "kind": "discard", "targetLocalId": "local:L", "queuedAt": "2026-12-04T11:41:00Z"})
        ops = self._pending()
        self.assertEqual([o["kind"] for o in ops], ["start", "discard"])  # replacement kept
        self.assertEqual(ops[1]["targetEntryId"], server_id)
        self.assertNotIn("targetLocalId", ops[1])
        # Late edit of the confirmed local entry is redirected to its server ID too.
        clockify.clear_pending()
        self._enqueue({"opId": "u", "kind": "update-entry", "entryId": "local:L", "body": {"description": "x"},
                       "changes": {"description": "x"}, "base": {"description": "L"}, "queuedAt": "2026-12-04T11:42:00Z"})
        self.assertEqual(self._pending()[0]["entryId"], server_id)
        # Unknown local entry -> refused, nothing queued.
        with self.assertRaises(clockify.ApiError):
            self._enqueue({"opId": "u2", "kind": "delete-entry", "entryId": "local:nope", "queuedAt": "2026-12-04T11:43:00Z"})

    def test_panel_expected_local_id_resolves_to_confirmed_server_id(self):
        api = FakeClockify()
        self._enqueue({"opId": "sL", "kind": "start", "localId": "local:L", "stopBeforeStart": False,
                       "body": {"start": "2026-12-04T11:00:00Z", "description": "L", "billable": False, "tagIds": []},
                       "queuedAt": "2026-12-04T11:00:00Z"})
        self._flush(api)
        server_id = list(api.entries)[0]
        self._seed_cache(running=self._view(api.entries[server_id]))
        res = self._run(api, ["discard", "--expected-id", "local:L"])
        self.assertTrue(res["ok"])
        self.assertEqual([(c[0], c[1]) for c in api.writes()][-1], ("DELETE", "/workspaces/w1/time-entries/%s" % server_id))

    def test_server_bound_ops_never_fold_into_a_queued_replacement(self):
        self._enqueue({"opId": "sM", "kind": "start", "localId": "local:M", "stopBeforeStart": True, "stopTargetEntryId": "srv-X",
                       "body": {"start": "2026-12-04T11:30:00Z", "description": "M"}, "queuedAt": "2026-12-04T11:30:00Z"})
        for op in (
            {"opId": "a", "kind": "discard", "targetEntryId": "srv-X", "queuedAt": "2026-12-04T11:31:00Z"},
            {"opId": "b", "kind": "stop", "targetEntryId": "srv-X", "end": "2026-12-04T11:31:00Z", "queuedAt": "2026-12-04T11:31:00Z"},
            {"opId": "c", "kind": "update-running", "targetEntryId": "srv-X", "body": {"description": "z"}, "queuedAt": "2026-12-04T11:31:00Z"},
        ):
            before = self._pending()
            self._enqueue(op)
            after = self._pending()
            self.assertEqual(after[: len(before)], before, msg=op["kind"])  # replacement start untouched
            self.assertEqual(after[-1]["opId"], op["opId"], msg=op["kind"])

    def test_only_explicit_retry_sync_resends_unconfirmed_creates(self):
        panel = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        service = (PLUGIN_DIR / "Service.qml").read_text(encoding="utf-8")
        self.assertIn('onClicked: clockify.syncPending(clockify.pendingConflict !== "")', panel)
        self.assertIn('cmd.push("--user-retry", "--expected-op", pendingConflictOpId, "--conflict-token", pendingConflictToken)', service)
        self.assertIn("root.syncPending()", service)  # background retry timer never passes userRetry
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Lost", "billable": False, "tagIds": []}
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(body), "createAmbiguous": True,
                       "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify()
        with mock.patch.object(clockify, "open_client", return_value=(api, self.ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            res = clockify.cmd_sync_pending(clockify.build_parser().parse_args(["sync-pending"]))
            self.assertEqual(res["httpStatus"], 409)
            self.assertEqual(api.writes(), [])
            # v1.3.8: a bare --user-retry (no token of the shown conflict) is refused and changes nothing.
            res_bare = clockify.cmd_sync_pending(clockify.build_parser().parse_args(["sync-pending", "--user-retry"]))
            self.assertEqual(res_bare["httpStatus"], 409)
            self.assertEqual(api.writes(), [])
            res2 = clockify.cmd_sync_pending(clockify.build_parser().parse_args(
                ["sync-pending", "--user-retry", "--expected-op", res["pendingConflictOpId"], "--conflict-token", res["pendingConflictToken"]]))
            self.assertTrue(res2["ok"])
            self.assertEqual(len(api.writes("POST")), 1)

    def test_cmd_local_paths_bind_ops_to_displayed_local_id(self):
        self._enqueue({"opId": "sL", "kind": "start", "localId": "local:L", "stopBeforeStart": False,
                       "body": {"start": "2026-12-04T11:00:00Z", "description": "L"}, "queuedAt": "2026-12-04T11:00:00Z"})
        self._seed_cache()
        api = FakeClockify()
        real_enqueue = clockify.enqueue_pending_op
        captured = []

        def _spy(config, ident, auth_fp, new_op):
            captured.append(dict(new_op))
            return real_enqueue(config, ident, auth_fp, new_op)

        with mock.patch.object(clockify, "enqueue_pending_op", side_effect=_spy):
            self._run(api, ["update-running", "--description", "L2", "--expected-id", "local:L"])
        self.assertEqual(captured[-1]["targetLocalId"], "local:L")
        self.assertEqual(captured[-1]["changes"], {"description": "L2"})


class V137RaceTests(unittest.TestCase):
    """v1.3.7: unconfirmed creates are adopted only on user confirmation; uncertain writes are
    re-read and never re-sent with a stale body."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _view = V135RaceTests._view
    _run = V135RaceTests._run
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush

    BODY = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Standup", "billable": False, "tagIds": []}

    def _enqueue(self, op):
        return clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, op)

    def _retry(self, api, **kw):
        return answer_conflict(api, self.ident, **kw)

    def _other_client_entry(self, eid="srv-other"):
        return {"id": eid, "description": "Standup", "billable": False, "tagIds": [],
                "timeInterval": {"start": self.BODY["start"], "end": self.BODY["end"]}}

    def _queue_lost_create_with_bound_edit_and_delete(self):
        """Queued create whose POST never reached Clockify, then an edit and a delete bound to it."""
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(self.BODY), "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify()
        orig_call = api.call

        def _lost_before_server(method, path, body=None, params=None, no_resend=False):
            if method == "POST":
                raise clockify.ApiError("connection reset after send", 0, ambiguous=True)
            return orig_call(method, path, body=body, params=params)

        api.call = _lost_before_server
        self.assertEqual(self._flush(api)["remaining"], 1)
        api.call = orig_call
        self._enqueue({"opId": "u1", "kind": "update-entry", "entryId": "local:m1", "body": dict(self.BODY, description="Notes"),
                       "changes": {"description": "Notes"}, "base": {"description": "Standup"}, "queuedAt": "2026-12-04T09:01:00Z"})
        self._enqueue({"opId": "d1", "kind": "delete-entry", "entryId": "local:m1", "queuedAt": "2026-12-04T09:02:00Z"})
        self.assertEqual([o["kind"] for o in self._pending()], ["add-manual", "update-entry", "delete-entry"])
        api.calls.clear()
        return api

    # ---- Finding 1: a unique new match is never proof that our POST landed ----------------------

    def test_other_clients_entry_after_preflight_is_never_adopted_or_edited(self):
        api = self._queue_lost_create_with_bound_edit_and_delete()
        # Another client creates an identical entry AFTER our pre-POST snapshot.
        api.entries["srv-other"] = self._other_client_entry()
        for _ in range(3):  # background syncs / later mutations never resolve it on their own
            res = self._flush(api)
            self.assertTrue(res["conflict"], msg=res)
            self.assertEqual(api.writes(), [])
        ops = self._pending()
        self.assertEqual([c["id"] for c in ops[0]["createCandidates"]], ["srv-other"])
        self.assertIn("nothing shows which app created it", ops[0]["conflict"])
        self.assertEqual([o["entryId"] for o in ops[1:]], ["local:m1", "local:m1"])  # still bound locally
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {})
        self.assertEqual(api.entries["srv-other"], self._other_client_entry())
        # A later online mutation is blocked by the unresolved create instead of resolving it.
        with self.assertRaises(clockify.ApiError) as ctx:
            clockify._flush_before_mutation(clockify.load_config(), api, self.ident, "api-key", self.fp)
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(api.writes(), [])
        # The user says "not mine, send mine": one POST; the bound edit and delete go to OUR new entry.
        res = self._retry(api, user_retry=True)
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual([c[0] for c in api.writes()], ["POST", "PUT", "DELETE"])
        ours = api.writes("POST") and [c[1] for c in api.writes() if c[0] == "PUT"][0].rsplit("/", 1)[1]
        self.assertNotEqual(ours, "srv-other")
        self.assertEqual(api.entries["srv-other"], self._other_client_entry())  # other client's entry untouched
        self.assertNotIn(ours, api.entries)

    def test_retry_never_resends_when_a_candidate_appeared_after_the_user_saw_the_conflict(self):
        api = self._queue_lost_create_with_bound_edit_and_delete()
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertEqual(self._pending()[0]["createCandidates"], [])
        api.entries["srv-late"] = self._other_client_entry("srv-late")  # appears after it was shown
        res = self._retry(api, user_retry=True)
        self.assertTrue(res["conflict"])
        self.assertEqual(api.writes(), [])
        self.assertEqual([c["id"] for c in self._pending()[0]["createCandidates"]], ["srv-late"])

    def test_user_answer_applies_only_to_the_conflict_currently_shown(self):
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(self.BODY), "createAmbiguous": True,
                       "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify([self._other_client_entry()])
        # No conflict shown yet: neither a retry nor an adopt request is honoured, and nothing changes.
        before = self._pending()
        res = self._retry(api, user_retry=True, adopt_entry_id="srv-other")
        self.assertTrue(res["conflict"])
        self.assertTrue(res["staleAnswer"])
        self.assertEqual(api.calls, [])
        self.assertEqual(self._pending(), before)
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {})
        self.assertTrue(self._flush(api)["conflict"])  # now listed and shown
        # A listed candidate deleted before the user confirms it is refused and dropped from the list.
        del api.entries["srv-other"]
        res = self._retry(api, adopt_entry_id="srv-other")
        self.assertTrue(res["conflict"])
        self.assertIn("changed since they were shown", res["error"])
        self.assertEqual(self._pending()[0]["createCandidates"], [])
        self.assertEqual(api.writes(), [])

    def test_candidate_already_bound_to_another_local_entry_is_not_offered(self):
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(self.BODY), "createAmbiguous": True,
                       "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        with clockify._state_lock():
            clockify._record_confirmed_id_locked("w1", "u1", self.fp, "local:earlier", "srv-other")
        api = FakeClockify([self._other_client_entry()])
        self.assertTrue(self._flush(api)["conflict"])
        self.assertEqual(self._pending()[0]["createCandidates"], [])

    def test_sync_pending_cli_passes_adopt_entry_and_panel_wires_it(self):
        args = clockify.build_parser().parse_args(["sync-pending", "--adopt-entry", "srv-9"])
        self.assertEqual(args.adopt_entry, "srv-9")
        with mock.patch.object(clockify, "open_client", return_value=(FakeClockify(), self.ident, "api-key")), \
             mock.patch.object(clockify, "flush_pending", return_value={"synced": 0, "remaining": 0, "rateLimited": False,
                                                                       "conflict": False, "retryAfter": 0, "error": ""}) as fp, \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True}):
            clockify.cmd_sync_pending(args)
        self.assertEqual(fp.call_args.kwargs["adopt_entry_id"], "srv-9")
        self.assertFalse(fp.call_args.kwargs["user_retry"])
        service = (PLUGIN_DIR / "Service.qml").read_text(encoding="utf-8")
        panel = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn('"--adopt-entry", id', service)
        self.assertIn("pendingCandidates = Array.isArray(payload.pendingCandidates)", service)
        self.assertIn("clockify.adoptPendingEntry(String(modelData.id))", panel)

    # ---- Finding 2: uncertain writes are re-read, never re-sent with stale fields ----------------

    def _entry(self, **kw):
        e = {"id": "e1", "description": "Old", "projectId": "p1", "billable": False, "tagIds": [],
             "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}
        e.update(kw)
        return e

    def _uncertain(self, api, method, applied):
        orig_call = api.call

        def _call(m, path, body=None, params=None, no_resend=False):
            if m == method and not getattr(_call, "done", False):
                _call.done = True
                if applied:
                    orig_call(m, path, body=body, params=params)
                else:
                    api.calls.append((m, path, body))
                raise clockify.ApiError("Clockify did not answer after sending request", 0, ambiguous=True)
            return orig_call(m, path, body=body, params=params)

        api.call = _call
        return api

    def test_queued_edit_uncertain_but_applied_completes_without_resend(self):
        self._enqueue({"opId": "u", "kind": "update-entry", "entryId": "e1", "body": {}, "changes": {"description": "New"},
                       "base": {"description": "Old"}, "queuedAt": "2026-12-04T09:01:00Z"})
        api = self._uncertain(FakeClockify([self._entry()]), "PUT", applied=True)
        res = self._flush(api)
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual(len(api.writes("PUT")), 1)
        self.assertEqual(api.entries["e1"]["description"], "New")

    def test_queued_edit_uncertain_not_applied_is_unresolved_then_rebuilt_from_fresh_read(self):
        self._enqueue({"opId": "u", "kind": "update-entry", "entryId": "e1", "body": {}, "changes": {"description": "New"},
                       "base": {"description": "Old"}, "queuedAt": "2026-12-04T09:01:00Z"})
        api = self._uncertain(FakeClockify([self._entry()]), "PUT", applied=False)
        res = self._flush(api)
        self.assertTrue(res["conflict"], msg=res)
        self.assertIn("nothing was re-sent", res["error"])
        self.assertEqual(len(api.writes("PUT")), 1)  # sent once, never replayed inside the call
        # Meanwhile another client changes a different field: the next attempt starts from a fresh
        # read (3-way), so their value survives instead of the stale one.
        api.entries["e1"]["projectId"] = "p2"
        api.calls.clear()
        res = self._flush(api)
        self.assertEqual(res["remaining"], 0, msg=res)
        put_body = api.writes("PUT")[0][2]
        self.assertEqual(put_body["projectId"], "p2")
        self.assertEqual(put_body["description"], "New")
        # Same field changed by another client after an unresolved attempt -> conflict, no PUT.
        self._enqueue({"opId": "u2", "kind": "update-entry", "entryId": "e1", "body": {}, "changes": {"description": "Mine"},
                       "base": {"description": "New"}, "queuedAt": "2026-12-04T09:05:00Z"})
        api2 = self._uncertain(FakeClockify([self._entry(description="New")]), "PUT", applied=False)
        self.assertTrue(self._flush(api2)["conflict"])
        api2.entries["e1"]["description"] = "Theirs"
        api2.calls.clear()
        self.assertTrue(self._flush(api2)["conflict"])
        self.assertEqual(api2.writes(), [])

    def test_queued_running_edit_uncertain_is_reread_not_resent(self):
        run = {"id": "srv-A", "description": "Old", "billable": False, "tagIds": [], "timeInterval": {"start": "2026-12-04T10:00:00Z", "end": None}}
        self._enqueue({"opId": "r", "kind": "update-running", "targetEntryId": "srv-A", "body": {},
                       "changes": {"description": "New"}, "base": {"description": "Old"}, "queuedAt": "2026-12-04T10:30:00Z"})
        api = self._uncertain(FakeClockify([run]), "PUT", applied=False)
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertEqual(len(api.writes("PUT")), 1)
        self.assertEqual(api.entries["srv-A"]["description"], "Old")

    def test_online_edits_uncertain_are_reread_and_never_resent(self):
        entry = self._entry()
        for applied in (True, False):
            self._seed_cache(recent=[self._view(entry)])
            api = self._uncertain(FakeClockify([entry]), "PUT", applied=applied)
            argv = ["update-entry", "--id", "e1", "--description", "New", "--project", "p1", "--task", "", "--tags", "",
                    "--no-billable"]
            if applied:
                self.assertTrue(self._run(api, argv)["ok"])
            else:
                with self.assertRaises(clockify.ApiError) as ctx:
                    self._run(api, argv)
                self.assertEqual(ctx.exception.code, 409)
                self.assertIn("nothing was re-sent", str(ctx.exception))
            self.assertEqual(len(api.writes("PUT")), 1, msg=applied)
            self.assertEqual(self._pending(), [], msg=applied)  # not silently queued for a blind replay
        run = {"id": "srv-A", "description": "Old", "billable": False, "tagIds": [], "timeInterval": {"start": "2026-12-04T10:00:00Z", "end": None}}
        for applied in (True, False):
            self._seed_cache(running=self._view(run))
            api = self._uncertain(FakeClockify([run]), "PUT", applied=applied)
            argv = ["update-running", "--description", "New", "--project", "", "--task", "", "--tags", "", "--no-billable",
                    "--expected-id", "srv-A"]
            if applied:
                self.assertTrue(self._run(api, argv)["ok"])
            else:
                with self.assertRaises(clockify.ApiError) as ctx:
                    self._run(api, argv)
                self.assertEqual(ctx.exception.code, 409)
            self.assertEqual(len(api.writes("PUT")), 1, msg=applied)

    def test_uncertain_deletes_are_reread_and_never_resent(self):
        entry = self._entry()
        # Online delete: gone on re-read -> done; still there -> 409, one DELETE only.
        for applied in (True, False):
            self._seed_cache(recent=[self._view(entry)])
            api = self._uncertain(FakeClockify([entry]), "DELETE", applied=applied)
            if applied:
                self.assertTrue(self._run(api, ["delete-entry", "--id", "e1"])["ok"])
            else:
                with self.assertRaises(clockify.ApiError) as ctx:
                    self._run(api, ["delete-entry", "--id", "e1"])
                self.assertEqual(ctx.exception.code, 409)
                self.assertIn("still exists", str(ctx.exception))
            self.assertEqual(len(api.writes("DELETE")), 1, msg=applied)
        # Queued discard of a running timer: unresolved, one DELETE.
        run = {"id": "srv-A", "description": "Run", "billable": False, "tagIds": [], "timeInterval": {"start": "2026-12-04T10:00:00Z", "end": None}}
        self._enqueue({"opId": "d", "kind": "discard", "targetEntryId": "srv-A", "queuedAt": "2026-12-04T10:30:00Z"})
        api = self._uncertain(FakeClockify([run]), "DELETE", applied=False)
        self.assertTrue(self._flush(api)["conflict"])
        self.assertEqual(len(api.writes("DELETE")), 1)
        self.assertIn("srv-A", api.entries)
        api_ok = self._uncertain(FakeClockify([run]), "DELETE", applied=True)
        self.assertEqual(self._flush(api_ok)["remaining"], 0)
        self.assertEqual(len(api_ok.writes("DELETE")), 1)


class V138RaceTests(unittest.TestCase):
    """v1.3.8: a user's answer is bound to the conflict it was given for, and candidates are
    revalidated in full before it is consumed."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    BODY = V137RaceTests.BODY

    def _enqueue_unconfirmed(self, op_id="m1", local="local:m1"):
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": op_id, "kind": "add-manual", "localId": local, "body": dict(self.BODY), "createAmbiguous": True,
            "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})

    def _match(self, eid):
        return {"id": eid, "description": "Standup", "billable": False, "tagIds": [],
                "timeInterval": {"start": self.BODY["start"], "end": self.BODY["end"]}}

    def _shown(self):
        op = clockify._conflict_op(self._pending())
        return str(op["opId"]), clockify.conflict_token(op)

    def _answer(self, api, shown, **kw):
        return clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key",
                                      expected_op=shown[0], conflict_token_arg=shown[1], **kw)

    def _sync_cli(self, api, argv):
        with mock.patch.object(clockify, "open_client", return_value=(api, self.ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            return clockify.cmd_sync_pending(clockify.build_parser().parse_args(["sync-pending"] + argv))

    # ---- Finding 1: consent bound to the displayed op and conflict state ------------------------

    def test_stale_conflict_token_is_refused_and_changes_nothing(self):
        self._enqueue_unconfirmed()
        api = FakeClockify([self._match("srv-1")])
        self.assertTrue(self._flush(api)["conflict"])
        stale = self._shown()
        # The conflict changes after the panel rendered it (another candidate appears and is listed).
        api.entries["srv-2"] = self._match("srv-2")
        self.assertTrue(self._flush(api)["conflict"])
        self.assertNotEqual(self._shown()[1], stale[1])
        before = self._pending()
        api.calls.clear()
        for kw in ({"user_retry": True}, {"adopt_entry_id": "srv-1"}):
            res = self._answer(api, stale, **kw)
            self.assertTrue(res["staleAnswer"], msg=kw)
            self.assertEqual(res["error"], clockify.CONFLICT_CHANGED_MSG)
            self.assertEqual(api.calls, [], msg=kw)  # refused before any request
            self.assertEqual(self._pending(), before, msg=kw)
        self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {})
        # The panel payload keeps showing the real conflict with the current token.
        res = self._sync_cli(api, ["--user-retry", "--expected-op", stale[0], "--conflict-token", stale[1]])
        self.assertEqual(res["httpStatus"], 409)
        self.assertEqual(res["pendingConflict"], before[0]["conflict"])
        self.assertEqual(res["pendingConflictToken"], self._shown()[1])
        self.assertIn("changed since it was shown", res["error"])
        # Answering with the current token works.
        self.assertEqual(self._answer(api, self._shown(), adopt_entry_id="srv-2")["remaining"], 0)

    def test_answer_for_a_different_head_op_is_refused(self):
        self._enqueue_unconfirmed("m1", "local:m1")
        api = FakeClockify([self._match("srv-1")])
        self.assertTrue(self._flush(api)["conflict"])
        shown_m1 = self._shown()
        # m1 is resolved elsewhere (another panel adopted it) and a new conflict op takes the head.
        self.assertEqual(self._answer(api, shown_m1, adopt_entry_id="srv-1")["remaining"], 0)
        self._enqueue_unconfirmed("m2", "local:m2")
        api.entries["srv-3"] = self._match("srv-3")
        self.assertTrue(self._flush(api)["conflict"])
        before = self._pending()
        api.calls.clear()
        res = self._answer(api, shown_m1, user_retry=True)
        self.assertTrue(res["staleAnswer"])
        self.assertEqual(api.calls, [])
        self.assertEqual(self._pending(), before)

    def test_clear_is_bound_to_the_queue_shown(self):
        self._enqueue_unconfirmed()
        api = FakeClockify([self._match("srv-1")])
        self.assertTrue(self._flush(api)["conflict"])
        token = clockify.pending_queue_token()
        payload = clockify.apply_pending_overlay({"workspaceId": "w1", "userId": "u1"}, clockify.load_config(), self.fp)
        self.assertEqual(payload["pendingQueueToken"], token)
        self._enqueue_unconfirmed("m2", "local:m2")  # queue grows after the panel rendered it
        with mock.patch.object(clockify, "resolve_auth", return_value=("k1", None, "api-key")):
            with self.assertRaises(clockify.ApiError) as ctx:
                clockify.cmd_clear_pending(clockify.build_parser().parse_args(["clear-pending", "--queue-token", token]))
            self.assertEqual(ctx.exception.code, 409)
            self.assertEqual(len(self._pending()), 2)
            clockify.cmd_clear_pending(clockify.build_parser().parse_args(["clear-pending", "--queue-token", clockify.pending_queue_token()]))
        self.assertEqual(self._pending(), [])

    def test_panel_binds_answers_to_the_shown_token_and_rearms(self):
        service = (PLUGIN_DIR / "Service.qml").read_text(encoding="utf-8")
        panel = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn('"--expected-op", pendingConflictOpId, "--conflict-token", pendingConflictToken', service)
        self.assertIn('"clear-pending", "--queue-token", pendingQueueToken', service)
        self.assertIn("onPendingConflictTokenChanged: _disarmPendingActions()", service)
        self.assertIn("onTriggered: root.pendingActionArmed = true", service)
        self.assertGreaterEqual(panel.count("clockify.pendingActionArmed"), 3)
        self.assertIn("clockify.pendingCandidatesMore === 0 ? clockify.pendingCandidates : []", panel)

    # ---- Finding 2: revalidate the chosen entry and the full candidate set --------------------------

    def test_adopt_refused_when_the_chosen_entry_changed_since_shown(self):
        self._enqueue_unconfirmed()
        api = FakeClockify([self._match("srv-1")])
        self.assertTrue(self._flush(api)["conflict"])
        shown = self._shown()
        stored = self._pending()[0]["createCandidates"][0]
        self.assertEqual(stored["fingerprint"], {"description": "Standup", "start": self.BODY["start"], "end": self.BODY["end"],
                                                 "projectId": "", "taskId": "", "tagIds": [], "billable": False})
        for field, value in (("description", "Standup (edited)"), ("projectId", "p2"), ("tagIds", ["g1"]), ("billable", True)):
            api.entries["srv-1"] = dict(self._match("srv-1"), **{field: value})
            api.calls.clear()
            res = self._answer(api, shown, adopt_entry_id="srv-1")
            self.assertTrue(res["conflict"], msg=field)
            self.assertIn("changed since they were shown", res["error"], msg=field)
            self.assertEqual(api.writes(), [], msg=field)
            self.assertEqual(clockify.load_confirmed_ids("w1", "u1", self.fp), {}, msg=field)
            self.assertEqual(self._pending()[0]["createCandidates"], [], msg=field)  # re-listed
            api.entries["srv-1"] = self._match("srv-1")
            self.assertTrue(self._flush(api)["conflict"])
            shown = self._shown()
        # Even a change the matcher would not see is caught by the stored fingerprint.
        self.assertFalse(clockify._same_candidates(
            [dict(stored, fingerprint=dict(stored["fingerprint"], description="x"))], [stored]))
        self.assertEqual(self._answer(api, shown, adopt_entry_id="srv-1")["remaining"], 0)

    def test_new_candidate_beyond_display_limit_before_retry_means_no_post(self):
        self._enqueue_unconfirmed()
        api = FakeClockify([self._match("srv-%d" % i) for i in range(1, clockify.MAX_CREATE_CANDIDATES + 1)])
        self.assertTrue(self._flush(api)["conflict"])
        shown = self._shown()
        payload = clockify.apply_pending_overlay({"workspaceId": "w1", "userId": "u1"}, clockify.load_config(), self.fp)
        self.assertEqual(len(payload["pendingCandidates"]), clockify.MAX_CREATE_CANDIDATES)
        self.assertEqual(payload["pendingCandidatesMore"], 0)
        api.entries["srv-99"] = self._match("srv-99")  # one more appears beyond the display limit
        api.calls.clear()
        res = self._answer(api, shown, user_retry=True)
        self.assertTrue(res["conflict"])
        self.assertEqual(api.writes(), [])
        self.assertIn("+1 more", res["error"])
        op = self._pending()[0]
        self.assertEqual(len(op["createCandidates"]), clockify.MAX_CREATE_CANDIDATES + 1)  # full list stored
        payload = clockify.apply_pending_overlay({"workspaceId": "w1", "userId": "u1"}, clockify.load_config(), self.fp)
        self.assertEqual(len(payload["pendingCandidates"]), clockify.MAX_CREATE_CANDIDATES)
        self.assertEqual(payload["pendingCandidatesMore"], 1)
        # While more exist than can be listed, neither retry nor adopt is honoured, even with a fresh token.
        for kw in ({"user_retry": True}, {"adopt_entry_id": "srv-1"}):
            res = self._answer(api, self._shown(), **kw)
            self.assertTrue(res["conflict"], msg=kw)
            self.assertEqual(api.writes(), [], msg=kw)
        # The user removes the extra copies on Clockify: re-listed first, then a retry re-sends once.
        for i in list(range(2, clockify.MAX_CREATE_CANDIDATES + 1)) + [99]:
            del api.entries["srv-%d" % i]
        self.assertTrue(self._answer(api, self._shown(), user_retry=True)["conflict"])
        self.assertEqual(api.writes(), [])
        res = self._answer(api, self._shown(), user_retry=True)
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual([c[0] for c in api.writes()], ["POST"])

    def test_full_result_page_means_candidates_may_be_missing_and_blocks_answers(self):
        self._enqueue_unconfirmed()
        api = FakeClockify([self._match("srv-1")])
        filler = [{"id": "other-%d" % i, "description": "Other", "timeInterval": {"start": self.BODY["start"], "end": self.BODY["end"]}}
                  for i in range(clockify.CANDIDATE_PAGE_SIZE)]
        api.hooks["GET"] = lambda m, path, body, params: (
            [self._match("srv-1")] + filler if path.endswith("/user/u1/time-entries") and "in-progress" not in (params or {}) else None)
        self.assertTrue(self._flush(api)["conflict"])
        self.assertTrue(self._pending()[0]["createCandidatesTruncated"])
        for kw in ({"user_retry": True}, {"adopt_entry_id": "srv-1"}):
            res = self._answer(api, self._shown(), **kw)
            self.assertTrue(res["conflict"], msg=kw)
            self.assertIn("too many matching entries", res["error"])
        self.assertEqual(api.writes(), [])

    def test_retry_happy_path_resends_once_when_nothing_changed(self):
        self._enqueue_unconfirmed()
        api = FakeClockify([self._match("srv-1")])
        self.assertTrue(self._flush(api)["conflict"])
        res = self._answer(api, self._shown(), user_retry=True)
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual([c[0] for c in api.writes()], ["POST"])
        self.assertIn("srv-1", api.entries)


class V139SnapshotTests(unittest.TestCase):
    """v1.3.9: every pending field of a payload, including the Clear and conflict tokens, comes from
    one read of pending.json, so a concurrent enqueue can never pair an old display with a new token."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    BODY = V137RaceTests.BODY

    def _enqueue(self, op_id):
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": op_id, "kind": "add-manual", "localId": "local:" + op_id, "body": dict(self.BODY, description=op_id),
            "queuedAt": "2026-12-04T09:00:00Z"})

    def _racing_reader(self):
        """The first read of pending.json returns, then another process enqueues op m2 at once."""
        real = clockify._read_pending_bytes
        real_load = clockify.load_pending
        reads = []

        def _read():
            raw = real()
            reads.append(raw)
            if len(reads) == 1:
                with mock.patch.object(clockify, "load_pending", real_load):  # the other process's own read
                    self._enqueue("m2")
            return raw

        return _read, reads

    def _clear(self, token):
        with mock.patch.object(clockify, "resolve_auth", return_value=("k1", None, "api-key")):
            return clockify.cmd_clear_pending(clockify.build_parser().parse_args(["clear-pending", "--queue-token", token]))

    def test_payload_and_tokens_come_from_one_read_and_clear_refuses_after_concurrent_enqueue(self):
        builders = {
            "cached-state overlay": lambda: clockify._cached_state_with_overlay(clockify.load_config(), self.ident, "api-key", self.fp),
            "quota/pending attach (error payloads)": lambda: clockify._attach_quota_and_pending(
                {"configured": True}, clockify.load_config(), "w1", "u1", self.fp),
        }
        for name, build in builders.items():
            clockify.clear_pending()
            self._seed_cache()
            self._enqueue("m1")
            displayed_bytes = clockify._read_pending_bytes()
            reader, reads = self._racing_reader()
            with mock.patch.object(clockify, "_read_pending_bytes", side_effect=reader), \
                 mock.patch.object(clockify, "load_pending", side_effect=AssertionError("second read of pending.json")):
                payload = build()
            self.assertEqual(len(reads), 1, msg=name)  # exactly one read for all pending fields
            self.assertEqual(payload["pendingCount"], 1, msg=name)  # the list as read: m1 only
            self.assertEqual(payload["pendingQueueToken"], clockify._queue_token_of(displayed_bytes), msg=name)
            self.assertNotEqual(payload["pendingQueueToken"], clockify.pending_queue_token(), msg=name)
            self.assertEqual(len(self._pending()), 2, msg=name)  # m2 landed concurrently
            with self.assertRaises(clockify.ApiError, msg=name) as ctx:
                self._clear(payload["pendingQueueToken"])
            self.assertEqual(ctx.exception.code, 409)
            self.assertEqual([o["opId"] for o in self._pending()], ["m1", "m2"], msg=name)  # unseen m2 kept
            # A payload built after the enqueue shows both, and its token clears exactly that queue.
            fresh = build()
            self.assertEqual(fresh["pendingCount"], 2, msg=name)
            self._clear(fresh["pendingQueueToken"])
            self.assertEqual(self._pending(), [], msg=name)

    def test_conflict_token_and_candidates_come_from_the_same_read_as_the_conflict(self):
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(self.BODY), "createAmbiguous": True,
            "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify([{"id": "srv-1", "description": "Standup", "billable": False, "tagIds": [],
                             "timeInterval": {"start": self.BODY["start"], "end": self.BODY["end"]}}])
        self.assertTrue(self._flush(api)["conflict"])
        self._seed_cache()
        shown_op = clockify._conflict_op(self._pending())
        real = clockify._read_pending_bytes
        calls = []

        def _read():
            raw = real()
            calls.append(1)
            if len(calls) == 1:  # the conflict changes right after the panel's read
                api.entries["srv-2"] = dict(api.entries["srv-1"], id="srv-2")
                with mock.patch.object(clockify, "_read_pending_bytes", real):  # the other process's own reads
                    self._flush(api)
            return raw

        with mock.patch.object(clockify, "_read_pending_bytes", side_effect=_read):
            payload = clockify._cached_state_with_overlay(clockify.load_config(), self.ident, "api-key", self.fp)
        self.assertEqual(len(calls), 1)
        self.assertEqual(payload["pendingConflict"], shown_op["conflict"])
        self.assertEqual(payload["pendingConflictToken"], clockify.conflict_token(shown_op))
        self.assertEqual([c["id"] for c in payload["pendingCandidates"]], ["srv-1"])
        # That (now stale) token is refused: the answer cannot apply to the changed conflict.
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", adopt_entry_id="srv-1",
                                     expected_op=payload["pendingConflictOpId"], conflict_token_arg=payload["pendingConflictToken"])
        self.assertTrue(res["staleAnswer"])
        self.assertEqual(api.writes(), [])

    def test_clear_with_empty_token_never_drops_a_queue_the_panel_did_not_show(self):
        self._enqueue("m1")
        with mock.patch.object(clockify, "resolve_auth", return_value=("k1", None, "api-key")):
            clockify.cmd_clear_pending(clockify.build_parser().parse_args(["clear-pending", "--queue-token", ""]))
        self.assertEqual(len(self._pending()), 1)
        # Another identity's queue is not displayed for this scope, so no token is issued for it.
        ops, token = clockify.pending_snapshot("w1", "someone-else", self.fp)
        self.assertEqual((ops, token), ([], ""))


class V1310QueueStoreTests(unittest.TestCase):
    """v1.3.10: failures to remove or rewrite pending.json are surfaced, never reported as success."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    BODY = V137RaceTests.BODY

    def _enqueue(self, op_id="m1"):
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": op_id, "kind": "add-manual", "localId": "local:" + op_id, "body": dict(self.BODY, description=op_id),
            "queuedAt": "2026-12-04T09:00:00Z"})

    def _clear(self, token):
        with mock.patch.object(clockify, "resolve_auth", return_value=("k1", None, "api-key")):
            return clockify.cmd_clear_pending(clockify.build_parser().parse_args(["clear-pending", "--queue-token", token]))

    @staticmethod
    def _deny_unlink_of(target):
        real_unlink = Path.unlink

        def _unlink(self_path, *a, **kw):
            if Path(self_path) == target:
                raise PermissionError(13, "Permission denied", str(self_path))
            return real_unlink(self_path, *a, **kw)

        return mock.patch.object(Path, "unlink", autospec=True, side_effect=_unlink)

    def test_clear_failure_is_reported_and_the_queue_stays_displayed(self):
        self._seed_cache()
        self._enqueue()
        token = clockify.pending_queue_token()
        with self._deny_unlink_of(clockify.pending_path()):
            payload = self._clear(token)
        self.assertIs(payload["ok"], False)
        self.assertTrue(payload["clearFailed"])
        self.assertIn("Could not clear queued changes", payload["error"])
        self.assertIn("Permission denied", payload["error"])
        self.assertNotIn("note", payload)
        self.assertEqual([o["opId"] for o in self._pending()], ["m1"])  # still queued
        self.assertEqual(payload["pendingCount"], 1)  # and still displayed, with a fresh token
        self.assertEqual(payload["pendingQueueToken"], clockify.pending_queue_token())
        # The same through the CLI entry point: ok:false JSON, not an exception or a success note.
        out = io.StringIO()
        with self._deny_unlink_of(clockify.pending_path()), mock.patch.object(sys, "stdout", out), \
             mock.patch.object(clockify, "resolve_auth", return_value=("k1", None, "api-key")):
            clockify.main(["clear-pending", "--queue-token", token])
        res = json.loads(out.getvalue())
        self.assertIs(res["ok"], False)
        self.assertEqual(res["pendingCount"], 1)

    def test_successful_clear_removes_the_queue_and_acknowledges(self):
        self._seed_cache()
        self._enqueue()
        payload = self._clear(clockify.pending_queue_token())
        self.assertIsNot(payload.get("ok"), False)
        self.assertEqual(payload["note"], "Cleared local pending queue")
        self.assertFalse(clockify.pending_path().exists())
        self.assertEqual(self._pending(), [])
        self.assertEqual(payload["pendingCount"], 0)
        self.assertEqual(payload["pendingQueueToken"], "")

    def test_queue_write_failures_are_raised_not_swallowed(self):
        real_write = clockify._write_private_json

        def _fail_pending(path, data, indent=2, durable=False):
            if path == clockify.pending_path():
                raise OSError(28, "No space left on device")
            return real_write(path, data, indent=indent, durable=durable)

        # Enqueue: the change is reported as NOT saved instead of silently lost.
        with mock.patch.object(clockify, "_write_private_json", side_effect=_fail_pending):
            with self.assertRaises(clockify.PendingStoreError) as ctx:
                self._enqueue("lost")
        self.assertIn("NOT saved", str(ctx.exception))
        self.assertEqual(self._pending(), [])
        # Flush: the op reached Clockify, but removing it from the queue failed -> surfaced, and the
        # create stays checkpointed, so the next sync lists it instead of POSTing a duplicate.
        self._enqueue("m1")
        api = FakeClockify()
        real_commit = clockify._commit_pending_update

        def _commit(*a, **kw):
            if kw.get("completed_op_id"):
                raise clockify.PendingStoreError("Could not save the local queue file (disk full)", 0)
            return real_commit(*a, **kw)

        with mock.patch.object(clockify, "_commit_pending_update", side_effect=_commit):
            with self.assertRaises(clockify.PendingStoreError) as ctx:
                self._flush(api)
        self.assertIn("reached Clockify but is still in the local queue", str(ctx.exception))
        self.assertEqual(len(api.writes("POST")), 1)
        self.assertTrue(self._pending()[0]["createAmbiguous"])
        res = self._flush(api)
        self.assertTrue(res["conflict"])
        self.assertEqual(len(api.writes("POST")), 1)  # no duplicate
        self.assertEqual(len(self._pending()[0]["createCandidates"]), 1)

    def test_account_change_is_not_saved_when_the_old_queue_cannot_be_removed(self):
        # v1.3.14: the old queue is set aside by rename (kept recoverable until the new config is
        # committed); if it cannot be set aside, the account change is not saved.
        self._enqueue()
        real_replace = os.replace

        def _replace(src, dst, *a, **kw):
            if Path(src) == clockify.pending_path():
                raise PermissionError(13, "Permission denied", str(src))
            return real_replace(src, dst, *a, **kw)

        with mock.patch.object(clockify.os, "replace", side_effect=_replace):
            with self.assertRaises(clockify.PendingStoreError):
                clockify.cmd_clear_key(clockify.build_parser().parse_args(["clear-key", *discard_queue_args()]))
        self.assertEqual(clockify.load_config().get("apiKey"), "k1")  # still connected
        self.assertEqual(len(self._pending()), 1)

    def test_panel_never_drops_the_queue_optimistically_and_pauses_auto_sync_after_failed_clear(self):
        service = (PLUGIN_DIR / "Service.qml").read_text(encoding="utf-8")
        panel = (PLUGIN_DIR / "Panel.qml").read_text(encoding="utf-8")
        clear_fn = service[service.index("function clearPending()"):]
        clear_fn = clear_fn[: clear_fn.index("\n  }\n")]
        self.assertNotIn("pendingCount", clear_fn)  # no optimistic removal before the helper confirms
        # Block state is derived from every helper payload (durable marker), not kept in panel memory.
        self.assertIn("pendingClearBlocked = payload.pendingClearBlocked === true", service)
        self.assertIn("&& !root.pendingClearBlocked", service)
        self.assertIn('if (userRetry !== undefined) cmd.push("--user-sync", "--queue-token", pendingQueueToken)', service)
        self.assertIn("clockify.pendingClearBlocked", panel)

    # ---- Durable "Clear failed" marker honoured by every replay path ----------------------------

    def _failed_clear(self):
        self._seed_cache()
        self._enqueue("m1")
        token = clockify.pending_queue_token()
        with self._deny_unlink_of(clockify.pending_path()):
            payload = self._clear(token)
        self.assertTrue(payload["clearFailed"])
        self.assertTrue(payload["pendingClearBlocked"])
        self.assertIn("will not be sent until you press Sync Now", payload["error"])
        self.assertEqual(clockify.clear_block_op_ids(), {"m1"})
        paths = clockify.clear_block_paths()
        self.assertEqual(len(paths), 2)  # persistent state dir + runtime dir, both written
        self.assertTrue(all(p.exists() for p in paths))
        self.assertTrue(any(str(p).startswith(os.environ["XDG_RUNTIME_DIR"]) for p in paths))
        return token

    def test_failed_clear_blocks_flush_before_mutation_and_the_action_is_refused(self):
        self._failed_clear()
        before = self._pending()
        api = FakeClockify()
        with self.assertRaises(clockify.ApiError) as ctx:
            V135RaceTests._run(self, api, ["start", "--description", "New"])
        self.assertEqual(ctx.exception.code, 409)
        self.assertIn(clockify.CLEAR_BLOCKED_MSG, str(ctx.exception))
        self.assertIn("this action was not run", str(ctx.exception))
        self.assertEqual(api.writes(), [])  # queue not replayed, start not sent
        self.assertEqual(self._pending(), before)
        # Background sync-pending and a status refresh do not send it either.
        res = self._flush(api)
        self.assertTrue(res["clearBlocked"])
        self.assertEqual(api.writes(), [])
        with mock.patch.object(clockify, "open_client", return_value=(api, self.ident, "api-key")):
            payload = clockify.cmd_sync_pending(clockify.build_parser().parse_args(["sync-pending"]))
        self.assertEqual(payload["httpStatus"], 409)
        self.assertTrue(payload["pendingClearBlocked"])
        self.assertEqual(api.writes(), [])

    def test_explicit_sync_now_lifts_the_block_and_replays(self):
        self._failed_clear()
        api = FakeClockify()
        with mock.patch.object(clockify, "open_client", return_value=(api, self.ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            payload = clockify.cmd_sync_pending(clockify.build_parser().parse_args(
                ["sync-pending", "--user-sync", "--queue-token", clockify.pending_queue_token()]))
        self.assertIsNot(payload.get("ok"), False)
        self.assertEqual([c[0] for c in api.writes()], ["POST"])
        self.assertEqual(self._pending(), [])
        self.assertEqual(clockify.clear_block_op_ids(), set())
        self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))

    def test_new_enqueue_after_failed_clear_stays_held_behind_the_blocked_ops(self):
        self._failed_clear()
        self._enqueue("m2")  # succeeds and is queued behind the blocked op
        self.assertEqual([o["opId"] for o in self._pending()], ["m1", "m2"])
        api = FakeClockify()
        res = self._flush(api)
        self.assertTrue(res["clearBlocked"], msg=res)
        self.assertEqual(api.writes(), [])  # nothing sent: m1 would go out at the FIFO head
        self.assertEqual([o["opId"] for o in self._pending()], ["m1", "m2"])
        payload = clockify.apply_pending_overlay({"workspaceId": "w1", "userId": "u1"}, clockify.load_config(), self.fp)
        self.assertTrue(payload["pendingClearBlocked"])
        self.assertEqual(payload["pendingCount"], 2)
        # Only the user's explicit Sync Now sends them, all of them, and lifts the hold.
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True,
                                     queue_token_arg=clockify.pending_queue_token())
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual(len(api.writes("POST")), 2)
        self.assertEqual(clockify.clear_block_op_ids(), set())

    def _strip_flags_on_disk(self):
        """Simulate a failed Clear whose clearHeld flag write also failed: only the markers remain."""
        data = json.loads(clockify.pending_path().read_text(encoding="utf-8"))
        data["ops"] = [{k: v for k, v in o.items() if k != "clearHeld"} for o in data["ops"]]
        clockify._write_private_json(clockify.pending_path(), data, indent=None)

    def test_state_dir_copy_alone_still_blocks_after_reboot(self):
        self._failed_clear()
        self._strip_flags_on_disk()
        runtime_copy = [p for p in clockify.clear_block_paths() if str(p).startswith(os.environ["XDG_RUNTIME_DIR"])][0]
        runtime_copy.unlink()  # tmpfs wiped by a reboot
        api = FakeClockify()
        self.assertTrue(self._flush(api)["clearBlocked"])
        self.assertEqual(api.writes(), [])
        # And with only the runtime copy (state dir copy lost), it still blocks too.
        state_copy = clockify.clear_block_paths()[0]
        clockify.write_clear_block(["m1"])
        state_copy.unlink()
        self.assertFalse(any(o.get("clearHeld") for o in self._pending()))
        self.assertTrue(self._flush(api)["clearBlocked"])
        self.assertEqual(api.writes(), [])

    def test_hold_stays_if_a_marker_copy_cannot_be_removed(self):
        self._failed_clear()
        api = FakeClockify()
        state_copy = clockify.clear_block_paths()[0]
        real_write = clockify._write_private_json

        def _no_release_of_state_copy(path, data, indent=2, durable=False):
            if Path(path) == state_copy:
                raise OSError(13, "Permission denied")
            return real_write(path, data, indent=indent, durable=durable)

        # v1.3.18: a copy is retired by first recording its release; one that can neither record
        # that nor be removed keeps holding.
        with self._deny_unlink_of(state_copy), \
             mock.patch.object(clockify, "_write_private_json", side_effect=_no_release_of_state_copy):
            # v1.3.12: the approved op itself is sent (the user explicitly approved exactly it) ...
            res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True,
                                         queue_token_arg=clockify.pending_queue_token())
            self.assertEqual(res["remaining"], 0, msg=res)
            self.assertEqual(len(api.writes("POST")), 1)
            self.assertTrue(state_copy.exists())
            # ... but the marker copy that could not be removed keeps holding anything queued later.
            self._enqueue("m2")
            api.calls.clear()
            res = self._flush(api)
        self.assertTrue(res["clearBlocked"])
        self.assertIn("Could not remove the failed-Clear marker", res["error"])
        self.assertEqual(api.writes(), [])

    def test_marker_only_one_copy_written_still_blocks_and_neither_fails_closed(self):
        self._seed_cache()
        self._enqueue("m1")
        real_write = clockify._write_private_json
        state_copy = clockify.clear_block_paths()[0]

        def _no_state_copy(path, data, indent=2, durable=False):
            if path in (state_copy, clockify.pending_path()):  # no flags, no state copy: runtime copy only
                raise OSError(30, "Read-only file system")
            return real_write(path, data, indent=indent, durable=durable)

        with self._deny_unlink_of(clockify.pending_path()), \
             mock.patch.object(clockify, "_write_private_json", side_effect=_no_state_copy):
            payload = self._clear(clockify.pending_queue_token())
        self.assertNotIn("could not be blocked", payload["error"])
        self.assertTrue(payload["pendingClearBlocked"])
        self.assertFalse(any(o.get("clearHeld") for o in self._pending()))
        self.assertTrue(self._flush(FakeClockify())["clearBlocked"])

    def test_successful_clear_removes_the_marker(self):
        self._failed_clear()
        self.assertEqual(self._clear(clockify.pending_queue_token())["note"], "Cleared local pending queue")
        self.assertEqual(clockify.clear_block_op_ids(), set())
        self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))

    def test_marker_survives_a_fresh_process(self):
        self._failed_clear()
        env = dict(os.environ)
        out = subprocess.run([sys.executable, str(PLUGIN_DIR / "clockify.py"), "status", "--from-cache"],
                             capture_output=True, text=True, env=env, timeout=60)
        payload = json.loads(out.stdout)
        self.assertEqual(payload["pendingCount"], 1, msg=out.stderr)
        self.assertTrue(payload["pendingClearBlocked"])
        probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import clockify; "
                                "print(clockify.clear_block_state(clockify.load_pending())[1])" % str(PLUGIN_DIR)],
                               capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(probe.stdout.strip(), "True", msg=probe.stderr)

    def test_clear_fails_closed_when_the_marker_cannot_be_written_either(self):
        self._seed_cache()
        self._enqueue("m1")
        real_write = clockify._write_private_json

        def _ro_pending(path, data, indent=2, durable=False):
            if path == clockify.pending_path():
                raise PermissionError(13, "Permission denied")
            return real_write(path, data, indent=indent, durable=durable)

        with self._deny_unlink_of(clockify.pending_path()), \
             mock.patch.object(clockify, "_write_private_json", side_effect=_ro_pending), \
             mock.patch.object(clockify, "write_clear_block", side_effect=PermissionError(13, "Permission denied")):
            payload = self._clear(clockify.pending_queue_token())
        self.assertIs(payload["ok"], False)
        self.assertIn("Automatic sync could not be blocked either", payload["error"])
        self.assertIn("may be sent on the next sync or action", payload["error"])
        self.assertFalse(payload["pendingClearBlocked"])


class V1311HoldCarryTests(unittest.TestCase):
    """v1.3.11: a failed-Clear hold survives every rewrite of the held ops, and is lifted only by a
    validated explicit sync or a Clear that confirmed the queue is gone."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _view = V135RaceTests._view
    _run = V135RaceTests._run
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)

    def _queue_local_start(self):
        self._seed_cache()
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "sL", "kind": "start", "localId": "local:L", "stopBeforeStart": False,
            "body": {"start": "2026-12-04T11:00:00Z", "description": "Retained", "billable": False, "tagIds": []},
            "queuedAt": "2026-12-04T11:00:00Z"})

    def _fail_clear(self):
        with self._deny_unlink_of(clockify.pending_path()):
            payload = self._clear(clockify.pending_queue_token())
        self.assertTrue(payload["clearFailed"])
        self.assertTrue(all(o.get("clearHeld") for o in self._pending()))
        return payload

    def _assert_held(self, api):
        before = self._pending()
        self.assertTrue(before and all(o.get("clearHeld") for o in before), msg=before)
        res = self._flush(api)
        self.assertTrue(res.get("clearBlocked"), msg=res)
        self.assertEqual(api.writes(), [])
        self.assertEqual(self._pending(), before)

    def test_stop_of_retained_local_timer_keeps_the_hold(self):
        self._queue_local_start()
        self._fail_clear()
        res = self._run(FakeClockify(), ["stop", "--expected-id", "local:L"])
        self.assertTrue(res["ok"])
        ops = self._pending()
        self.assertNotIn("sL", [o["opId"] for o in ops])  # folded: the op ID changed
        self._assert_held(FakeClockify())
        self.assertTrue(set(o["opId"] for o in ops) <= clockify.clear_block_op_ids())  # markers follow

    def test_split_of_retained_local_timer_keeps_the_hold(self):
        self._queue_local_start()
        self._fail_clear()
        res = self._run(FakeClockify(), ["split-running", "--expected-id", "local:L", "--minutes-ago", "5"])
        self.assertTrue(res["ok"])
        self._assert_held(FakeClockify())

    def test_coalesced_edit_of_a_held_op_keeps_the_hold(self):
        self._queue_local_start()
        self._fail_clear()
        self._run(FakeClockify(), ["update-running", "--description", "Renamed", "--expected-id", "local:L"])
        self._assert_held(FakeClockify())
        self._run(FakeClockify(), ["discard", "--expected-id", "local:L"])  # the user's own removal
        self.assertEqual(self._pending(), [])

    def test_marker_backup_carries_the_hold_when_flags_were_never_written(self):
        self._queue_local_start()
        clockify.write_clear_block(["sL"])  # only the external marker (pending.json was unwritable)
        self.assertFalse(any(o.get("clearHeld") for o in self._pending()))
        self._run(FakeClockify(), ["stop", "--expected-id", "local:L"])
        self._assert_held(FakeClockify())

    def test_stale_sync_or_retry_keeps_the_hold_and_a_valid_one_sends(self):
        self._queue_local_start()
        self._fail_clear()
        api = FakeClockify()
        stale_queue = clockify.pending_queue_token()
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "m2", "kind": "add-manual", "localId": "local:m2", "queuedAt": "2026-12-04T11:10:00Z",
            "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Later"}})
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True, queue_token_arg=stale_queue)
        self.assertTrue(res["clearBlocked"])
        self.assertIn("changed since it was shown", res["error"])
        self.assertEqual(api.writes(), [])
        self.assertTrue(clockify.clear_block_op_ids())
        self.assertTrue(any(o.get("clearHeld") for o in self._pending()))
        # A stale conflict answer (Retry Sync) is refused before the hold is touched.
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True, user_retry=True,
                                     expected_op="sL", conflict_token_arg="stale", queue_token_arg=clockify.pending_queue_token())
        self.assertTrue(res["staleAnswer"])
        self.assertEqual(api.writes(), [])
        self.assertTrue(clockify.clear_block_op_ids())
        self.assertTrue(any(o.get("clearHeld") for o in self._pending()))
        # The explicit sync for the queue as shown lifts the hold and sends everything.
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True,
                                     queue_token_arg=clockify.pending_queue_token())
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual(len(api.writes("POST")), 2)
        self.assertEqual(clockify.clear_block_op_ids(), set())

    def test_valid_conflict_retry_on_a_held_queue_validates_first_then_sends(self):
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Lost", "billable": False, "tagIds": []}
        clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, {
            "opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": body, "createAmbiguous": True,
            "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify()
        self.assertTrue(self._flush(api)["conflict"])
        self._seed_cache()
        self._fail_clear()
        head = self._pending()[0]
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True, user_retry=True,
                                     expected_op="m1", conflict_token_arg=clockify.conflict_token(head),
                                     queue_token_arg=clockify.pending_queue_token())
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual([c[0] for c in api.writes()], ["POST"])

    def test_clear_lifts_the_hold_only_after_the_queue_is_confirmed_gone(self):
        self._queue_local_start()
        self._fail_clear()
        with mock.patch.object(clockify, "clear_pending", side_effect=lambda: None), \
             mock.patch.object(clockify, "remove_clear_block", wraps=clockify.remove_clear_block) as lift:  # "succeeds" but the file stays
            payload = self._clear(clockify.pending_queue_token())
        lift.assert_not_called()  # never lifted, not even momentarily
        self.assertIs(payload["ok"], False)
        self.assertTrue(clockify.clear_block_op_ids())  # hold not lifted
        self.assertTrue(payload["pendingClearBlocked"])
        payload = self._clear(clockify.pending_queue_token())
        self.assertEqual(payload["note"], "Cleared local pending queue")
        self.assertEqual(clockify.clear_block_op_ids(), set())


class V1312ApprovedSetTests(unittest.TestCase):
    """v1.3.12: an explicit sync of a held queue releases and replays exactly the ops the user
    approved; anything queued or rewritten after approval stays queued and held."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)

    def _enqueue(self, op):
        return clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, op)

    def _queue_a_b_and_fail_clear(self):
        self._seed_cache()
        self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "queuedAt": "2026-12-04T09:00:00Z",
                       "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "A"}})
        self._enqueue({"opId": "B", "kind": "start", "localId": "local:B", "stopBeforeStart": False, "queuedAt": "2026-12-04T11:00:00Z",
                       "body": {"start": "2026-12-04T11:00:00Z", "description": "B", "billable": False, "tagIds": []}})
        with self._deny_unlink_of(clockify.pending_path()):
            self.assertTrue(self._clear(clockify.pending_queue_token())["clearFailed"])
        self.assertEqual([(o["opId"], o.get("clearHeld")) for o in self._pending()], [("A", True), ("B", True)])

    def _approve(self, api):
        return clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True,
                                      queue_token_arg=clockify.pending_queue_token())

    def _during_first_replay(self, action):
        real = clockify._replay_single_op
        calls = []

        def _replay(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                action()  # a concurrent local change lands after validation
            return real(*a, **kw)

        return mock.patch.object(clockify, "_replay_single_op", side_effect=_replay)

    def test_change_queued_after_approval_is_not_sent_and_stays_held(self):
        self._queue_a_b_and_fail_clear()
        api = FakeClockify()
        later = {"opId": "C", "kind": "add-manual", "localId": "local:C", "queuedAt": "2026-12-04T11:05:00Z",
                 "body": {"start": "2026-12-04T10:00:00Z", "end": "2026-12-04T10:30:00Z", "description": "C"}}
        with self._during_first_replay(lambda: self._enqueue(dict(later))):
            res = self._approve(api)
        self.assertEqual(res["synced"], 2, msg=res)
        self.assertEqual(sorted(c[2]["description"] for c in api.writes("POST")), ["A", "B"])
        self.assertTrue(res["clearBlocked"])
        self.assertIn("not part of what you approved", res["error"])
        ops = self._pending()
        self.assertEqual([(o["opId"], o.get("clearHeld")) for o in ops], [("C", True)])  # queued, hold intact
        api.calls.clear()
        self.assertTrue(self._flush(api)["clearBlocked"])  # background sync still does not send it
        self.assertEqual(api.writes(), [])

    def test_op_rewritten_after_approval_is_not_sent_and_stays_held(self):
        self._queue_a_b_and_fail_clear()
        api = FakeClockify()
        stop_b = {"opId": "x", "kind": "stop", "targetLocalId": "local:B", "end": "2026-12-04T11:30:00Z", "queuedAt": "2026-12-04T11:30:00Z"}
        with self._during_first_replay(lambda: self._enqueue(dict(stop_b))):  # folds into B -> new op ID
            res = self._approve(api)
        self.assertEqual(res["synced"], 1, msg=res)
        self.assertEqual([c[2]["description"] for c in api.writes("POST")], ["A"])  # B (rewritten) not sent
        ops = self._pending()
        self.assertEqual(len(ops), 1)
        self.assertNotEqual(ops[0]["opId"], "B")
        self.assertTrue(ops[0].get("clearHeld"))
        self.assertTrue(res["clearBlocked"])
        # Same with an in-place rewrite that keeps B's ID (coalesced edit): content differs -> not sent.
        clockify.clear_pending()
        clockify.remove_clear_block()
        self._queue_a_b_and_fail_clear()
        api = FakeClockify()
        edit_b = {"opId": "y", "kind": "update-running", "targetLocalId": "local:B", "queuedAt": "2026-12-04T11:31:00Z",
                  "body": {"description": "B renamed"}, "changes": {"description": "B renamed"}, "base": {"description": "B"}}
        with self._during_first_replay(lambda: self._enqueue(dict(edit_b))):
            res = self._approve(api)
        self.assertEqual([c[2]["description"] for c in api.writes("POST")], ["A"])
        self.assertTrue(all(o.get("clearHeld") for o in self._pending()))
        self.assertTrue(res["clearBlocked"])

    def test_happy_path_sends_the_approved_ops_and_lifts_the_hold(self):
        self._queue_a_b_and_fail_clear()
        api = FakeClockify()
        res = self._approve(api)
        self.assertEqual(res["remaining"], 0, msg=res)
        self.assertEqual([c[2]["description"] for c in api.writes("POST")], ["A", "B"])
        self.assertEqual(self._pending(), [])
        self.assertEqual(clockify.clear_block_op_ids(), set())
        self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))

    def test_retry_sync_on_a_held_conflict_is_bound_the_same_way(self):
        self._seed_cache()
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Lost", "billable": False, "tagIds": []}
        self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "body": body, "createAmbiguous": True,
                       "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify()
        self.assertTrue(self._flush(api)["conflict"])
        with self._deny_unlink_of(clockify.pending_path()):
            self.assertTrue(self._clear(clockify.pending_queue_token())["clearFailed"])
        head = self._pending()[0]
        later = {"opId": "C", "kind": "add-manual", "localId": "local:C", "queuedAt": "2026-12-04T11:05:00Z",
                 "body": {"start": "2026-12-04T10:00:00Z", "end": "2026-12-04T10:30:00Z", "description": "C"}}
        with self._during_first_replay(lambda: self._enqueue(dict(later))):
            res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True, user_retry=True,
                                         expected_op="A", conflict_token_arg=clockify.conflict_token(head),
                                         queue_token_arg=clockify.pending_queue_token())
        self.assertEqual([c[2]["description"] for c in api.writes("POST")], ["Lost"])
        self.assertEqual([(o["opId"], o.get("clearHeld")) for o in self._pending()], [("C", True)])
        self.assertTrue(res["clearBlocked"])

    def test_approved_op_rebound_by_an_earlier_approved_create_is_still_sent(self):
        self._seed_cache()
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Lost", "billable": False, "tagIds": []}
        self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "body": body, "createAmbiguous": True,
                       "preexistingIds": [], "checkpointAt": "2026-12-04T09:00:00Z", "queuedAt": "2026-12-04T09:00:00Z"})
        self._enqueue({"opId": "B", "kind": "update-entry", "entryId": "local:A", "queuedAt": "2026-12-04T09:05:00Z",
                       "body": dict(body, description="Edited"), "changes": {"description": "Edited"}, "base": {"description": "Lost"}})
        api = FakeClockify()
        self.assertTrue(self._flush(api)["conflict"])
        with self._deny_unlink_of(clockify.pending_path()):
            self.assertTrue(self._clear(clockify.pending_queue_token())["clearFailed"])
        head = self._pending()[0]
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True, user_retry=True,
                                     expected_op="A", conflict_token_arg=clockify.conflict_token(head),
                                     queue_token_arg=clockify.pending_queue_token())
        self.assertEqual(res["remaining"], 0, msg=res)  # B's entryId was rebound by A's commit, still approved
        self.assertEqual([c[0] for c in api.writes()], ["POST", "PUT"])
        self.assertEqual(list(api.entries.values())[0]["description"], "Edited")

    def test_enqueue_and_replay_share_the_sync_lock(self):
        entered = []
        real = clockify._sync_lock

        @contextlib.contextmanager
        def _spy():
            entered.append(1)
            with real():
                yield

        with mock.patch.object(clockify, "_sync_lock", _spy):
            self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "queuedAt": "2026-12-04T09:00:00Z",
                           "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "A"}})
        self.assertEqual(entered, [1])



class V1313TransitionTests(unittest.TestCase):
    """v1.3.13: a workspace switch / key change / Clear Key never reports completion while a replay
    could still send a request with the old credential or workspace."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending

    ENTRY = {"id": "srv-1", "description": "Old", "billable": False, "tagIds": [],
             "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}

    def _enqueue(self, op, config=None):
        return clockify.enqueue_pending_op(config or clockify.load_config(), self.ident, self.fp, op)

    def _queue_edit_then_create(self):
        self._seed_cache()
        self._enqueue({"opId": "E", "kind": "update-entry", "entryId": "srv-1", "queuedAt": "2026-12-04T09:10:00Z",
                       "changes": {"description": "Edited"}, "base": {"description": "Old"}})
        self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "queuedAt": "2026-12-04T09:20:00Z",
                       "body": {"start": "2026-12-04T10:00:00Z", "end": "2026-12-04T10:30:00Z", "description": "A"}})
        self.assertEqual([o["opId"] for o in self._pending()], ["E", "A"])

    def _switch(self, workspace="w2"):
        new_api = FakeClockify()
        with mock.patch.object(clockify, "Api", return_value=new_api), \
             mock.patch.object(clockify, "open_client", return_value=(new_api, clockify.Identity("u1", workspace, "Tester"), "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            return clockify.cmd_switch_workspace(clockify.build_parser().parse_args(["switch-workspace", "--workspace", workspace]))

    def _clear_key(self):
        return clockify.cmd_clear_key(clockify.build_parser().parse_args(["clear-key"]))

    def _transition_during_replay_preparation(self, transition):
        """Replay blocks inside its first op's preparation GET; the transition runs meanwhile."""
        import threading
        self._queue_edit_then_create()
        api = FakeClockify([self.ENTRY])
        log = []
        in_prep, release = threading.Event(), threading.Event()
        real_call = api.call

        def _call(method, path, body=None, params=None, no_resend=False):
            log.append(("request", method, path, clockify.load_config().get("apiKey"), clockify.load_config().get("workspaceId")))
            if method == "GET" and path.endswith("/time-entries/srv-1") and not in_prep.is_set():
                in_prep.set()
                release.wait(5)
            return real_call(method, path, body=body, params=params, no_resend=no_resend)

        api.call = _call
        results = {}

        def _replay():
            results["replay"] = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key")

        def _transition():
            try:
                results["transition"] = transition()
            finally:
                log.append(("transition-returned",))

        replay_thread = threading.Thread(target=_replay)
        replay_thread.start()
        self.assertTrue(in_prep.wait(5))
        transition_thread = threading.Thread(target=_transition)
        transition_thread.start()
        transition_thread.join(0.4)
        self.assertTrue(transition_thread.is_alive(), msg="transition finished while a replay op was mid-preparation")
        self.assertNotIn(("transition-returned",), log)
        release.set()
        replay_thread.join(5)
        transition_thread.join(5)
        self.assertFalse(replay_thread.is_alive() or transition_thread.is_alive())
        returned_at = log.index(("transition-returned",))
        # Every request (all made with the old key/workspace) happened before the transition returned.
        self.assertTrue(all(entry[0] == "request" for entry in log[:returned_at]), msg=log)
        self.assertEqual(log[returned_at + 1:], [], msg=log)
        self.assertTrue(all(entry[3] == "k1" and entry[4] == "w1" for entry in log[:returned_at]), msg=log)
        self.assertEqual(results["replay"]["remaining"], 0, msg=results)
        self.assertEqual([c[0] for c in api.writes()], ["PUT", "POST"])
        return results

    def test_switch_during_replay_preparation_waits_and_no_old_workspace_request_follows(self):
        results = self._transition_during_replay_preparation(self._switch)
        self.assertEqual(results["transition"]["note"], "Workspace switched")
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")
        self.assertFalse(clockify.pending_path().exists())

    def test_clear_key_during_replay_waits_and_no_old_key_request_follows(self):
        results = self._transition_during_replay_preparation(self._clear_key)
        self.assertEqual(results["transition"]["note"], "Disconnected")
        self.assertNotIn("apiKey", clockify.load_config())
        self.assertFalse(clockify.pending_path().exists())

    def test_replay_captured_before_a_completed_transition_sends_nothing(self):
        self._seed_cache()
        stale_config = clockify.load_config()  # captured by a replay process before it took the lock
        self._switch("w2")
        self._switch("w1")  # back in the same workspace: new generation, old queue dropped
        self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "queuedAt": "2026-12-04T09:20:00Z",
                       "body": {"start": "2026-12-04T10:00:00Z", "end": "2026-12-04T10:30:00Z", "description": "A"}})
        api = FakeClockify()
        with self.assertRaises(clockify.ApiError) as ctx:
            clockify.flush_pending(stale_config, api, self.ident, "api-key")
        self.assertEqual(str(ctx.exception), clockify.ACCOUNT_CHANGED_REPLAY_MSG)
        self.assertEqual(api.calls, [])
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])  # left queued for the new generation
        # The same stale capture via a flush-before-mutation is refused too (the mutation is not run).
        with self.assertRaises(clockify.ApiError):
            clockify._flush_before_mutation(stale_config, api, self.ident, "api-key", self.fp)
        self.assertEqual(api.calls, [])

    def test_generation_change_between_ops_stops_before_the_next_request(self):
        self._queue_edit_then_create()
        api = FakeClockify([self.ENTRY])
        real_commit = clockify._commit_pending_update

        def _commit_then_bump(*a, **kw):
            # The generation moves on right after op E is committed (a writer that bypassed the
            # lock): the per-op re-check must stop before op A's request.
            out = real_commit(*a, **kw)
            cfg = clockify.load_config()
            cfg["authEpoch"] = "bumped"
            clockify.save_config(cfg)
            return out

        with mock.patch.object(clockify, "_commit_pending_update", side_effect=_commit_then_bump):
            res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key")
        self.assertTrue(res.get("accountChanged"), msg=res)
        self.assertEqual((res["synced"], res["remaining"]), (1, 1))
        self.assertEqual(res["error"], clockify.ACCOUNT_CHANGED_REPLAY_MSG)
        self.assertEqual([c[0] for c in api.writes()], ["PUT"])  # op A's POST never sent
        # A is still in the file, stamped with the old generation (so hidden from the new one, v1.3.14).
        raw = json.loads(clockify._read_pending_bytes())
        self.assertEqual([o["opId"] for o in raw["ops"]], ["A"])
        self.assertEqual(self._pending(), [])

    def _hold_sync_lock(self):
        import threading
        held, done = threading.Event(), threading.Event()

        def _holder():
            with clockify._sync_lock():
                held.set()
                done.wait(5)

        thread = threading.Thread(target=_holder)
        thread.start()
        self.assertTrue(held.wait(5))
        self.addCleanup(thread.join, 5)
        self.addCleanup(done.set)
        return done

    def _state_bytes(self):
        return (clockify.config_path().read_bytes(), clockify._read_pending_bytes())

    def test_transition_that_times_out_waiting_fails_and_changes_nothing(self):
        self._queue_edit_then_create()
        before = self._state_bytes()
        self._hold_sync_lock()  # a replay is still sending
        identity = mock.patch.object(clockify, "identity", return_value=clockify.Identity("u2", "w9", "Other"))
        api_cls = mock.patch.object(clockify, "Api", return_value=FakeClockify())
        with mock.patch.object(clockify, "TRANSITION_LOCK_TIMEOUT", 0.2), identity, api_cls, \
             mock.patch.object(clockify, "_discover_desktop_access_token", return_value="tok"), \
             mock.patch.object(clockify, "snapshot", side_effect=AssertionError("must not proceed")), \
             mock.patch.object(clockify, "open_client", side_effect=AssertionError("must not proceed")):
            for argv in (["clear-key"], ["switch-workspace", "--workspace", "w2"], ["connect-desktop"]):
                with self.assertRaises(clockify.SyncBusyError, msg=argv):
                    clockify.build_parser().parse_args(argv).handler(clockify.build_parser().parse_args(argv))
                self.assertEqual(self._state_bytes(), before, msg=argv)
            with mock.patch.object(sys, "stdin", io.StringIO("k2\n")), self.assertRaises(clockify.SyncBusyError):
                clockify.cmd_set_key(clockify.build_parser().parse_args(["set-key"]))
            self.assertEqual(self._state_bytes(), before)
            # Reported visibly through the helper's normal error payload; still connected.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                clockify.main(["clear-key"])
            payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], clockify.SYNC_BUSY_MSG)
        self.assertEqual(payload["httpStatus"], 409)
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["pendingCount"], 2)
        self.assertEqual(self._state_bytes(), before)

    def test_every_transition_takes_the_sync_lock_with_a_timeout(self):
        seen = []
        real = clockify._sync_lock

        @contextlib.contextmanager
        def _spy(timeout=None):
            seen.append(timeout)
            with real(timeout=timeout):
                yield

        with mock.patch.object(clockify, "_sync_lock", _spy), \
             mock.patch.object(clockify, "identity", return_value=clockify.Identity("u1", "w1", "Tester")), \
             mock.patch.object(clockify, "Api", return_value=FakeClockify()), \
             mock.patch.object(clockify, "_discover_desktop_access_token", return_value="tok"), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            self._switch("w2")
            with mock.patch.object(sys, "stdin", io.StringIO("k1\n")):
                clockify.cmd_set_key(clockify.build_parser().parse_args(["set-key"]))
            clockify.cmd_connect_desktop(clockify.build_parser().parse_args(["connect-desktop"]))
            self._clear_key()
        self.assertEqual(seen, [clockify.TRANSITION_LOCK_TIMEOUT] * 4)



class ScopedFakeClockify(FakeClockify):
    """FakeClockify that, like Api.call, re-checks the bound account scope before every request."""

    def call(self, method, path, body=None, params=None, no_resend=False):
        clockify._check_request_scope()
        return super().call(method, path, body=body, params=params, no_resend=no_resend)


class V1313UserWriteTests(unittest.TestCase):
    """v1.3.13: user-started writes run under the sync lock too, bound to the account generation and
    workspace they read; a transition never completes while one could still send."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _view = V135RaceTests._view
    _pending = V135RaceTests._pending
    _switch = V1313TransitionTests._switch
    _clear_key = V1313TransitionTests._clear_key
    _hold_sync_lock = V1313TransitionTests._hold_sync_lock

    RUN = {"id": "srv-A", "description": "Mine", "projectId": "p1", "billable": False, "tagIds": [],
           "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
    ENTRY = {"id": "e1", "description": "Old", "projectId": "p1", "billable": False, "tagIds": [],
             "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}

    def _client_from_config(self, api):
        """open_client stand-in that, like the real one, uses whatever config the command read."""

        def _open(config, force_identity=False):
            if not config.get("apiKey"):
                return None, None, ""
            return api, clockify.Identity("u1", str(config.get("workspaceId") or ""), "Tester"), "api-key"

        return mock.patch.object(clockify, "open_client", side_effect=_open)

    def _cmd(self, api, argv):
        with self._client_from_config(api), \
             mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}):
            return clockify.build_parser().parse_args(argv).handler(clockify.build_parser().parse_args(argv))

    def _edit_argv(self, description="Renamed"):
        view = self._view(self.ENTRY)
        return ["update-entry", "--id", "e1", "--description", description, "--project", "p1", "--task", "",
                "--tags", "", "--no-billable", "--date", view["dateIso"], "--start", view["startLocal"], "--end", view["endLocal"]]

    def _transition_during_write(self, api, argv, block_path, transition):
        import threading
        log = []
        in_prep, release = threading.Event(), threading.Event()
        real_call = api.call

        def _call(method, path, body=None, params=None, no_resend=False):
            cfg = clockify.load_config()
            log.append(("request", method, path, cfg.get("apiKey"), cfg.get("workspaceId")))
            if method == "GET" and path.endswith(block_path) and not in_prep.is_set():
                in_prep.set()
                release.wait(5)
            return real_call(method, path, body=body, params=params, no_resend=no_resend)

        api.call = _call
        results = {}
        with self._client_from_config(api), \
             mock.patch.object(clockify, "fast_mutation_snapshot", return_value={"ok": True, "configured": True}), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):

            def _write():
                results["write"] = clockify.build_parser().parse_args(argv).handler(clockify.build_parser().parse_args(argv))

            def _transition():
                try:
                    results["transition"] = transition()
                finally:
                    log.append(("transition-returned",))

            writer = threading.Thread(target=_write)
            writer.start()
            self.assertTrue(in_prep.wait(5))
            other = threading.Thread(target=_transition)
            other.start()
            other.join(0.4)
            self.assertTrue(other.is_alive(), msg="transition finished while a user write was mid-sequence")
            release.set()
            writer.join(5)
            other.join(5)
            self.assertFalse(writer.is_alive() or other.is_alive())
        returned_at = log.index(("transition-returned",))
        self.assertEqual(log[returned_at + 1:], [], msg=log)
        self.assertTrue(all(e[0] == "request" and e[3] == "k1" and e[4] == "w1" for e in log[:returned_at]), msg=log)
        return results

    def test_direct_stop_racing_a_switch_sends_nothing_after_the_switch_returns(self):
        self._seed_cache(running=self._view(self.RUN))
        api = ScopedFakeClockify([self.RUN])
        res = self._transition_during_write(api, ["stop", "--expected-id", "srv-A"], "/user/u1/time-entries", self._switch)
        self.assertTrue(res["write"]["ok"])
        self.assertEqual([(c[0], c[1]) for c in api.writes()], [("PUT", "/workspaces/w1/time-entries/srv-A")])
        self.assertEqual(res["transition"]["note"], "Workspace switched")
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")

    def test_direct_edit_racing_clear_key_sends_nothing_after_it_returns(self):
        self._seed_cache(recent=[self._view(self.ENTRY)])
        api = ScopedFakeClockify([self.ENTRY])
        res = self._transition_during_write(api, self._edit_argv(), "/time-entries/e1", self._clear_key)
        self.assertEqual([(c[0], c[1]) for c in api.writes()], [("PUT", "/workspaces/w1/time-entries/e1")])
        self.assertEqual(res["transition"]["note"], "Disconnected")
        self.assertNotIn("apiKey", clockify.load_config())

    def test_write_started_after_a_transition_uses_the_new_scope_only(self):
        self._seed_cache(recent=[self._view(self.ENTRY)])
        self._clear_key()
        api = ScopedFakeClockify([self.ENTRY])
        res = self._cmd(api, self._edit_argv())
        self.assertFalse(res.get("configured"))
        self.assertEqual(api.calls, [])

    def test_generation_change_inside_a_write_sequence_refuses_the_next_request(self):
        self._seed_cache(running=self._view(self.RUN))
        api = ScopedFakeClockify([self.RUN])
        orig_te = clockify.time_entries

        def _te_then_bump(ident, a, params, hydrated=True):
            res = orig_te(ident, a, params, hydrated)
            cfg = clockify.load_config()  # a writer that bypassed the lock replaces the generation
            cfg["authEpoch"] = "bumped"
            clockify.save_config(cfg)
            return res

        with mock.patch.object(clockify, "time_entries", side_effect=_te_then_bump):
            with self.assertRaises(clockify.ApiError) as ctx:
                self._cmd(api, ["stop", "--expected-id", "srv-A"])
        self.assertEqual(str(ctx.exception), clockify.ACCOUNT_CHANGED_WRITE_MSG)
        self.assertEqual(api.writes(), [])
        self.assertEqual(self._pending(), [])  # reported, not queued

    def test_real_api_call_checks_the_bound_scope_before_any_transport(self):
        api = clockify.Api("k1", "X-Api-Key", "", auth_source="api-key", config={}, addresses=[], ssl_context=object())
        stale = dict(clockify.load_config(), authEpoch="old")
        with clockify._requests_bound_to(stale):
            for method in ("PUT", "GET"):
                with self.assertRaises(clockify.ApiError) as ctx:
                    api.call(method, "/workspaces/w1/time-entries/x", body={})
                self.assertEqual(str(ctx.exception), clockify.ACCOUNT_CHANGED_WRITE_MSG)
        with clockify._requests_bound_to(clockify.load_config()):
            with self.assertRaises(clockify.ApiError) as ctx:
                api.call("PUT", "/workspaces/w1/time-entries/x", body={})
            self.assertNotEqual(str(ctx.exception), clockify.ACCOUNT_CHANGED_WRITE_MSG)  # passed the check

    def test_every_user_write_command_is_locked_and_bound(self):
        writers = ["start", "stop", "discard", "split-running", "update-running", "add-manual", "continue-entry",
                   "duplicate-entry", "update-entry", "delete-entry", "create-project", "archive-project",
                   "delete-project", "create-task", "update-task-status", "delete-task", "create-tag", "delete-tag",
                   "create-client", "delete-client"]
        parser = clockify.build_parser()
        sub = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
        for name in writers:
            handler = sub.choices[name].get_default("handler")
            self.assertTrue(hasattr(handler, "__wrapped__"), msg=name)  # wrapped by _user_write
        for name in ("status", "export-csv", "set-config", "sync-pending", "clear-pending"):
            self.assertFalse(hasattr(sub.choices[name].get_default("handler"), "__wrapped__"), msg=name)

    def test_write_that_times_out_waiting_reports_and_sends_nothing(self):
        self._seed_cache(running=self._view(self.RUN))
        api = ScopedFakeClockify([self.RUN])
        before = (clockify.config_path().read_bytes(), clockify._read_pending_bytes())
        self._hold_sync_lock()
        with mock.patch.object(clockify, "MUTATION_LOCK_TIMEOUT", 0.2), \
             mock.patch.object(clockify, "open_client", side_effect=AssertionError("must not read the credential")):
            with self.assertRaises(clockify.SyncBusyError):
                clockify.cmd_stop(clockify.build_parser().parse_args(["stop", "--expected-id", "srv-A"]))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                clockify.main(["update-entry", "--id", "e1", "--description", "x"])
            payload = json.loads(out.getvalue())
        self.assertEqual(api.calls, [])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], clockify.SYNC_BUSY_MSG)
        self.assertEqual(payload["httpStatus"], 409)
        self.assertTrue(payload["configured"])
        self.assertEqual((clockify.config_path().read_bytes(), clockify._read_pending_bytes()), before)

    def _in_thread(self, fn):
        import threading
        box = {}

        def _run():
            try:
                box["result"] = fn()
            except BaseException as error:  # surfaced below
                box["error"] = error

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), msg="deadlock: the write did not finish")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def test_write_with_a_queued_flush_and_checkpoints_does_not_deadlock(self):
        self._seed_cache(running=self._view(self.RUN))
        clockify.enqueue_pending_op(clockify.load_config(), clockify.Identity("u1", "w1", "Tester"), self.fp, {
            "opId": "A", "kind": "add-manual", "localId": "local:A", "queuedAt": "2026-12-04T09:00:00Z",
            "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "A"}})
        api = ScopedFakeClockify([self.RUN])
        # stop: flush-before-mutation (re-enters the lock, replays A with its create checkpoint) then the stop.
        res = self._in_thread(lambda: self._cmd(api, ["stop", "--expected-id", "srv-A"]))
        self.assertTrue(res["ok"])
        self.assertEqual([c[0] for c in api.writes()], ["POST", "PUT"])
        self.assertEqual(self._pending(), [])
        # start: checkpointed create (sync lock + strict checkpoint write) inside the locked command.
        api.calls.clear()
        self._in_thread(lambda: self._cmd(api, ["start", "--description", "Next"]))
        self.assertEqual([c[0] for c in api.writes()], ["POST"])
        # 429 on a stop queues it (enqueue re-enters the lock) without deadlocking.
        api.calls.clear()
        api.hooks["PUT"] = lambda *a: (_ for _ in ()).throw(clockify.ApiError("Rate limited", 429))
        self._in_thread(lambda: self._cmd(api, ["stop"]))
        self.assertEqual([o["kind"] for o in self._pending()], ["stop"])

    def test_stale_read_after_a_switch_is_not_written_back(self):
        self._seed_cache()
        stale_sig = clockify._auth_signature(clockify.load_config())
        self._switch("w2")
        clockify.save_cache({"configured": True, "userId": "u1", "workspaceId": "w1", "workspaceName": "Main",
                             "recentEntries": [], "loadedStartDate": "2026-12-01"},
                            expected_auth_sig=stale_sig, auth_fingerprint=self.fp)
        self.assertEqual(clockify.load_cache("w1", user_id="u1", auth_fingerprint=self.fp), {})



class _Crash(BaseException):
    """Simulated process death at a precise point (not caught by any except OSError/ApiError)."""


class V1314TransitionArchiveTests(unittest.TestCase):
    """v1.3.14: an account transition keeps the old queue recoverable (renamed to an archive stamped
    with the old scope) until the new config is durably committed; failures restore it exactly and
    crashes are settled by scope on the next command."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _enqueue = V1312ApprovedSetTests._enqueue
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)
    _queue_a_b_and_fail_clear = V1312ApprovedSetTests._queue_a_b_and_fail_clear

    def _files(self):
        paths = [clockify.config_path(), clockify.pending_path(), clockify.cache_path()] + clockify.clear_block_paths()
        return {str(p): (p.read_bytes() if p.exists() else None) for p in paths}

    def _leftovers(self):
        found = [clockify._archive_path(p) for p in clockify._queue_state_paths() if clockify._archive_path(p).exists()]
        if clockify.transition_manifest_path().exists():
            found.append(clockify.transition_manifest_path())
        return found

    def _held_queue(self):
        self._queue_a_b_and_fail_clear()  # queue A, B + clearHeld flags + both marker copies
        self.assertTrue(all(p.exists() for p in clockify.clear_block_paths()))
        self.assertTrue(clockify.cache_path().exists())

    def _transitions(self):
        parse = clockify.build_parser().parse_args
        ident = clockify.Identity("u2", "w9", "Other")

        def _set_key():
            with mock.patch.object(sys, "stdin", io.StringIO("k2\n")):
                return clockify.cmd_set_key(parse(["set-key", *discard_queue_args()]))

        return {
            "switch": lambda: clockify.cmd_switch_workspace(parse(["switch-workspace", "--workspace", "w2", *discard_queue_args()])),
            "set-key": _set_key,
            "connect": lambda: clockify.cmd_connect_desktop(parse(["connect-desktop", *discard_queue_args()])),
            "clear-key": lambda: clockify.cmd_clear_key(parse(["clear-key", *discard_queue_args()])),
        }, ident

    @contextlib.contextmanager
    def _offline(self, ident):
        with mock.patch.object(clockify, "identity", return_value=ident), \
             mock.patch.object(clockify, "Api", return_value=FakeClockify()), \
             mock.patch.object(clockify, "_discover_desktop_access_token", return_value="tok"), \
             mock.patch.object(clockify, "open_client", return_value=(FakeClockify(), ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            yield

    def _recover_via_next_command(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            clockify.main(["set-config"])  # any command settles an interrupted transition first
        return json.loads(out.getvalue())

    # ---- config save fails -> old config active, queue fully intact ------------------------------

    def test_config_save_failure_in_every_transition_keeps_old_config_and_full_queue(self):
        transitions, ident = self._transitions()
        for name, run in transitions.items():
            with self.subTest(name):
                clockify.clear_pending()
                clockify.remove_clear_block()
                self._held_queue()
                before = self._files()
                with self._offline(ident), \
                     mock.patch.object(clockify, "save_config", side_effect=OSError(28, "No space left on device")):
                    with self.assertRaises(clockify.PendingStoreError) as ctx:
                        run()
                self.assertIn("your queued changes are kept", str(ctx.exception))
                self.assertEqual(self._files(), before)  # config, queue, both markers and cache unchanged
                self.assertEqual(self._leftovers(), [])
                self.assertEqual([(o["opId"], o.get("clearHeld")) for o in self._pending()], [("A", True), ("B", True)])

    def test_write_that_fails_after_the_rename_took_effect_counts_as_committed_once_durable(self):
        self._held_queue()
        real_save = clockify.save_config

        def _save(cfg, durable=False):  # rename takes effect, then the directory fsync fails once
            with mock.patch.object(clockify, "_fsync_dir", side_effect=OSError(5, "Input/output error")):
                return real_save(cfg, durable=durable)

        transitions, ident = self._transitions()
        with self._offline(ident), mock.patch.object(clockify, "save_config", side_effect=_save):
            transitions["switch"]()  # the settle step fsyncs the config again; that succeeds
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")
        self.assertFalse(clockify.pending_path().exists())  # discarded with the old workspace, as before
        self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))
        self.assertFalse(clockify.cache_path().exists())  # invalidated after the commit
        self.assertEqual(self._leftovers(), [])

    def test_successful_transition_discards_old_queue_only_after_commit(self):
        self._held_queue()
        order = []
        real_save, real_discard = clockify.save_config, clockify._discard_archived_queue

        def _save(cfg, durable=False):
            order.append(("save", durable, clockify.pending_path().exists(), clockify._archive_path(clockify.pending_path()).exists()))
            return real_save(cfg, durable=durable)

        def _discard():
            order.append(("discard",))
            return real_discard()

        transitions, ident = self._transitions()
        with self._offline(ident), mock.patch.object(clockify, "save_config", side_effect=_save), \
             mock.patch.object(clockify, "_discard_archived_queue", side_effect=_discard):
            transitions["clear-key"]()
        # queue set aside (archived, not deleted) when the config is durably saved; deleted afterwards
        self.assertIn(("save", True, False, True), order)
        self.assertLess(order.index(("save", True, False, True)), len(order) - 1)
        self.assertEqual(order[-1], ("discard",))
        self.assertNotIn("apiKey", clockify.load_config())
        self.assertEqual(self._leftovers(), [])
        self.assertFalse(clockify.pending_path().exists())

    # ---- crash at each point -> settled by scope on the next command -----------------------------

    def _crash_during(self, name, **patches):
        transitions, ident = self._transitions()
        with self._offline(ident), contextlib.ExitStack() as stack:
            for attr, side_effect in patches.items():
                target = clockify.os if attr == "replace" else clockify
                stack.enter_context(mock.patch.object(target, attr, side_effect=side_effect))
            with self.assertRaises(_Crash):
                transitions[name]()

    def _assert_restored(self, before):
        after = self._files()
        for key, value in before.items():
            if key != str(clockify.config_path()):
                self.assertEqual(after[key], value, msg=key)
        self.assertEqual(clockify.load_config(), json.loads(before[str(clockify.config_path())]))
        self.assertEqual(self._leftovers(), [])

    def test_crash_before_the_config_commit_restores_the_old_queue(self):
        self._held_queue()
        before = self._files()
        self._crash_during("switch", save_config=_Crash())
        self.assertFalse(clockify.pending_path().exists())  # set aside (archive + manifest)
        self.assertTrue(clockify.transition_manifest_path().exists())
        self.assertTrue(self._recover_via_next_command()["ok"])
        self._assert_restored(before)
        self.assertEqual([(o["opId"], o.get("clearHeld")) for o in self._pending()], [("A", True), ("B", True)])

    def test_crash_part_way_through_setting_aside_restores_everything(self):
        self._held_queue()
        before = self._files()
        real_replace = os.replace
        marker = clockify.clear_block_paths()[0]

        def _replace(src, dst, *a, **kw):
            if Path(src) == marker:  # pending.json already archived, marker copies not yet
                raise _Crash()
            return real_replace(src, dst, *a, **kw)

        self._crash_during("set-key", replace=_replace)
        self.assertFalse(clockify.pending_path().exists())
        self._recover_via_next_command()
        self._assert_restored(before)

    def test_crash_after_manifest_before_any_rename_leaves_the_queue_untouched(self):
        self._held_queue()
        before = self._files()
        real_replace = os.replace

        def _replace(src, dst, *a, **kw):
            if Path(src) == clockify.pending_path():
                raise _Crash()
            return real_replace(src, dst, *a, **kw)

        self._crash_during("connect", replace=_replace)
        self.assertTrue(clockify.transition_manifest_path().exists())
        self._recover_via_next_command()
        self._assert_restored(before)

    def test_crash_after_the_commit_discards_the_archive_and_never_replays_it(self):
        self._held_queue()
        real_save = clockify.save_config

        def _save_then_die(cfg, durable=False):
            real_save(cfg, durable=durable)
            raise _Crash()

        self._crash_during("set-key", save_config=_save_then_die)
        self.assertEqual(clockify.load_config()["apiKey"], "k2")
        self.assertTrue(clockify._archive_path(clockify.pending_path()).exists())
        self._recover_via_next_command()
        self.assertEqual(self._leftovers(), [])
        self.assertFalse(clockify.pending_path().exists())
        self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))
        # Nothing of the old account is replayed under the new one.
        new_fp = clockify._credential_fingerprint("k2", "api-key")
        api = FakeClockify()
        api.credential = "k2"
        res = clockify.flush_pending(clockify.load_config(), api, clockify.Identity("u2", "w9", "Other"), "api-key")
        self.assertEqual((res["synced"], res["remaining"]), (0, 0))
        self.assertEqual(api.calls, [])
        self.assertEqual(clockify.load_pending("w9", user_id="u2", auth_fingerprint=new_fp), [])

    def test_next_transition_settles_an_interrupted_one_before_archiving(self):
        self._held_queue()
        before = self._files()
        self._crash_during("clear-key", save_config=_Crash())
        transitions, ident = self._transitions()
        with self._offline(ident), mock.patch.object(clockify, "save_config", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(clockify.PendingStoreError):
                transitions["switch"]()  # restores the first archive, then archives + restores again
        self._assert_restored(before)

    def test_orphan_archive_from_a_committed_transition_is_never_restored(self):
        self._seed_cache()
        orphan = clockify._archive_path(clockify.pending_path())
        orphan.write_text(json.dumps({"version": 1, "workspaceId": "w1", "userId": "u1", "authFingerprint": self.fp,
                                      "ops": [{"opId": "OLD", "kind": "add-manual", "localId": "local:OLD", "body": {}}]}))
        # No current queue: a failed transition must not "restore" the orphan as if it were ours.
        transitions, ident = self._transitions()
        with self._offline(ident), mock.patch.object(clockify, "save_config", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(clockify.PendingStoreError):
                transitions["clear-key"]()
        self.assertFalse(clockify.pending_path().exists())
        self.assertEqual(self._pending(), [])
        self.assertFalse(orphan.exists())

    def test_queue_stamped_with_another_generation_is_never_shown_or_replayed(self):
        self._seed_cache()
        self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "queuedAt": "2026-12-04T09:00:00Z",
                       "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "A"}})
        raw = json.loads(clockify._read_pending_bytes())
        self.assertEqual(raw["authEpoch"], str(clockify.load_config().get("authEpoch") or ""))  # stamped
        raw["authEpoch"] = "an-older-generation"
        clockify.pending_path().write_text(json.dumps(raw))
        self.assertEqual(self._pending(), [])
        api = FakeClockify()
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key")
        self.assertEqual(res["synced"], 0)
        self.assertEqual(api.calls, [])



class V1315DurabilityTests(unittest.TestCase):
    """v1.3.15: transition recovery decides only from a positively read config and never deletes the
    archived queue before the new config is durable; a write answered 2xx with an unreadable body is
    an unconfirmed outcome; private files are never written through a link."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    _run = V135RaceTests._run
    _confirm_listed_candidate = V135RaceTests._confirm_listed_candidate
    _enqueue = V1312ApprovedSetTests._enqueue
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)
    _queue_a_b_and_fail_clear = V1312ApprovedSetTests._queue_a_b_and_fail_clear
    _files = V1314TransitionArchiveTests._files
    _leftovers = V1314TransitionArchiveTests._leftovers
    _held_queue = V1314TransitionArchiveTests._held_queue
    _transitions = V1314TransitionArchiveTests._transitions
    _offline = V1314TransitionArchiveTests._offline
    _recover_via_next_command = V1314TransitionArchiveTests._recover_via_next_command
    _crash_during = V1314TransitionArchiveTests._crash_during
    _assert_restored = V1314TransitionArchiveTests._assert_restored

    # ---- Finding 1: recovery from a positively read config only ----------------------------------

    def _crash_before_commit(self, name="switch"):
        self._held_queue()
        before = self._files()
        self._crash_during(name, save_config=_Crash())
        archive = clockify._archive_path(clockify.pending_path())
        self.assertTrue(archive.exists())
        return before, archive, archive.read_bytes()

    def _assert_kept(self, archive, archived_bytes, result):
        self.assertFalse(result["ok"], msg=result)
        self.assertIn("could not be settled", result["error"])
        self.assertIn("kept", result["error"])
        self.assertEqual(archive.read_bytes(), archived_bytes)  # the only copy of the old queue
        self.assertTrue(clockify.transition_manifest_path().exists())

    def test_unreadable_config_during_recovery_keeps_the_archive(self):
        before, archive, archived = self._crash_before_commit()
        real_read = clockify._read_state_bytes

        def _read(path, *a, **kw):  # the helper's one state-file reader fails for this path
            if Path(path) == clockify.config_path():
                raise clockify.StateFileError("%s cannot be opened (Permission denied)" % path, 0)
            return real_read(path, *a, **kw)

        with mock.patch.object(clockify, "_read_state_bytes", side_effect=_read):
            self._assert_kept(archive, archived, self._recover_via_next_command())
            self._assert_kept(archive, archived, self._recover_via_next_command())  # still refused, still kept
        self.assertTrue(self._recover_via_next_command()["ok"])  # readable again: settled from it
        self._assert_restored(before)
        self.assertEqual([o["opId"] for o in self._pending()], ["A", "B"])

    def test_corrupt_config_during_recovery_keeps_the_archive(self):
        before, archive, archived = self._crash_before_commit("set-key")
        good = clockify.config_path().read_bytes()
        clockify.config_path().write_text("{not json", encoding="utf-8")
        self._assert_kept(archive, archived, self._recover_via_next_command())
        clockify.config_path().write_bytes(good)
        self.assertTrue(self._recover_via_next_command()["ok"])
        self._assert_restored(before)

    def _assert_set_aside(self, archive, archived_bytes, result):
        """v1.3.16: not provable either way -> moved to its set-aside name (never deleted), commands run."""
        self.assertTrue(result["ok"], msg=result)
        self.assertFalse(archive.exists())
        self.assertFalse(clockify.transition_manifest_path().exists())
        self.assertEqual(clockify._set_aside_path(clockify.pending_path()).read_bytes(), archived_bytes)
        self.assertEqual(result["setAsideCount"], 2)
        self.assertTrue(result["setAsideToken"])
        return result

    def test_missing_config_when_one_existed_sets_the_archive_aside(self):
        _, archive, archived = self._crash_before_commit("clear-key")
        clockify.config_path().unlink()
        self._assert_set_aside(archive, archived, self._recover_via_next_command())

    def test_config_with_neither_scope_sets_the_archive_aside(self):
        _, archive, archived = self._crash_before_commit()
        clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "someone-else"})
        self._assert_set_aside(archive, archived, self._recover_via_next_command())

    def test_transition_failing_while_unreadable_never_deletes_the_queue(self):
        self._held_queue()
        queue = clockify.pending_path().read_bytes()
        real_save, real_read = clockify.save_config, clockify._read_state_bytes
        broken = []

        def _save(cfg, durable=False):
            broken.append(True)  # from here on the config cannot be read back
            raise OSError(5, "Input/output error")

        def _read(path, *a, **kw):  # the helper's one state-file reader fails for this path
            if broken and Path(path) == clockify.config_path():
                raise clockify.StateFileError("%s cannot be read (Input/output error)" % path, 0)
            return real_read(path, *a, **kw)

        transitions, ident = self._transitions()
        with self._offline(ident), mock.patch.object(clockify, "save_config", side_effect=_save), \
             mock.patch.object(clockify, "_read_state_bytes", side_effect=_read):
            with self.assertRaises(clockify.PendingStoreError):
                transitions["switch"]()
        self.assertEqual(clockify._archive_path(clockify.pending_path()).read_bytes(), queue)
        self.assertTrue(clockify.transition_manifest_path().exists())
        self.assertTrue(self._recover_via_next_command()["ok"])  # readable again: old config, restored
        self.assertEqual(clockify.pending_path().read_bytes(), queue)
        self.assertEqual(self._leftovers(), [])

    def test_directory_fsync_failure_keeps_the_archive_until_the_config_is_durable(self):
        self._held_queue()
        queue = clockify.pending_path().read_bytes()
        real_save, real_fsync_dir = clockify.save_config, clockify._fsync_dir
        failing = []

        def _save(cfg, durable=False):
            failing.append(True)  # every directory fsync fails from the config write on
            return real_save(cfg, durable=durable)

        def _fsync_dir(directory):
            if failing:
                raise OSError(5, "Input/output error")
            return real_fsync_dir(directory)

        transitions, ident = self._transitions()
        with self._offline(ident), mock.patch.object(clockify, "save_config", side_effect=_save), \
             mock.patch.object(clockify, "_fsync_dir", side_effect=_fsync_dir):
            with self.assertRaises(clockify.PendingStoreError) as ctx:
                transitions["switch"]()
            self.assertIn("Could not confirm the new Clockify settings", str(ctx.exception))
            self.assertEqual(clockify._archive_path(clockify.pending_path()).read_bytes(), queue)
            self.assertTrue(clockify.transition_manifest_path().exists())
            self.assertTrue(clockify.cache_path().exists())  # nothing cleaned up yet
            self.assertFalse(self._recover_via_next_command()["ok"])  # still not durable: still kept
            self.assertEqual(clockify._archive_path(clockify.pending_path()).read_bytes(), queue)
        # fsync works again: the next command makes the new config durable, then discards the archive.
        self.assertTrue(self._recover_via_next_command()["ok"])
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")
        self.assertEqual(self._leftovers(), [])
        self.assertFalse(clockify.pending_path().exists())

    def test_directory_fsync_failure_while_setting_aside_changes_nothing(self):
        self._held_queue()
        before = self._files()
        real = clockify._fsync_dirs
        calls = []

        def _fsync_dirs(paths):
            calls.append(True)
            if len(calls) == 1:  # the fsync after renaming the queue files to archives
                raise OSError(5, "Input/output error")
            return real(paths)

        transitions, ident = self._transitions()
        with self._offline(ident), mock.patch.object(clockify, "_fsync_dirs", side_effect=_fsync_dirs):
            with self.assertRaises(clockify.PendingStoreError) as ctx:
                transitions["set-key"]()
        self.assertIn("nothing was changed", str(ctx.exception))
        self.assertEqual(self._files(), before)
        self.assertEqual(self._leftovers(), [])

    def test_durable_write_raises_when_the_directory_fsync_fails(self):
        target = clockify.config_path().with_name("probe.json")
        with mock.patch.object(clockify.os, "fsync", side_effect=[None, OSError(5, "Input/output error")]):
            with self.assertRaises(OSError):
                clockify._write_private_json(target, {"a": 1}, durable=True)

    # ---- Finding 2: a 2xx with an unreadable body is unconfirmed ---------------------------------

    def test_decode_marks_unreadable_or_unexpected_write_answers_ambiguous(self):
        for status, raw in ((200, "<html>proxy</html>"), (201, "{trunc"), (302, "")):
            with self.subTest(status=status, raw=raw):
                with self.assertRaises(clockify.ApiError) as ctx:
                    clockify.Api._decode(status, raw, write=True)
                self.assertTrue(ctx.exception.ambiguous)
                self.assertNotIn(ctx.exception.code, (404, 409, 429))
        with self.assertRaises(clockify.ApiError) as ctx:
            clockify.Api._decode(200, "<html>", write=False)  # a read is simply retried / reported
        self.assertFalse(ctx.exception.ambiguous)
        self.assertIsNone(clockify.Api._decode(204, "", write=True))

    def test_api_call_post_with_junk_2xx_body_is_ambiguous(self):
        api = clockify.Api("k1", addresses=[(2, ("1.1.1.1", 443))])
        conn = mock.MagicMock()
        resp = mock.MagicMock()
        resp.status = 201
        resp.read.return_value = b"\xff\xfe<html>gateway</html>"
        resp.getheader.return_value = None
        conn.getresponse.return_value = resp
        with mock.patch.object(api, "_open", return_value=conn), mock.patch.object(clockify, "record_workspace_request"):
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                with self.subTest(method=method):
                    with self.assertRaises(clockify.ApiError) as ctx:
                        api.call(method, "/workspaces/w1/time-entries", body={"start": "2026-12-05T10:00:00Z"})
                    self.assertTrue(ctx.exception.ambiguous)
        self.assertEqual(conn.request.call_count, 4)  # each sent exactly once, never re-sent

    @staticmethod
    def _junk_after_commit(api):
        orig = api.call

        def _call(method, path, body=None, params=None, no_resend=False):
            res = orig(method, path, body=body, params=params)  # Clockify commits the write ...
            if method != "GET":
                clockify.Api._decode(200, "<html>upstream</html>", write=True)  # ... the body is junk
            return res

        return orig, _call

    def test_online_create_with_junk_2xx_keeps_the_checkpoint_and_never_reposts(self):
        self._seed_cache()
        api = FakeClockify()
        orig, api.call = self._junk_after_commit(api)
        res = self._run(api, ["add-manual", "--description", "Block", "--date", "2026-12-04", "--start", "08:00", "--end", "09:00"])
        self.assertTrue(res["createUnconfirmed"], msg=res)
        self.assertTrue(self._pending()[0]["createAmbiguous"])
        api.call = orig
        api.calls.clear()
        res = self._flush(api)  # background sync: lists the match, sends nothing
        self.assertTrue(res["conflict"], msg=res)
        self.assertEqual(api.writes(), [])
        self.assertEqual(self._confirm_listed_candidate(api, list(api.entries)[0])["remaining"], 0)
        self.assertEqual(api.writes("POST"), [])
        self.assertEqual(len(api.entries), 1)

    def test_queued_create_replay_with_junk_2xx_stays_unconfirmed(self):
        self._seed_cache()
        body = {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z", "description": "Q", "billable": False, "tagIds": []}
        self._enqueue({"opId": "m1", "kind": "add-manual", "localId": "local:m1", "body": dict(body), "queuedAt": "2026-12-04T09:00:00Z"})
        api = FakeClockify()
        orig, api.call = self._junk_after_commit(api)
        res = self._flush(api)
        self.assertEqual(res["remaining"], 1)
        self.assertEqual(len(api.writes("POST")), 1)
        self.assertTrue(self._pending()[0]["createAmbiguous"])  # checkpoint kept, not cleared
        api.call = orig
        api.calls.clear()
        res = self._flush(api)
        self.assertTrue(res["conflict"], msg=res)
        self.assertEqual(api.writes(), [])  # no second POST: the user decides

    def test_edit_and_delete_with_junk_2xx_are_confirmed_by_reread(self):
        entry = {"id": "e1", "description": "Old", "billable": False, "tagIds": [],
                 "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}
        api = FakeClockify([entry])
        orig, api.call = self._junk_after_commit(api)
        body = clockify._entry_to_put_body(entry)
        body["description"] = "New"
        res = clockify._put_entry_confirmed(self.ident, api, "e1", body, "update entry")
        self.assertEqual(res["description"], "New")
        self.assertEqual(len(api.writes("PUT")), 1)  # confirmed by a GET, not re-sent
        clockify._delete_entry_confirmed(self.ident, api, "e1", "delete entry")
        self.assertEqual(len(api.writes("DELETE")), 1)
        self.assertNotIn("e1", api.entries)

    def test_edit_answered_2xx_without_the_entry_is_reread(self):
        entry = {"id": "e1", "description": "Old", "billable": False, "tagIds": [],
                 "timeInterval": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T09:00:00Z"}}
        api = FakeClockify([entry])
        body = clockify._entry_to_put_body(entry)
        body["description"] = "New"
        orig = api.call

        def _empty_put(method, path, body=None, params=None, no_resend=False):
            res = orig(method, path, body=body, params=params)
            return {} if method == "PUT" else res

        api.call = _empty_put
        res = clockify._put_entry_confirmed(self.ident, api, "e1", body, "update entry")
        self.assertEqual(res["description"], "New")
        self.assertEqual(len(api.writes("PUT")), 1)

    def test_stop_with_junk_2xx_is_confirmed_by_reread(self):
        running = {"id": "r1", "description": "Run", "billable": False, "tagIds": [],
                   "timeInterval": {"start": "2026-12-04T11:00:00Z", "end": None}}
        api = FakeClockify([running])
        orig, api.call = self._junk_after_commit(api)
        res = clockify.stop_running(self.ident, api, entry=dict(running))
        self.assertEqual(res["id"], "r1")
        self.assertTrue(res["timeInterval"]["end"])
        self.assertEqual(len(api.writes("PUT")), 1)

    # ---- Finding 3: private files are never written through a link -------------------------------

    def test_symlink_at_target_is_refused_and_its_destination_untouched(self):
        victim = Path(self._tmp.name) / "victim.txt"
        victim.write_text("unrelated data", encoding="utf-8")
        for path in (clockify.config_path(), clockify.pending_path(), clockify.clear_block_paths()[0],
                     clockify.transition_manifest_path()):
            with self.subTest(path=path.name):
                if os.path.lexists(path):
                    path.unlink()
                path.symlink_to(victim)
                with self.assertRaises(OSError):
                    clockify._write_private_json(path, {"apiKey": "secret"}, durable=True)
                self.assertTrue(path.is_symlink())
                self.assertEqual(victim.read_text(encoding="utf-8"), "unrelated data")
                path.unlink()

    def test_non_regular_target_is_refused(self):
        target = clockify.pending_path()
        target.mkdir()
        with self.assertRaises(OSError):
            clockify._write_private_json(target, {"ops": []})
        self.assertTrue(target.is_dir())

    def test_link_planted_at_the_old_predictable_temp_path_is_never_followed(self):
        victim = Path(self._tmp.name) / "victim.txt"
        victim.write_text("unrelated data", encoding="utf-8")
        for path in (clockify.config_path(), clockify.pending_path()):
            stale = path.with_name(path.name + ".tmp")
            stale.symlink_to(victim)
            clockify._write_private_json(path, {"apiKey": "secret"}, durable=True)
            self.assertEqual(victim.read_text(encoding="utf-8"), "unrelated data")
            self.assertTrue(stale.is_symlink())
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"apiKey": "secret"})

    def test_private_file_is_0600_regular_and_no_temp_is_left(self):
        path = clockify.config_path()
        old_umask = os.umask(0)
        try:
            clockify._write_private_json(path, {"apiKey": "secret"}, durable=True)
        finally:
            os.umask(old_umask)
        info = os.lstat(path)
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_failed_write_removes_its_temp_file_and_keeps_the_old_file(self):
        path = clockify.config_path()
        old = path.read_bytes()
        with mock.patch.object(clockify.os, "replace", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(OSError):
                clockify._write_private_json(path, {"apiKey": "secret"})
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_lock_files_are_not_opened_through_a_link(self):
        victim = Path(self._tmp.name) / "victim.txt"
        victim.write_text("unrelated data", encoding="utf-8")
        lock = clockify.config_path().with_name("clockify-sync.lock")
        lock.symlink_to(victim)
        with self.assertRaises(clockify.StateFileError):
            with clockify._sync_lock():
                pass
        self.assertEqual(victim.read_text(encoding="utf-8"), "unrelated data")

    # ---- Neighbours: other read-modify-writes decide only from a positively read file -----------

    def test_damaged_queue_file_is_never_overwritten_by_an_enqueue_or_checkpoint(self):
        self._seed_cache()
        damaged = b'{"version": 1, "ops": [{"opId": "A"'  # truncated
        clockify.pending_path().write_bytes(damaged)
        op = {"opId": "N", "kind": "add-manual", "localId": "local:N", "queuedAt": "2026-12-04T09:00:00Z",
              "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "N"}}
        with self.assertRaises(clockify.PendingStoreError) as ctx:
            self._enqueue(op)
        self.assertIn("NOT saved", str(ctx.exception))
        self.assertEqual(clockify.pending_path().read_bytes(), damaged)
        api = FakeClockify()
        with self.assertRaises(clockify.ApiError):
            self._run(api, ["add-manual", "--description", "Block", "--date", "2026-12-04", "--start", "08:00", "--end", "09:00"])
        self.assertEqual(api.writes(), [])  # no checkpoint, so no POST
        self.assertEqual(clockify.pending_path().read_bytes(), damaged)

    def test_unreadable_queue_file_is_never_overwritten(self):
        self._seed_cache()
        self._enqueue({"opId": "A", "kind": "add-manual", "localId": "local:A", "queuedAt": "2026-12-04T09:00:00Z",
                       "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "A"}})
        before = clockify.pending_path().read_bytes()
        real_read = clockify._read_state_bytes

        def _read(path, *a, **kw):  # the helper's one state-file reader fails for this path
            if Path(path) == clockify.pending_path():
                raise clockify.StateFileError("%s cannot be read (Input/output error)" % path, 0)
            return real_read(path, *a, **kw)

        with mock.patch.object(clockify, "_read_state_bytes", side_effect=_read):
            with self.assertRaises(clockify.PendingStoreError):
                self._enqueue({"opId": "B", "kind": "add-manual", "localId": "local:B", "queuedAt": "2026-12-04T09:01:00Z",
                               "body": {"start": "2026-12-04T09:00:00Z", "end": "2026-12-04T09:30:00Z", "description": "B"}})
            self.assertIsNotNone(clockify.hold_queue_after_failed_clear())  # nothing it could not read is "held"
        self.assertEqual(clockify.pending_path().read_bytes(), before)  # the queue was not rewritten
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_unreadable_settings_are_never_replaced_by_a_preferences_save(self):
        good = clockify.config_path().read_bytes()
        clockify.config_path().write_text('{"apiKey": "k1", "workspa', encoding="utf-8")
        damaged = clockify.config_path().read_bytes()
        with self.assertRaises(clockify.ApiError):
            clockify.cmd_set_config(clockify.build_parser().parse_args(["set-config", "--pomodoro", "true"]))
        self.assertFalse(clockify.update_config_guarded(None, {"defaultProjectId": "p1"}))
        self.assertEqual(clockify.config_path().read_bytes(), damaged)
        clockify.config_path().write_bytes(good)
        clockify.cmd_set_config(clockify.build_parser().parse_args(["set-config", "--pomodoro", "true"]))
        self.assertEqual(clockify.load_config()["apiKey"], "k1")
        self.assertTrue(clockify.load_config()["pomodoroEnabled"])

    def _op(self, oid):
        return {"opId": oid, "kind": "add-manual", "localId": "local:" + oid, "queuedAt": "2026-12-04T09:00:00Z",
                "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": oid}}

    def test_queue_of_another_workspace_is_never_replaced_or_deleted(self):
        self._seed_cache()
        self._enqueue(self._op("A"))  # queued for w1
        before = clockify.pending_path().read_bytes()
        other = clockify.Identity("u1", "w2", "Tester")
        with self.assertRaises(clockify.PendingStoreError) as ctx:
            clockify.enqueue_pending_op(clockify.load_config(), other, self.fp, self._op("B"))
        self.assertIn("another Clockify workspace", str(ctx.exception))
        sig = clockify._auth_signature(clockify.load_config())
        with self.assertRaises(clockify.PendingStoreError):
            clockify._commit_pending_update("w2", "u1", self.fp, sig, completed_op_id="A")
        with self.assertRaises(clockify.ApiError):
            clockify._write_pending_ops_strict("w2", "u1", self.fp, sig, lambda ops: ops + [self._op("C")])
        self.assertEqual(clockify.pending_path().read_bytes(), before)
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_pending_write_refused_while_a_transition_is_unsettled(self):
        self._seed_cache()
        self._enqueue(self._op("A"))
        self._crash_during("switch", save_config=_Crash())
        archive = clockify._archive_path(clockify.pending_path())
        archived = archive.read_bytes()
        # A process that passed recovery before the crash must not write a fresh queue now.
        with self.assertRaises(clockify.PendingStoreError):
            self._enqueue(self._op("B"))
        self.assertFalse(clockify.pending_path().exists())
        self.assertTrue(self._recover_via_next_command()["ok"])
        self.assertEqual(clockify.pending_path().read_bytes(), archived)
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_missing_runtime_dir_does_not_block_transitions(self):
        self._seed_cache()
        self._enqueue(self._op("A"))
        shutil.rmtree(Path(os.environ["XDG_RUNTIME_DIR"]))
        transitions, ident = self._transitions()
        with self._offline(ident):
            transitions["switch"]()
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")
        self.assertEqual(self._leftovers(), [])
        self.assertTrue(self._recover_via_next_command()["ok"])

    def test_enqueue_whose_rename_landed_but_fsync_failed_says_it_is_queued(self):
        self._seed_cache()
        real = clockify._fsync_dir
        with mock.patch.object(clockify, "_fsync_dir", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(clockify.PendingStoreError) as ctx:
                self._enqueue(self._op("A"))
        self.assertIn("is queued (do not enter it again)", str(ctx.exception))
        self.assertNotIn("NOT saved", str(ctx.exception))
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])
        self.assertIs(clockify._fsync_dir, real)

    def test_v1_manifest_never_discards_on_a_config_without_a_new_generation(self):
        _, archive, archived = self._crash_before_commit()
        clockify.transition_manifest_path().write_text(json.dumps(
            {"version": 1, "scope": {"authEpoch": "old-epoch", "workspaceId": "w1"}}))
        clockify.save_config({"apiKey": "k1"})  # parses, but carries no generation at all
        self._assert_set_aside(archive, archived, self._recover_via_next_command())

    def test_report_export_refuses_a_fifo_or_link_target(self):
        fifo = Path(self._tmp.name) / "report.csv"
        os.mkfifo(fifo)
        ident = clockify.Identity("u1", "w1", "Tester")
        args = clockify.build_parser().parse_args(["export-csv", "--output", str(fifo), "--overwrite"])
        with mock.patch.object(clockify, "open_client", return_value=(mock.MagicMock(), ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "recentEntries": []}), \
             mock.patch.object(clockify, "remember_host"):
            with self.assertRaises(clockify.ApiError) as ctx:
                clockify.cmd_export_csv(args)
        self.assertIn("not a regular file", str(ctx.exception))


class V1316SetAsideAndBoundedReadTests(unittest.TestCase):
    """v1.3.16: a transition that cannot be proven committed never deletes the old queue (it is set
    aside for an explicit, token-bound decision); every state file is read bounded, non-blocking and
    without following links, and a refused file is reported by name and left as it is."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _enqueue = V1312ApprovedSetTests._enqueue
    _queue_a_b_and_fail_clear = V1312ApprovedSetTests._queue_a_b_and_fail_clear
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)
    _files = V1314TransitionArchiveTests._files
    _leftovers = V1314TransitionArchiveTests._leftovers
    _held_queue = V1314TransitionArchiveTests._held_queue
    _transitions = V1314TransitionArchiveTests._transitions
    _offline = V1314TransitionArchiveTests._offline
    _crash_during = V1314TransitionArchiveTests._crash_during
    _crash_before_commit = V1315DurabilityTests._crash_before_commit

    def _bounded(self, fn, what, timeout=10):
        """Run fn; fail (instead of hanging the suite) if it does not return in time."""
        box = {}

        def _run():
            try:
                box["result"] = fn()
            except BaseException as error:  # noqa: BLE001
                box["error"] = error

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(timeout)
        self.assertFalse(worker.is_alive(), "helper hung on %s" % (what,))
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _main(self, argv, timeout=10):
        out = io.StringIO()

        def _run():
            with contextlib.redirect_stdout(out):
                clockify.main(argv)
            return json.loads(out.getvalue())

        return self._bounded(_run, argv, timeout)

    @staticmethod
    def _sa(path):
        return path.with_name(path.name + ".set-aside")

    @staticmethod
    def _cap(path):
        name = path.name.replace(".transition-archive", "").replace(".set-aside", "")
        return {"clockify.json": 1 << 20, "clockify-pending.json": 16 << 20, "clockify-cache.json": 32 << 20}.get(name, 1 << 20)

    def _copies_of(self, data):
        """Every place under the state dir that still holds these exact queue bytes."""
        found = []
        for p in clockify.config_path().parent.iterdir():
            if p.is_file() and not p.is_symlink() and p.read_bytes() == data:
                found.append(p.name)
        return found

    def _v1_interrupted(self):
        before, archive, archived = self._crash_before_commit("switch")
        old_epoch = str(json.loads(before[str(clockify.config_path())]).get("authEpoch") or "")
        clockify.transition_manifest_path().write_text(json.dumps(
            {"version": 1, "scope": {"authEpoch": old_epoch, "workspaceId": "w1"}, "at": "2026-12-04T12:00:00Z"}))
        return before, archive, archived

    # ---- Finding 1: a v1 manifest can never prove the commit ------------------------------------

    def test_v1_manifest_with_unrelated_valid_settings_never_deletes_the_queue(self):
        before, archive, archived = self._v1_interrupted()
        # Unrelated valid settings restored after the interruption: a different, non-empty epoch.
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        res = self._main(["set-config"])
        self.assertTrue(res["ok"], msg=res)
        self.assertTrue(self._copies_of(archived), "the only copy of the unsent queue was deleted")
        set_aside = self._sa(clockify.pending_path())
        self.assertEqual(set_aside.read_bytes(), archived)  # kept, byte for byte
        self.assertFalse(archive.exists())
        self.assertEqual((res["setAsideCount"], res["setAsideRestorable"]), (2, False))
        self.assertIn("set aside", res["setAsideNote"])
        # Later commands keep it, never delete it on their own.
        self.assertEqual(self._main(["set-config"])["setAsideToken"], res["setAsideToken"])
        self.assertEqual(set_aside.read_bytes(), archived)

    def test_set_aside_discard_needs_the_token_of_what_was_shown(self):
        _, _, archived = self._v1_interrupted()
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        res = self._main(["set-config"])
        set_aside = self._sa(clockify.pending_path())
        for bad in ("", "0" * 32):
            out = self._main(["set-aside-queue", "--action", "discard", "--token", bad])
            self.assertFalse(out["ok"])
            self.assertEqual(out.get("httpStatus"), 409)
            self.assertEqual(set_aside.read_bytes(), archived)
        # Restore is refused while another account's settings are active.
        out = self._main(["set-aside-queue", "--action", "restore", "--token", res["setAsideToken"]])
        self.assertFalse(out["ok"])
        self.assertEqual(set_aside.read_bytes(), archived)
        out = self._main(["set-aside-queue", "--action", "discard", "--token", res["setAsideToken"]])
        self.assertTrue(out["ok"], msg=out)
        self.assertFalse(any(os.path.lexists(self._sa(p)) for p in clockify._queue_state_paths()))
        self.assertFalse(clockify.config_path().with_name("clockify-set-aside.json").exists())
        self.assertEqual(out["setAsideCount"], 0)

    def test_set_aside_token_changes_with_its_contents(self):
        self._v1_interrupted()
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        token = self._main(["set-config"])["setAsideToken"]
        set_aside = self._sa(clockify.pending_path())
        data = json.loads(set_aside.read_text())
        data["ops"] = data["ops"][:1]
        set_aside.write_text(json.dumps(data))
        out = self._main(["set-aside-queue", "--action", "discard", "--token", token])
        self.assertFalse(out["ok"])
        self.assertTrue(set_aside.exists())

    def test_set_aside_queue_is_restored_only_under_its_own_account(self):
        before, _, archived = self._v1_interrupted()
        old_config = before[str(clockify.config_path())]
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        self._main(["set-config"])
        clockify.config_path().write_bytes(old_config)  # the previous account's settings are back
        res = self._main(["set-config"])
        self.assertTrue(res["setAsideRestorable"], msg=res)
        out = self._main(["set-aside-queue", "--action", "restore", "--token", res["setAsideToken"]])
        self.assertTrue(out["ok"], msg=out)
        self.assertEqual(clockify.pending_path().read_bytes(), archived)
        self.assertEqual([o["opId"] for o in self._pending()], ["A", "B"])
        self.assertFalse(clockify.config_path().with_name("clockify-set-aside.json").exists())

    def test_restore_refused_while_other_changes_are_queued(self):
        before, _, archived = self._v1_interrupted()
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        self._main(["set-config"])
        clockify.config_path().write_bytes(before[str(clockify.config_path())])
        clockify.pending_path().write_text(json.dumps({"version": 1, "ops": [{"opId": "NEW"}]}))
        res = self._main(["set-config"])
        self.assertFalse(res["setAsideRestorable"])
        out = self._main(["set-aside-queue", "--action", "restore", "--token", res["setAsideToken"]])
        self.assertFalse(out["ok"])
        self.assertEqual(json.loads(clockify.pending_path().read_text())["ops"], [{"opId": "NEW"}])
        self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), archived)

    def test_v2_needs_an_exact_new_scope_and_a_third_scope_is_set_aside(self):
        transitions, ident = self._transitions()
        for name, cfg in (("same epoch, other workspace", lambda m: {"apiKey": "k1", "workspaceId": "w-x", "authEpoch": m["newScope"]["authEpoch"]}),
                          ("other epoch, same workspace", lambda m: {"apiKey": "k1", "workspaceId": m["newScope"]["workspaceId"], "authEpoch": "x"})):
            with self.subTest(name):
                clockify.save_config({"apiKey": "k1", "workspaceId": "w1"})
                for p in clockify._queue_state_paths():
                    for q in (p, self._sa(p), clockify._archive_path(p)):
                        if os.path.lexists(q):
                            q.unlink()
                for q in (clockify.config_path().with_name("clockify-set-aside.json"), clockify.transition_manifest_path()):
                    if q.exists():
                        q.unlink()
                _, archive, archived = self._crash_before_commit("switch")
                manifest = json.loads(clockify.transition_manifest_path().read_text())
                self.assertEqual(manifest["version"], 2)
                clockify.save_config(cfg(manifest))
                res = self._main(["set-config"])
                self.assertTrue(res["ok"], msg=res)
                self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), archived)

    def test_set_aside_resumes_after_a_crash_part_way(self):
        _, archive, archived = self._v1_interrupted()
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        real_replace = os.replace
        marker = clockify._archive_path(clockify.clear_block_paths()[0])

        def _replace(src, dst, *a, **kw):
            if Path(src) == marker:
                raise _Crash()
            return real_replace(src, dst, *a, **kw)

        with mock.patch.object(clockify.os, "replace", side_effect=_replace):
            with self.assertRaises(_Crash):
                with contextlib.redirect_stdout(io.StringIO()):
                    clockify.main(["set-config"])
        self.assertTrue(clockify.transition_manifest_path().exists())
        res = self._main(["set-config"])
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), archived)
        self.assertTrue(self._sa(clockify.clear_block_paths()[0]).exists())
        self.assertFalse(clockify.transition_manifest_path().exists())

    # ---- Finding 2: bounded, non-blocking, non-following reads of every state file --------------

    def _state_paths(self):
        paths = {
            "config": clockify.config_path(), "pending": clockify.pending_path(), "cache": clockify.cache_path(),
            "quota": clockify.quota_path(), "confirmed": clockify.confirmed_ids_path(),
            "transition-manifest": clockify.transition_manifest_path(), "set-aside-manifest": clockify.config_path().with_name("clockify-set-aside.json"),
            "marker-state": clockify.clear_block_paths()[0], "marker-runtime": clockify.clear_block_paths()[1],
            "pending-archive": clockify._archive_path(clockify.pending_path()),
            "pending-set-aside": self._sa(clockify.pending_path()),
        }
        return paths

    def _plant(self, kind, path):
        if os.path.lexists(path):
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink()
        if kind == "fifo":
            os.mkfifo(path)
        elif kind == "directory":
            path.mkdir()
        elif kind == "symlink":
            target = Path(self._tmp.name) / ("victim-" + path.name)
            target.write_text('{"version": 1}')
            path.symlink_to(target)
        elif kind == "oversized":
            with open(path, "wb") as handle:
                handle.truncate(self._cap(path) + 1)  # sparse: no real disk use

    def _assert_planted_intact(self, kind, path):
        info = os.lstat(path)
        expected = {"fifo": stat.S_ISFIFO, "directory": stat.S_ISDIR, "symlink": stat.S_ISLNK, "oversized": stat.S_ISREG}[kind]
        self.assertTrue(expected(info.st_mode))
        if kind == "oversized":
            self.assertEqual(info.st_size, self._cap(path) + 1)

    def test_every_state_path_refuses_fifo_directory_link_and_oversized_without_hanging(self):
        good_config = clockify.config_path().read_bytes()
        for label, path in self._state_paths().items():
            for kind in ("fifo", "directory", "symlink", "oversized"):
                with self.subTest(path=label, kind=kind):
                    self._plant(kind, path)
                    try:
                        res = self._main(["set-config"])  # an ordinary command
                        self.assertFalse(res["ok"], msg=res)
                        self.assertIn(path.name, res["error"])
                        self._assert_planted_intact(kind, path)
                    finally:
                        if path.is_dir() and not path.is_symlink():
                            path.rmdir()
                        elif os.path.lexists(path):
                            path.unlink()
                        clockify.config_path().write_bytes(good_config)

    def test_refused_files_during_recovery_keep_the_archive(self):
        for label in ("config", "pending", "pending-archive", "transition-manifest"):
            for kind in ("fifo", "directory", "symlink", "oversized"):
                with self.subTest(path=label, kind=kind):
                    self.tearDown()
                    self.setUp()
                    before, archive, archived = self._crash_before_commit("switch")
                    path = self._state_paths()[label]
                    saved = archive.read_bytes()
                    self._plant(kind, path)
                    res = self._main(["set-config"])
                    self.assertFalse(res["ok"], msg=res)
                    self.assertIn(path.name, res["error"])
                    self._assert_planted_intact(kind, path)
                    if label != "pending-archive":
                        self.assertEqual(archive.read_bytes(), saved)  # the old queue is untouched
                    if label != "transition-manifest":
                        self.assertTrue(clockify.transition_manifest_path().exists())

    def test_direct_reads_are_bounded_and_never_treat_a_refused_file_as_missing(self):
        path = clockify.pending_path()
        os.mkfifo(path)
        start = time.monotonic()
        with self.assertRaises(clockify.PendingStoreError):
            self._bounded(lambda: self._enqueue({"opId": "X", "kind": "add-manual", "localId": "local:X", "body": {}}), "enqueue")
        self.assertTrue(stat.S_ISFIFO(os.lstat(path).st_mode))
        with self.assertRaises(clockify.StateFileError):
            clockify._read_state_bytes(path)
        path.unlink()
        clockify.config_path().unlink()
        os.mkfifo(clockify.config_path())
        digest, config, problem = self._bounded(clockify._read_config_state, "config read")
        self.assertIsNone(digest)  # refused: not "missing" (which is digest "")
        self.assertIn("not a regular file", problem)
        self.assertEqual(self._bounded(clockify.load_config, "load_config"), {})
        self.assertLess(time.monotonic() - start, 5)

    def test_read_stops_at_the_cap_even_if_the_file_grows_after_fstat(self):
        path = clockify.quota_path()
        path.write_bytes(b"x" * 64)
        real_fstat = os.fstat

        def _small_fstat(fd, *a, **kw):
            info = real_fstat(fd, *a, **kw)
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, info.st_uid, info.st_gid,
                                   10, info.st_atime, info.st_mtime, info.st_ctime))

        reads = []
        real_read = os.read

        def _read(fd, n):
            reads.append(n)
            return real_read(fd, n)

        with mock.patch.object(clockify.os, "fstat", side_effect=_small_fstat), \
             mock.patch.object(clockify.os, "read", side_effect=_read):
            with self.assertRaises(clockify.StateFileError):
                clockify._read_state_bytes(path, cap=16)
        self.assertLessEqual(sum(reads), 17)

    def test_writer_never_produces_a_state_file_over_its_cap(self):
        with self.assertRaises(OSError):
            clockify._write_private_json(clockify.quota_path(), {"x": "y" * (clockify._state_cap(clockify.quota_path()) + 1)})
        self.assertFalse(clockify.quota_path().exists())

    def test_lock_file_fifo_is_refused_without_hanging(self):
        lock = clockify.config_path().with_name("clockify-sync.lock")
        os.mkfifo(lock)
        res = self._main(["clear-pending", "--queue-token", ""])
        self.assertFalse(res["ok"])
        self.assertIn("clockify-sync.lock", res["error"])

    def test_second_unsettled_change_waits_for_the_first_decision_which_stays_possible(self):
        self._v1_interrupted()
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        first = self._main(["set-config"])
        self.assertEqual(first["setAsideCount"], 2)
        # A second interrupted change that cannot be settled either: it waits, nothing is deleted.
        self._seed_cache()
        clockify.save_config({"apiKey": "k1", "workspaceId": "w1"})
        self._enqueue({"opId": "C", "kind": "add-manual", "localId": "local:C", "queuedAt": "2026-12-04T09:00:00Z",
                       "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "C"}})
        self._crash_during("switch", save_config=_Crash())
        second_archive = clockify._archive_path(clockify.pending_path()).read_bytes()
        clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "third"})
        blocked = self._main(["set-config"])
        self.assertFalse(blocked["ok"])
        self.assertIn("discard or restore them first", blocked["error"])
        out = self._main(["set-aside-queue", "--action", "discard", "--token", blocked["setAsideToken"]])
        self.assertTrue(out["ok"], msg=out)
        res = self._main(["set-config"])  # now the second one is set aside in turn
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), second_archive)
        self.assertEqual(res["setAsideCount"], 1)

    def test_refused_state_lock_still_answers_with_an_error_payload(self):
        for kind in ("fifo", "symlink"):
            with self.subTest(kind=kind):
                lock = clockify.config_path().with_name("clockify.lock")
                if os.path.lexists(lock):
                    lock.unlink()
                self._plant(kind, lock)
                res = self._main(["set-config"])
                self.assertFalse(res["ok"])
                self.assertIn("clockify.lock", res["error"])
                lock.unlink()

    def test_restore_refused_while_a_later_change_is_unsettled(self):
        before, _, archived = self._v1_interrupted()
        old_config = before[str(clockify.config_path())]
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        self._main(["set-config"])
        clockify.config_path().write_bytes(old_config)
        token = self._main(["set-config"])["setAsideToken"]
        # A later transition crashes after archiving (nothing queued now, only its manifest + an archive).
        manifest = clockify.transition_manifest_path()
        archive = clockify._archive_path(clockify.clear_block_paths()[0])
        for plant in ("manifest", "archive"):
            with self.subTest(plant=plant):
                if plant == "manifest":
                    manifest.write_text(json.dumps({"version": 1, "scope": {"authEpoch": "", "workspaceId": "w1"}}))
                else:
                    manifest.unlink()
                    archive.write_text("{}")
                out = self._main(["set-aside-queue", "--action", "restore", "--token", token])
                self.assertFalse(out["ok"], msg=out)
                self.assertFalse(clockify.pending_path().exists())
                self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), archived)

    def test_no_phantom_set_aside_when_nothing_was_archived(self):
        self._seed_cache()  # empty queue
        self._crash_during("switch", save_config=_Crash())
        self.assertTrue(clockify.transition_manifest_path().exists())
        clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "third"})
        res = self._main(["set-config"])
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual((res["setAsideCount"], res["setAsideToken"], res["setAsideNote"]), (0, "", ""))
        self.assertFalse(clockify.transition_manifest_path().exists())
        self.assertFalse(clockify.config_path().with_name("clockify-set-aside.json").exists())

    def test_disposable_cache_never_blocks_the_set_aside_decision(self):
        self._v1_interrupted()
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        token = self._main(["set-config"])["setAsideToken"]
        self._plant("fifo", clockify.cache_path())
        out = self._main(["set-aside-queue", "--action", "discard", "--token", token])
        self.assertTrue(out["ok"], msg=out)
        self.assertTrue(stat.S_ISFIFO(os.lstat(clockify.cache_path()).st_mode))


class V1317JournaledDecisionTests(unittest.TestCase):
    """v1.3.17: a set-aside Discard / Restore is a journaled, resumable operation (every
    intermediate state is its own; Retry finishes it), and no record (transition, set-aside,
    decision journal, failed-Clear hold) is cleared before the directories it touched are fsynced
    in that same run."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    _enqueue = V1312ApprovedSetTests._enqueue
    _queue_a_b_and_fail_clear = V1312ApprovedSetTests._queue_a_b_and_fail_clear
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)
    _files = V1314TransitionArchiveTests._files
    _leftovers = V1314TransitionArchiveTests._leftovers
    _held_queue = V1314TransitionArchiveTests._held_queue
    _transitions = V1314TransitionArchiveTests._transitions
    _offline = V1314TransitionArchiveTests._offline
    _crash_during = V1314TransitionArchiveTests._crash_during
    _crash_before_commit = V1315DurabilityTests._crash_before_commit
    _bounded = V1316SetAsideAndBoundedReadTests._bounded
    _main = V1316SetAsideAndBoundedReadTests._main
    _sa = staticmethod(V1316SetAsideAndBoundedReadTests._sa)
    _v1_interrupted = V1316SetAsideAndBoundedReadTests._v1_interrupted

    def _set_aside(self, restorable=True):
        """Queue A, B (held by a failed Clear: flags + both marker copies) set aside by a v1 change."""
        before, _, archived = self._v1_interrupted()
        old_config = before[str(clockify.config_path())]
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        self._main(["set-config"])
        if restorable:
            clockify.config_path().write_bytes(old_config)
        res = self._main(["set-config"])
        files = {p: self._sa(p).read_bytes() for p in clockify._queue_state_paths()}
        self.assertEqual(len(files), 3)
        return res, files

    def _op_path(self):
        return clockify.config_path().with_name("clockify-set-aside-op.json")

    def _sa_record(self):
        return clockify.config_path().with_name("clockify-set-aside.json")

    def _fail_move_of(self, path, op):
        real = {"replace": os.replace, "unlink": os.unlink}

        def _replace(src, dst, *a, **kw):
            if op == "replace" and Path(src) == path:
                raise OSError(5, "Input/output error")
            return real["replace"](src, dst, *a, **kw)

        real_path_unlink = Path.unlink

        def _unlink(self_path, *a, **kw):
            if op == "unlink" and Path(self_path) == path:
                raise PermissionError(13, "Permission denied", str(self_path))
            return real_path_unlink(self_path, *a, **kw)

        return contextlib.ExitStack(), _replace, _unlink

    def _assert_incomplete(self, action, token):
        res = self._main(["set-config"])
        self.assertEqual(res["setAsideIncomplete"], action, msg=res)
        self.assertEqual(res["setAsideToken"], token)  # Retry carries the journal's own token
        self.assertIn("incomplete", res["setAsideNote"])
        self.assertTrue(self._op_path().exists())
        return res

    def test_restore_failing_at_each_move_resumes_on_retry(self):
        for index in range(3):
            with self.subTest(failing=index):
                self.tearDown()
                self.setUp()
                res, files = self._set_aside()
                token = res["setAsideToken"]
                target = self._sa(clockify._queue_state_paths()[index])
                real_replace = os.replace

                def _replace(src, dst, *a, **kw):
                    if Path(src) == target:
                        raise OSError(5, "Input/output error")
                    return real_replace(src, dst, *a, **kw)

                with mock.patch.object(clockify.os, "replace", side_effect=_replace):
                    out = self._main(["set-aside-queue", "--action", "restore", "--token", token])
                self.assertFalse(out["ok"])
                first_error = out["error"]
                # Meanwhile nothing is replayed or queued.
                if clockify.pending_path().exists():
                    api = FakeClockify()
                    self.assertEqual(self._flush(api)["synced"], 0)
                    self.assertEqual(api.calls, [])
                with self.assertRaises(clockify.PendingStoreError):
                    self._enqueue({"opId": "N", "kind": "add-manual", "localId": "local:N", "body": {}})
                # Retry (as the panel offers it, with the token it shows now) finishes from where it stopped.
                shown = self._main(["set-config"])
                self.assertTrue(shown["setAsideRestorable"], msg=shown)  # a partly restored queue is its own
                out = self._main(["set-aside-queue", "--action", "restore", "--token", shown["setAsideToken"]])
                self.assertTrue(out["ok"], msg=out)
                self.assertIn("Restore incomplete", first_error)
                self.assertEqual(shown["setAsideIncomplete"], "restore")
                self.assertEqual(shown["setAsideToken"], token)  # Retry carries the journal's own token
                for path, data in files.items():
                    self.assertEqual(path.read_bytes(), data)
                    self.assertFalse(os.path.lexists(self._sa(path)))
                self.assertFalse(self._op_path().exists())
                self.assertFalse(self._sa_record().exists())
                self.assertEqual([(o["opId"], o.get("clearHeld")) for o in self._pending()], [("A", True), ("B", True)])
                self.assertEqual(out["setAsideCount"], 0)

    def test_discard_failing_at_each_removal_resumes_on_retry(self):
        for index in range(3):
            with self.subTest(failing=index):
                self.tearDown()
                self.setUp()
                res, files = self._set_aside(restorable=False)
                token = res["setAsideToken"]
                target = self._sa(clockify._queue_state_paths()[index])
                real_unlink = Path.unlink

                def _unlink(path_self, *a, **kw):
                    if Path(path_self) == target:
                        raise PermissionError(13, "Permission denied", str(path_self))
                    return real_unlink(path_self, *a, **kw)

                with mock.patch.object(Path, "unlink", _unlink):
                    out = self._main(["set-aside-queue", "--action", "discard", "--token", token])
                self.assertFalse(out["ok"])
                shown = self._main(["set-config"])
                out = self._main(["set-aside-queue", "--action", "discard", "--token", shown["setAsideToken"]])
                self.assertTrue(out["ok"], msg=out)
                self.assertEqual(shown["setAsideToken"], token)  # resumed under the token the user approved
                self.assertFalse(any(os.path.lexists(self._sa(p)) for p in files))
                self.assertFalse(self._op_path().exists())
                self.assertFalse(self._sa_record().exists())

    def test_decision_fsync_failure_keeps_the_journal_and_retry_syncs_before_clearing(self):
        for action in ("restore", "discard"):
            with self.subTest(action=action):
                self.tearDown()
                self.setUp()
                res, files = self._set_aside(restorable=(action == "restore"))
                real = clockify._fsync_dir
                # The journal is written durably; every move succeeds; the directory sync after them fails.
                with mock.patch.object(clockify, "_fsync_dirs", side_effect=OSError(5, "Input/output error")):
                    out = self._main(["set-aside-queue", "--action", action, "--token", res["setAsideToken"]])
                self.assertFalse(out["ok"])
                self.assertTrue(self._sa_record().exists())  # record kept
                self.assertTrue(self._op_path().exists())  # journal kept
                self.assertIn("not yet durable", out["error"])
                retry = self._assert_incomplete(action, res["setAsideToken"])
                synced = []

                def _count(directory):
                    synced.append(str(directory))
                    return real(directory)

                with mock.patch.object(clockify, "_fsync_dir", side_effect=_count):
                    out = self._main(["set-aside-queue", "--action", action, "--token", retry["setAsideToken"]])
                self.assertTrue(out["ok"], msg=out)
                self.assertIn(str(clockify.pending_path().parent), synced)  # re-synced in this run
                self.assertFalse(self._op_path().exists())

    def test_incomplete_decision_refuses_other_actions_and_tokens(self):
        res, _ = self._set_aside()
        with mock.patch.object(clockify, "_fsync_dirs", side_effect=OSError(5, "Input/output error")):
            self._main(["set-aside-queue", "--action", "restore", "--token", res["setAsideToken"]])
        for action, token in (("discard", res["setAsideToken"]), ("restore", "0" * 32)):
            out = self._main(["set-aside-queue", "--action", action, "--token", token])
            self.assertFalse(out["ok"])
            self.assertEqual(out.get("httpStatus"), 409)
            self.assertTrue(self._op_path().exists())
        transitions, ident = self._transitions()
        with self._offline(ident), self.assertRaises(clockify.PendingStoreError):
            transitions["switch"]()

    # ---- Finding 2: never clear a record before this run's fsync succeeded ----------------------

    def test_set_aside_record_is_kept_until_its_directory_sync_succeeds(self):
        before, archive, archived = self._v1_interrupted()
        clockify.save_config({"apiKey": "k-other", "workspaceId": "w7", "authEpoch": "restored-backup"})
        real = clockify._fsync_dir
        with mock.patch.object(clockify, "_fsync_dirs", side_effect=OSError(5, "Input/output error")):
            first = self._main(["set-config"])  # every rename succeeds, the directory sync fails
            self.assertFalse(first["ok"], msg=first)
            self.assertFalse(archive.exists())  # no source archive is left ...
            self.assertTrue(clockify.transition_manifest_path().exists())  # ... but the record stays
            second = self._main(["set-config"])  # still failing: still kept, not reported complete
            self.assertFalse(second["ok"], msg=second)
            self.assertTrue(clockify.transition_manifest_path().exists())
        synced = []

        def _count(directory):
            synced.append(str(directory))
            return real(directory)

        with mock.patch.object(clockify, "_fsync_dir", side_effect=_count):
            third = self._main(["set-config"])
        self.assertTrue(third["ok"], msg=third)
        self.assertIn(str(clockify.pending_path().parent), synced)  # re-synced before clearing
        self.assertFalse(clockify.transition_manifest_path().exists())
        self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), archived)
        self.assertEqual(third["setAsideCount"], 2)

    def test_committed_discard_keeps_the_transition_record_until_durable(self):
        self._held_queue()
        real_save = clockify.save_config

        def _save_then_die(cfg, durable=False):
            real_save(cfg, durable=durable)
            raise _Crash()

        self._crash_during("set-key", save_config=_save_then_die)
        calls = []
        real = clockify._fsync_dir

        def _fail_archive_dir(directory):
            calls.append(directory)
            if len(calls) > 1:  # the config's own sync passes; syncing the removed archives fails
                raise OSError(5, "Input/output error")
            return real(directory)

        with mock.patch.object(clockify, "_fsync_dir", side_effect=_fail_archive_dir):
            res = self._main(["set-config"])
        self.assertFalse(res["ok"], msg=res)
        self.assertTrue(clockify.transition_manifest_path().exists())
        self.assertTrue(self._main(["set-config"])["ok"])
        self.assertFalse(clockify.transition_manifest_path().exists())

    def test_failed_clear_hold_is_not_lifted_before_the_queue_removal_is_durable(self):
        self._queue_a_b_and_fail_clear()
        self.assertTrue(all(p.exists() for p in clockify.clear_block_paths()))
        clockify.pending_path().unlink()  # the queue is gone, but its directory is not synced yet
        with mock.patch.object(clockify, "_fsync_dir", side_effect=OSError(5, "Input/output error")):
            self.assertTrue(clockify.remove_clear_block())
        self.assertTrue(all(p.exists() for p in clockify.clear_block_paths()))
        self.assertEqual(clockify.remove_clear_block(), "")
        self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))


class V1318CompletedRecordTests(unittest.TestCase):
    """v1.3.18: a record whose work is done is first rewritten as completed, then removed and its
    directory fsynced. If that last cleanup is unconfirmed the outcome is reported as finished (no
    Retry promised), and a completed record that remains or comes back after a crash is removed
    silently by the next command, re-applying nothing."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    _enqueue = V1312ApprovedSetTests._enqueue
    _queue_a_b_and_fail_clear = V1312ApprovedSetTests._queue_a_b_and_fail_clear
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)
    _files = V1314TransitionArchiveTests._files
    _leftovers = V1314TransitionArchiveTests._leftovers
    _held_queue = V1314TransitionArchiveTests._held_queue
    _transitions = V1314TransitionArchiveTests._transitions
    _offline = V1314TransitionArchiveTests._offline
    _crash_during = V1314TransitionArchiveTests._crash_during
    _crash_before_commit = V1315DurabilityTests._crash_before_commit
    _bounded = V1316SetAsideAndBoundedReadTests._bounded
    _main = V1316SetAsideAndBoundedReadTests._main
    _sa = staticmethod(V1316SetAsideAndBoundedReadTests._sa)
    _v1_interrupted = V1316SetAsideAndBoundedReadTests._v1_interrupted
    _set_aside = V1317JournaledDecisionTests._set_aside
    _op_path = V1317JournaledDecisionTests._op_path
    _sa_record = V1317JournaledDecisionTests._sa_record

    def _fail_final_sync_of(self, path):
        real = clockify._fsync_dirs

        def _fsync_dirs(paths):
            if [Path(p) for p in paths] == [path]:
                raise OSError(5, "Input/output error")
            return real(paths)

        return mock.patch.object(clockify, "_fsync_dirs", side_effect=_fsync_dirs)

    def _assert_clean_next_command(self):
        res = self._main(["set-config"])
        self.assertTrue(res["ok"], msg=res)
        self.assertNotIn("cleanupNote", res)
        self.assertEqual((res["setAsideIncomplete"], res["setAsideToken"], res["setAsideNote"]), ("", "", ""))
        return res

    # ---- the decision journal --------------------------------------------------------------------

    def test_decision_whose_final_sync_fails_reports_finished_without_promising_retry(self):
        for action in ("restore", "discard"):
            with self.subTest(action=action):
                self.tearDown()
                self.setUp()
                res, files = self._set_aside(restorable=(action == "restore"))
                with self._fail_final_sync_of(self._op_path()):
                    out = self._main(["set-aside-queue", "--action", action, "--token", res["setAsideToken"]])
                self.assertTrue(out["ok"], msg=out)  # the decision itself finished
                self.assertIn("finished", out["note"])
                self.assertIn("not yet confirmed", out["note"])
                self.assertNotIn("Retry", out["note"])
                self.assertEqual((out["setAsideIncomplete"], out["setAsideToken"]), ("", ""))
                for path, data in files.items():
                    if action == "restore":
                        self.assertEqual(path.read_bytes(), data)
                    self.assertFalse(os.path.lexists(self._sa(path)))
                self._assert_clean_next_command()

    def test_completed_journal_after_a_crash_is_finished_silently_and_nothing_is_reapplied(self):
        for action in ("restore", "discard"):
            with self.subTest(action=action):
                self.tearDown()
                self.setUp()
                res, files = self._set_aside(restorable=(action == "restore"))
                out = self._main(["set-aside-queue", "--action", action, "--token", res["setAsideToken"]])
                self.assertTrue(out["ok"], msg=out)
                live = {p: (p.read_bytes() if p.exists() else None) for p in files}
                # A crash brings back the completed journal and the set-aside record (removal lost).
                self._op_path().write_text(json.dumps({"version": 1, "state": "completed", "action": action, "count": 2}))
                self._sa_record().write_text(json.dumps({"version": 1, "scope": {}, "transitionAt": "x"}))
                self._assert_clean_next_command()
                self.assertFalse(self._op_path().exists())
                self.assertFalse(self._sa_record().exists())
                self.assertEqual({p: (p.read_bytes() if p.exists() else None) for p in files}, live)  # untouched
                # Normal work continues: the completed journal never blocks queue writes.
                self._enqueue({"opId": "N", "kind": "add-manual", "localId": "local:N", "queuedAt": "2026-12-04T09:00:00Z",
                               "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "N"}})

    def test_completed_journal_while_its_cleanup_still_fails_offers_no_decision(self):
        res, _ = self._set_aside()
        self._main(["set-aside-queue", "--action", "restore", "--token", res["setAsideToken"]])
        # v1.3.19: the completed journal is bound to its set-aside instance, whose record also survived.
        self._sa_record().write_text(json.dumps({"version": 1, "id": "1" * 32, "scope": {}, "transitionAt": "x"}))
        self._op_path().write_text(json.dumps({"version": 1, "state": "completed", "action": "restore", "count": 2,
                                               "setAsideId": "1" * 32}))
        real_unlink = Path.unlink
        denied = {self._op_path(), self._sa_record()}

        def _unlink(self_path, *a, **kw):
            if Path(self_path) in denied:
                raise PermissionError(13, "Permission denied", str(self_path))
            return real_unlink(self_path, *a, **kw)

        with mock.patch.object(Path, "unlink", autospec=True, side_effect=_unlink):
            shown = self._main(["set-config"])
            self.assertTrue(shown["ok"], msg=shown)
            self.assertEqual((shown["setAsideIncomplete"], shown["setAsideToken"]), ("", ""))  # no Retry, no buttons
            self.assertIn("finished", shown["setAsideNote"])
            out = self._main(["set-aside-queue", "--action", "restore", "--token", "x" * 32])
            self.assertFalse(out["ok"])
            self.assertIn("already finished", out["error"])
        self._assert_clean_next_command()

    # ---- the transition record -------------------------------------------------------------------

    def test_transition_record_whose_final_sync_fails_reports_settled_without_a_false_promise(self):
        self._held_queue()
        before = self._files()
        self._crash_during("switch", save_config=_Crash())
        with self._fail_final_sync_of(clockify.transition_manifest_path()):
            res = self._main(["set-config"])
        self.assertTrue(res["ok"], msg=res)  # the old queue is restored: the change is settled
        self.assertIn("not yet confirmed", res["cleanupNote"])
        self.assertEqual(clockify.pending_path().read_bytes(), before[str(clockify.pending_path())])
        self._assert_clean_next_command()

    def test_settled_transition_record_after_a_crash_is_removed_silently(self):
        self._held_queue()
        queue = clockify.pending_path().read_bytes()
        clockify.transition_manifest_path().write_text(json.dumps(
            {"version": 2, "state": "completed", "outcome": "restore", "scope": {"authEpoch": "gone", "workspaceId": "w0"}}))
        self._assert_clean_next_command()
        self.assertFalse(clockify.transition_manifest_path().exists())
        self.assertEqual(clockify.pending_path().read_bytes(), queue)  # nothing re-applied

    def test_settled_transition_record_with_archives_present_is_kept(self):
        self._held_queue()
        clockify.transition_manifest_path().write_text(json.dumps({"version": 2, "state": "completed", "outcome": "discard"}))
        archive = clockify._archive_path(clockify.pending_path())
        archive.write_bytes(clockify.pending_path().read_bytes())
        res = self._main(["set-config"])
        self.assertFalse(res["ok"], msg=res)
        self.assertTrue(archive.exists())
        self.assertTrue(clockify.transition_manifest_path().exists())

    # ---- the failed-Clear hold markers and Clear --------------------------------------------------

    def test_marker_whose_final_sync_fails_lifts_the_hold_and_promises_nothing(self):
        self._queue_a_b_and_fail_clear()
        token = clockify.pending_queue_token()
        runtime_marker = clockify.clear_block_paths()[1]
        with self._fail_final_sync_of(runtime_marker):
            res = self._main(["clear-pending", "--queue-token", token])
        self.assertTrue(res["ok"], msg=res)  # cleared and the hold lifted
        self.assertIn("not yet confirmed", res["note"])
        self.assertNotIn("stay held", res.get("note", ""))
        self.assertFalse(any(os.path.lexists(p) for p in clockify.clear_block_paths()))
        self._assert_clean_next_command()

    def test_released_marker_after_a_crash_holds_nothing_and_is_removed_silently(self):
        self._queue_a_b_and_fail_clear()
        for path in clockify.clear_block_paths():
            data = json.loads(path.read_text())
            path.write_text(json.dumps(dict(data, released=True)))  # completed state revived by a crash
        self.assertEqual(clockify.clear_block_op_ids(), set())
        self._assert_clean_next_command()
        self.assertFalse(any(os.path.lexists(p) for p in clockify.clear_block_paths()))

    def test_clear_whose_queue_removal_is_unconfirmed_keeps_the_hold_and_says_so(self):
        self._queue_a_b_and_fail_clear()
        token = clockify.pending_queue_token()
        with self._fail_final_sync_of(clockify.pending_path()):
            res = self._main(["clear-pending", "--queue-token", token])
        self.assertFalse(res["ok"], msg=res)
        self.assertIn("not yet confirmed on disk", res["error"])
        self.assertIn("lifted automatically", res["error"])
        self.assertTrue(all(p.exists() for p in clockify.clear_block_paths()))  # the hold really stays
        self.assertFalse(clockify.pending_path().exists())
        res = self._main(["set-config"])
        api = FakeClockify()
        clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key")  # lifts it once durable
        self.assertFalse(any(os.path.lexists(p) for p in clockify.clear_block_paths()))


class V1319SetAsideIdentityTests(unittest.TestCase):
    """v1.3.19: every set-aside has its own id; the decision journal and token are bound to it, so a
    journal or token of an older set-aside never applies to (or hides) a newer one."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    _enqueue = V1312ApprovedSetTests._enqueue
    _queue_a_b_and_fail_clear = V1312ApprovedSetTests._queue_a_b_and_fail_clear
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)
    _files = V1314TransitionArchiveTests._files
    _leftovers = V1314TransitionArchiveTests._leftovers
    _held_queue = V1314TransitionArchiveTests._held_queue
    _transitions = V1314TransitionArchiveTests._transitions
    _offline = V1314TransitionArchiveTests._offline
    _crash_during = V1314TransitionArchiveTests._crash_during
    _crash_before_commit = V1315DurabilityTests._crash_before_commit
    _bounded = V1316SetAsideAndBoundedReadTests._bounded
    _main = V1316SetAsideAndBoundedReadTests._main
    _sa = staticmethod(V1316SetAsideAndBoundedReadTests._sa)
    _v1_interrupted = V1316SetAsideAndBoundedReadTests._v1_interrupted
    _set_aside = V1317JournaledDecisionTests._set_aside
    _op_path = V1317JournaledDecisionTests._op_path
    _sa_record = V1317JournaledDecisionTests._sa_record

    def _new_set_aside(self, desc="C"):
        """A fresh queue under the current account, set aside by another unprovable change."""
        clockify.save_config({"apiKey": "k1", "workspaceId": "w1"})
        self._seed_cache()
        self._enqueue({"opId": desc, "kind": "add-manual", "localId": "local:" + desc, "queuedAt": "2026-12-04T09:00:00Z",
                       "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": desc}})
        queue = clockify.pending_path().read_bytes()
        self._crash_during("switch", save_config=_Crash())
        clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "third-" + desc})
        return queue

    def test_surviving_completed_journal_never_hides_or_blocks_a_newer_set_aside(self):
        res, _ = self._set_aside(restorable=False)
        old_token = res["setAsideToken"]
        with self._deny_unlink_of(self._op_path()):  # the completed journal survives its cleanup
            out = self._main(["set-aside-queue", "--action", "discard", "--token", old_token])
            self.assertTrue(out["ok"], msg=out)
            self.assertTrue(self._op_path().exists())
            queue = self._new_set_aside()
            shown = self._main(["set-config"])
            self.assertTrue(shown["ok"], msg=shown)
            self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), queue)
            # The banner shows the new set-aside with its own decision, not the old completion.
            self.assertEqual((shown["setAsideCount"], shown["setAsideIncomplete"]), (1, ""))
            self.assertTrue(shown["setAsideToken"])
            self.assertNotEqual(shown["setAsideToken"], old_token)
            self.assertNotIn("finished", shown["setAsideNote"])
            refused = self._main(["set-aside-queue", "--action", "discard", "--token", old_token])
            self.assertFalse(refused["ok"])
            self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), queue)
            done = self._main(["set-aside-queue", "--action", "discard", "--token", shown["setAsideToken"]])
            self.assertTrue(done["ok"], msg=done)
            self.assertFalse(os.path.lexists(self._sa(clockify.pending_path())))
        self._main(["set-config"])  # unlink works again: the leftover journal is removed
        self.assertFalse(self._op_path().exists())

    def test_resumable_journal_of_an_old_set_aside_is_stale_never_blocking_and_cleaned(self):
        res, files = self._set_aside()
        self._op_path().write_text(json.dumps({"version": 1, "action": "restore", "token": res["setAsideToken"],
                                               "count": 2, "setAsideId": "an-older-set-aside"}))
        with self._deny_unlink_of(self._op_path()):
            shown = self._main(["set-config"])
            self.assertEqual(shown["setAsideIncomplete"], "")  # not offered as a Retry of this set-aside
            self.assertEqual(shown["setAsideToken"], res["setAsideToken"])
            self.assertTrue(shown["setAsideRestorable"])
            self._seed_cache()
            # Not blocking: the current set-aside can be decided normally.
            out = self._main(["set-aside-queue", "--action", "discard", "--token", shown["setAsideToken"]])
            self.assertTrue(out["ok"], msg=out)
        self._main(["set-config"])
        self.assertFalse(self._op_path().exists())  # cleaned at the next command

    def test_stale_resumable_journal_never_blocks_queue_writes_replay_or_transitions(self):
        self._seed_cache()
        self._op_path().write_text(json.dumps({"version": 1, "action": "restore", "token": "t" * 32,
                                               "count": 1, "setAsideId": "gone"}))
        with self._deny_unlink_of(self._op_path()):
            self._enqueue({"opId": "N", "kind": "add-manual", "localId": "local:N", "queuedAt": "2026-12-04T09:00:00Z",
                           "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": "N"}})
            res = self._flush(FakeClockify())
            self.assertEqual(res["remaining"], 0, msg=res)
            transitions, ident = self._transitions()
            with self._offline(ident):
                transitions["switch"]()
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")

    def test_token_of_an_old_set_aside_never_acts_on_a_new_one_with_identical_files(self):
        res, files = self._set_aside(restorable=False)
        record_raw = self._sa_record().read_bytes()
        record = json.loads(record_raw)
        out = self._main(["set-aside-queue", "--action", "discard", "--token", res["setAsideToken"]])
        self.assertTrue(out["ok"], msg=out)
        # A later set-aside with byte-identical files, scope, reason and timestamps (only a new
        # instance): before v1.3.19 its token was identical, so the old token acted on it.
        for path, data in files.items():
            self._sa(path).write_bytes(data)
        if "id" in record:
            record_raw = record_raw.replace(record["id"].encode(), uuid.uuid4().hex.encode())
        self._sa_record().write_bytes(record_raw)
        shown = self._main(["set-config"])
        self.assertEqual(shown["setAsideCount"], 2)
        self.assertNotEqual(shown["setAsideToken"], res["setAsideToken"])
        refused = self._main(["set-aside-queue", "--action", "discard", "--token", res["setAsideToken"]])
        self.assertFalse(refused["ok"])
        self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), files[clockify.pending_path()])

    def test_each_set_aside_gets_its_own_id_and_its_journal_records_it(self):
        res, _ = self._set_aside()
        set_aside_id = json.loads(self._sa_record().read_text())["id"]
        self.assertRegex(set_aside_id, r"^[0-9a-f]{32}$")
        real = clockify._fsync_dirs
        with mock.patch.object(clockify, "_fsync_dirs", side_effect=OSError(5, "Input/output error")):
            self._main(["set-aside-queue", "--action", "restore", "--token", res["setAsideToken"]])
        self.assertEqual(json.loads(self._op_path().read_text())["setAsideId"], set_aside_id)
        self.assertIs(clockify._fsync_dirs, real)

    def test_failed_clear_marker_of_another_generation_holds_nothing(self):
        self._queue_a_b_and_fail_clear()
        self.assertTrue(clockify.clear_block_op_ids())
        for path in clockify.clear_block_paths():
            data = json.loads(path.read_text())
            self.assertEqual(data["authEpoch"], str(clockify.load_config().get("authEpoch") or ""))
        cfg = clockify.load_config()
        clockify.save_config(dict(cfg, authEpoch="a-newer-generation"))
        self.assertEqual(clockify.clear_block_op_ids(), set())


class V1320LegacyIdentityTests(unittest.TestCase):
    """v1.3.20: no shared fallback identity. Records, journals and markers written by v1.3.16-1.3.18
    (no ids) are migrated to their own random id or identified by their own content."""

    setUp = V135RaceTests.setUp
    tearDown = V135RaceTests.tearDown
    _seed_cache = V135RaceTests._seed_cache
    _pending = V135RaceTests._pending
    _flush = V135RaceTests._flush
    _enqueue = V1312ApprovedSetTests._enqueue
    _queue_a_b_and_fail_clear = V1312ApprovedSetTests._queue_a_b_and_fail_clear
    _clear = V1310QueueStoreTests._clear
    _deny_unlink_of = staticmethod(V1310QueueStoreTests._deny_unlink_of)
    _files = V1314TransitionArchiveTests._files
    _leftovers = V1314TransitionArchiveTests._leftovers
    _held_queue = V1314TransitionArchiveTests._held_queue
    _transitions = V1314TransitionArchiveTests._transitions
    _offline = V1314TransitionArchiveTests._offline
    _crash_during = V1314TransitionArchiveTests._crash_during
    _crash_before_commit = V1315DurabilityTests._crash_before_commit
    _bounded = V1316SetAsideAndBoundedReadTests._bounded
    _main = V1316SetAsideAndBoundedReadTests._main
    _sa = staticmethod(V1316SetAsideAndBoundedReadTests._sa)
    _v1_interrupted = V1316SetAsideAndBoundedReadTests._v1_interrupted
    _set_aside = V1317JournaledDecisionTests._set_aside
    _op_path = V1317JournaledDecisionTests._op_path
    _sa_record = V1317JournaledDecisionTests._sa_record

    # ---- v1.3.18-format files (written exactly as v1.3.18 wrote them) ---------------------------

    def _legacy_set_aside(self, restorable=True, at=None):
        """A set-aside whose record is in v1.3.18 format (no id); returns its record bytes."""
        self._set_aside(restorable=restorable)
        record = json.loads(self._sa_record().read_text())
        for key in ("id", "contentDigest", "legacyToken"):
            record.pop(key, None)
        if at is not None:
            record["at"] = at
        raw = (json.dumps(record, indent=None, sort_keys=True) + "\n").encode()
        self._sa_record().write_bytes(raw)
        return raw

    def _v1318_token(self, raw):
        """The token v1.3.18 issued: digest of the record bytes and each set-aside file."""
        digest = hashlib.sha256(raw)
        for path in clockify._queue_state_paths():
            sa = self._sa(path)
            data = sa.read_bytes() if os.path.lexists(sa) else None
            digest.update(b"\0" + (b"-" if data is None else (b"+" + data)))
        return digest.hexdigest()[:32]

    def _v1318_journal(self, **fields):
        self._op_path().write_text(json.dumps(dict({"version": 1, "at": "2026-12-01T10:00:00Z"}, **fields),
                                              indent=None, sort_keys=True) + "\n")

    def _preserved(self):
        return sorted(self._op_path().parent.glob(self._op_path().name + ".stale-*"))

    def _without_record_writes(self):
        real = clockify._write_private_json

        def _write(path, *a, **kw):
            if Path(path) == clockify.set_aside_manifest_path():
                raise OSError(28, "No space left on device")
            return real(path, *a, **kw)
        return mock.patch.object(clockify, "_write_private_json", side_effect=_write)

    # ---- tests ---------------------------------------------------------------------------------

    def test_stale_completed_legacy_journal_never_hides_a_newer_legacy_set_aside(self):
        self._legacy_set_aside()
        files = {p: self._sa(p).read_bytes() for p in clockify._queue_state_paths()}
        # Left by a v1.3.18 decision on an earlier set-aside whose cleanup did not finish.
        self._v1318_journal(state="completed", action="discard", count=1)
        shown = self._main(["set-config"])
        self.assertTrue(shown["ok"], msg=shown)
        self.assertEqual((shown["setAsideCount"], shown["setAsideIncomplete"]), (2, ""))
        self.assertTrue(shown["setAsideToken"])
        self.assertTrue(shown["setAsideRestorable"])
        self.assertNotIn("finished", shown["setAsideNote"])
        self.assertFalse(self._op_path().exists())  # the stale completed journal is cleaned up
        self.assertRegex(json.loads(self._sa_record().read_text())["id"], r"^[0-9a-f]{32}$")
        for path, data in files.items():
            self.assertEqual(self._sa(path).read_bytes(), data)
        out = self._main(["set-aside-queue", "--action", "restore", "--token", shown["setAsideToken"]])
        self.assertTrue(out["ok"], msg=out)
        for path, data in files.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse(os.path.lexists(self._sa_record()))

    def test_two_legacy_set_asides_in_sequence_have_distinct_identities(self):
        raw = self._legacy_set_aside(restorable=False)
        files = {p: self._sa(p).read_bytes() for p in clockify._queue_state_paths()}
        first = self._main(["set-config"])
        first_id = json.loads(self._sa_record().read_text()).get("id")
        out = self._main(["set-aside-queue", "--action", "discard", "--token", first["setAsideToken"]])
        self.assertTrue(out["ok"], msg=out)
        # A later v1.3.18 set-aside with byte-identical record and files.
        for path, data in files.items():
            self._sa(path).write_bytes(data)
        self._sa_record().write_bytes(raw)
        second = self._main(["set-config"])
        self.assertEqual(second["setAsideCount"], 2)
        refused = self._main(["set-aside-queue", "--action", "discard", "--token", first["setAsideToken"]])
        self.assertFalse(refused["ok"])
        self.assertEqual(self._sa(clockify.pending_path()).read_bytes(), files[clockify.pending_path()])
        self.assertNotEqual(second["setAsideToken"], first["setAsideToken"])
        self.assertNotEqual(json.loads(self._sa_record().read_text())["id"], first_id)

    def test_legacy_resumable_journal_matching_its_set_aside_resumes_with_retry(self):
        raw = self._legacy_set_aside()
        files = {p: self._sa(p).read_bytes() for p in clockify._queue_state_paths()}
        token = self._v1318_token(raw)
        # v1.3.18 journaled a Restore and moved the queue back (queue first) before it stopped.
        self._v1318_journal(action="restore", token=token, count=2, reason="r")
        os.replace(self._sa(clockify.pending_path()), clockify.pending_path())
        shown = self._main(["set-config"])
        self.assertEqual((shown["setAsideIncomplete"], shown["setAsideToken"]), ("restore", token))
        out = self._main(["set-aside-queue", "--action", "restore", "--token", token])  # Retry
        self.assertTrue(out["ok"], msg=out)
        for path, data in files.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse(os.path.lexists(self._sa_record()))
        self.assertFalse(self._op_path().exists())
        self.assertEqual(self._preserved(), [])

    def test_legacy_resumable_journal_not_matching_is_ignored_and_preserved(self):
        self._legacy_set_aside()
        self._v1318_journal(action="restore", token="f" * 32, count=5, reason="an older set-aside")
        journal = self._op_path().read_bytes()
        shown = self._main(["set-config"])
        self.assertEqual(shown["setAsideIncomplete"], "")
        self.assertTrue(shown["setAsideToken"])
        self.assertEqual(shown["setAsideCount"], 2)
        self.assertFalse(self._op_path().exists())
        preserved = self._preserved()
        self.assertEqual(len(preserved), 1)
        self.assertEqual(preserved[0].read_bytes(), journal)  # kept for inspection, never deleted
        out = self._main(["set-aside-queue", "--action", "discard", "--token", shown["setAsideToken"]])
        self.assertTrue(out["ok"], msg=out)
        self.assertEqual(self._preserved()[0].read_bytes(), journal)

    def test_unmatched_legacy_journal_that_cannot_be_moved_aside_never_blocks(self):
        self._legacy_set_aside()
        self._v1318_journal(action="discard", token="f" * 32, count=5, reason="an older set-aside")
        journal = self._op_path().read_bytes()
        real = os.replace

        def _replace(src, dst, *a, **kw):
            if Path(src) == self._op_path():
                raise OSError(5, "Input/output error")
            return real(src, dst, *a, **kw)
        with mock.patch.object(clockify.os, "replace", side_effect=_replace):
            shown = self._main(["set-config"])
            self.assertEqual(shown["setAsideIncomplete"], "")
            self.assertTrue(shown["setAsideToken"])
            self.assertFalse(clockify._set_aside_op_incomplete())  # queue writes and transitions go on
            refused = self._main(["set-aside-queue", "--action", "discard", "--token", shown["setAsideToken"]])
            self.assertFalse(refused["ok"])  # would overwrite it: refused, nothing changed
        self.assertEqual(self._op_path().read_bytes(), journal)
        self.assertTrue(os.path.lexists(self._sa(clockify.pending_path())))

    def test_failed_migration_keeps_a_legacy_set_aside_usable_and_distinct(self):
        raw_a = self._legacy_set_aside(restorable=False)
        with self._without_record_writes():
            shown = self._main(["set-config"])
            again = self._main(["set-config"])
            self.assertEqual(self._sa_record().read_bytes(), raw_a)  # not migrated
            self.assertTrue(shown["setAsideToken"])
            self.assertEqual(again["setAsideToken"], shown["setAsideToken"])
            first_id = clockify.set_aside_state()["id"]
            self._sa_record().write_bytes(raw_a.replace(b'"at": "', b'"at": "1'))  # another legacy instance
            other_id = clockify.set_aside_state()["id"]
            self.assertNotIn(first_id, ("", "legacy"))
            self.assertNotEqual(first_id, other_id)
            self._sa_record().write_bytes(raw_a)
            out = self._main(["set-aside-queue", "--action", "discard", "--token", shown["setAsideToken"]])
            self.assertTrue(out["ok"], msg=out)
        self.assertFalse(os.path.lexists(self._sa(clockify.pending_path())))
        self.assertFalse(os.path.lexists(self._sa_record()))

    def test_decision_started_before_migration_survives_the_migration(self):
        raw = self._legacy_set_aside()
        with self._without_record_writes():
            shown = self._main(["set-config"])
        with mock.patch.object(clockify, "_fsync_dirs", side_effect=OSError(5, "Input/output error")):
            out = self._main(["set-aside-queue", "--action", "restore", "--token", shown["setAsideToken"]])
        self.assertFalse(out["ok"])
        journal = json.loads(self._op_path().read_text())
        self.assertEqual(journal["recordDigest"], hashlib.sha256(raw).hexdigest())
        retry = self._main(["set-config"])  # migrates the record to the journal's own id
        self.assertEqual(json.loads(self._sa_record().read_text())["id"], journal["setAsideId"])
        self.assertEqual((retry["setAsideIncomplete"], retry["setAsideToken"]), ("restore", shown["setAsideToken"]))
        done = self._main(["set-aside-queue", "--action", "restore", "--token", shown["setAsideToken"]])
        self.assertTrue(done["ok"], msg=done)

    def test_markers_from_another_generation_never_hold_even_under_an_unstamped_config(self):
        self._queue_a_b_and_fail_clear()
        cfg = clockify.load_config()
        clockify.save_config(dict(cfg, authEpoch="generation-a"))
        for path in clockify.clear_block_paths():  # written under generation A
            path.write_text(json.dumps(dict(json.loads(path.read_text()), authEpoch="generation-a")))
        self.assertTrue(clockify.clear_block_op_ids())
        cfg = clockify.load_config()
        clockify.save_config({k: v for k, v in cfg.items() if k != "authEpoch"})  # e.g. an old backup restored
        self.assertEqual(clockify.clear_block_op_ids(), set())

if __name__ == "__main__":
    unittest.main()
