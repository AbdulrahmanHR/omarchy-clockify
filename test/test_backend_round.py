#!/usr/bin/env python3
"""Backend tests: set-config workspace switches, export folder, User-Agent, orphaned temporary
files, preference defaults and the JSON contract for failures."""

import contextlib
import importlib.machinery
import importlib.util
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_clockify as base  # noqa: E402  (as a module: its test classes must not be collected twice)

clockify = base.clockify
PLUGIN_DIR = base.PLUGIN_DIR


class _StateCase(unittest.TestCase):
    """Temporary XDG dirs with a connected account (key k1, workspace w1), as in V135RaceTests."""

    setUp = base.V135RaceTests.setUp
    tearDown = base.V135RaceTests.tearDown
    _seed_cache = base.V135RaceTests._seed_cache
    _pending = base.V135RaceTests._pending

    def _op(self, op_id="A"):
        return {"opId": op_id, "kind": "add-manual", "localId": "local:" + op_id, "queuedAt": "2026-12-04T09:00:00Z",
                "body": {"start": "2026-12-04T08:00:00Z", "end": "2026-12-04T08:30:00Z", "description": op_id}}

    def _enqueue(self, op):
        return clockify.enqueue_pending_op(clockify.load_config(), self.ident, self.fp, op)

    def _set_config(self, *argv):
        return clockify.cmd_set_config(clockify.build_parser().parse_args(["set-config", *argv]))

    def _main(self, *argv, status=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = clockify.main(list(argv))
        self.assertEqual(code, status, msg=err.getvalue())
        self.stderr = err.getvalue()
        self.assertEqual(out.getvalue().count("\n"), 1)
        return json.loads(out.getvalue())


class SetConfigWorkspaceTests(_StateCase):
    _files = base.V1314TransitionArchiveTests._files
    _leftovers = base.V1314TransitionArchiveTests._leftovers
    _hold_sync_lock = base.V1313TransitionTests._hold_sync_lock
    _queue_edit_then_create = base.V1313TransitionTests._queue_edit_then_create
    _transition_during_replay_preparation = base.V1313TransitionTests._transition_during_replay_preparation
    ENTRY = base.V1313TransitionTests.ENTRY

    def _connected(self, **extra):
        clockify.save_config(dict({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1", "defaultProjectId": "p1",
                                   "defaultTaskId": "t1", "defaultTagIds": ["g1"], "defaultBillable": True}, **extra))
        self._seed_cache()
        self._enqueue(self._op())
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_another_workspace_is_a_full_account_transition(self):
        self._connected()
        stale_sig = clockify._auth_signature(clockify.load_config())
        res = self._set_config("--workspace", "w2", "--time-step-min", "7")
        cfg = clockify.load_config()
        self.assertEqual((cfg["workspaceId"], cfg["apiKey"], cfg["timeStepMinutes"]), ("w2", "k1", 7))
        self.assertNotIn(cfg["authEpoch"], ("", "e1"))
        self.assertEqual((cfg["defaultProjectId"], cfg["defaultTaskId"], cfg["defaultTagIds"]), ("", "", []))
        self.assertIs(cfg["defaultBillable"], True)  # not tied to a workspace
        # The old queue is gone (not stranded as "another workspace's"), nothing half-settled is left.
        self.assertFalse(clockify.pending_path().exists())
        self.assertFalse(clockify.cache_path().exists())
        self.assertEqual(self._leftovers(), [])
        # The payload describes the new workspace only.
        self.assertTrue(res["ok"] and res["configured"])
        self.assertEqual((res["workspaceId"], res["defaultProjectId"], res["timeStepMinutes"]), ("w2", "", 7))
        self.assertEqual((res["pendingCount"], res["pendingQueueToken"]), (0, ""))
        # A read or write that started before the switch cannot act under the new workspace.
        clockify.save_cache({"configured": True, "userId": "u1", "workspaceId": "w1", "recentEntries": []},
                            expected_auth_sig=stale_sig, auth_fingerprint=self.fp)
        self.assertFalse(clockify.cache_path().exists())
        w2 = clockify.Identity("u1", "w2", "Tester")
        clockify.enqueue_pending_op(cfg, w2, self.fp, self._op("B"))  # the new workspace can queue
        self.assertEqual([o["opId"] for o in clockify.load_pending("w2", "u1", self.fp)], ["B"])
        self.assertEqual(self._set_config("--wrap-text", "true")["workspaceId"], "w2")

    def test_defaults_given_in_the_same_command_are_kept(self):
        self._connected()
        self._set_config("--workspace", "w2", "--project", "p9", "--tags", "g8,g9")
        cfg = clockify.load_config()
        self.assertNotEqual(cfg["authEpoch"], "e1")
        self.assertEqual((cfg["defaultProjectId"], cfg["defaultTaskId"], cfg["defaultTagIds"]), ("p9", "", ["g8", "g9"]))

    def test_same_or_no_workspace_is_a_plain_save_that_never_waits_for_a_replay(self):
        self._connected()
        queue = clockify.pending_path().read_bytes()
        cache = clockify.cache_path().read_bytes()
        self._hold_sync_lock()
        with mock.patch.object(clockify, "TRANSITION_LOCK_TIMEOUT", 0.1):
            for argv in (["--workspace", " w1 ", "--panel-width", "700"], ["--panel-width", "710"]):
                with self.subTest(argv):
                    res = self._set_config(*argv)
                    cfg = clockify.load_config()
                    self.assertEqual((cfg["workspaceId"], cfg["authEpoch"], cfg["defaultProjectId"]), ("w1", "e1", "p1"))
                    self.assertEqual(cfg["panelWidth"], int(argv[-1]))
                    self.assertEqual((res["pendingCount"], res["note"]), (1, "Preferences saved"))
                    self.assertEqual((clockify.pending_path().read_bytes(), clockify.cache_path().read_bytes()), (queue, cache))

    def test_empty_workspace_is_refused_and_nothing_is_saved(self):
        self._connected()
        before = self._files()
        for value in ("", "  "):
            res = self._main("set-config", "--workspace", value, "--panel-width", "700")
            self.assertEqual((res["ok"], res["error"]), (False, "Workspace id cannot be empty"))
            self.assertTrue(res["configured"])
            self.assertEqual(self._files(), before)

    def test_a_bad_value_next_to_a_workspace_changes_nothing(self):
        self._connected()
        before = self._files()
        for bad in (["--billable", "maybe"], ["--daily-target-hours", "nan"], ["--weekly-target-hours", "inf"]):
            with self.subTest(bad):
                with mock.patch.object(clockify, "commit_account_transition", side_effect=AssertionError("validated too late")):
                    self.assertIs(self._main("set-config", "--workspace", "w2", *bad)["ok"], False)
                self.assertEqual(self._files(), before)

    def test_switch_during_a_replay_waits_for_it(self):
        self._transition_during_replay_preparation(lambda: self._set_config("--workspace", "w2"))
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")
        self.assertFalse(clockify.pending_path().exists())

    def test_switch_that_times_out_on_the_lock_reports_it_and_changes_nothing(self):
        self._connected()
        before = self._files()
        self._hold_sync_lock()
        with mock.patch.object(clockify, "TRANSITION_LOCK_TIMEOUT", 0.2):
            res = self._main("set-config", "--workspace", "w2", "--panel-width", "700")
        self.assertEqual((res["ok"], res["error"], res["httpStatus"]), (False, clockify.SYNC_BUSY_MSG, 409))
        self.assertTrue(res["configured"])
        self.assertEqual((res["workspaceId"] or "w1", res["pendingCount"]), ("w1", 1))
        self.assertEqual(self._files(), before)

    def test_a_failed_save_restores_the_old_workspace_and_queue(self):
        self._connected()
        before = self._files()
        with mock.patch.object(clockify, "save_config", side_effect=OSError(28, "No space left on device")):
            res = self._main("set-config", "--workspace", "w2")
        self.assertIs(res["ok"], False)
        self.assertIn("your queued changes are kept", res["error"])
        self.assertEqual(self._files(), before)
        self.assertEqual(self._leftovers(), [])
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_a_crash_is_settled_by_the_next_command(self):
        real_save = clockify.save_config

        def _saved_then_crash(cfg, durable=False):
            real_save(cfg, durable=durable)
            raise base._Crash()

        for name, crash, workspace, queued in (("before the commit", base._Crash(), "w1", ["A"]),
                                               ("after the commit", _saved_then_crash, "w2", [])):
            with self.subTest(name):
                clockify.clear_pending()
                self._connected()
                with mock.patch.object(clockify, "save_config", side_effect=crash), self.assertRaises(base._Crash):
                    self._set_config("--workspace", "w2")
                self.assertTrue(clockify.transition_manifest_path().exists())
                self.assertTrue(self._main("set-config")["ok"])
                self.assertEqual(clockify.load_config()["workspaceId"], workspace)
                self.assertEqual([o["opId"] for o in self._pending()], queued)
                self.assertEqual(self._leftovers(), [])

    def _change_after_first_read(self, workspace):
        """Another process moves to `workspace` right after set-config first read the settings."""
        real, calls = clockify._load_config_for_write, []

        def _load():
            cfg = real()
            calls.append(1)
            if len(calls) == 1:
                clockify.save_config(dict(cfg, workspaceId=workspace, authEpoch="other"))
            return cfg

        return mock.patch.object(clockify, "_load_config_for_write", side_effect=_load)

    def test_the_decision_is_made_again_under_the_lock(self):
        # Looked the same, but another process switched away meanwhile: still a full transition.
        with self._change_after_first_read("w5"):
            self._set_config("--workspace", "w1")
        cfg = clockify.load_config()
        self.assertEqual(cfg["workspaceId"], "w1")
        self.assertNotIn(cfg.get("authEpoch"), (None, "", "other"))
        # Looked different, but another process already switched there: no second transition.
        with self._change_after_first_read("w2"):
            self._set_config("--workspace", "w2", "--panel-width", "700")
        cfg = clockify.load_config()
        self.assertEqual((cfg["workspaceId"], cfg["authEpoch"], cfg["panelWidth"]), ("w2", "other", 700))

    def test_concurrent_switches_saves_and_queue_writes_do_not_deadlock(self):
        self._connected()
        errors = []

        def _loop(step):
            for i in range(6):
                try:
                    step(i)
                except clockify.ApiError:
                    pass  # e.g. queued for a workspace that was just left: refused, not lost silently
                except BaseException as error:
                    errors.append(error)

        steps = (
            lambda i: self._set_config("--workspace", "w%d" % (1 + i % 2)),
            lambda i: self._set_config("--panel-width", str(500 + i)),
            lambda i: self._enqueue(self._op("Q%d" % i)),
            lambda i: clockify.cmd_clear_pending(clockify.build_parser().parse_args(["clear-pending"])),
        )
        threads = [threading.Thread(target=_loop, args=(s,), daemon=True) for s in steps]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertFalse(any(t.is_alive() for t in threads), msg="deadlock")
        self.assertEqual(errors, [])
        cfg = clockify.load_config()
        self.assertEqual((cfg["apiKey"], cfg["workspaceId"], cfg["panelWidth"]), ("k1", "w2", 505))
        self.assertEqual(self._leftovers(), [])


class WorkspaceInUseTests(_StateCase):
    """set-config --workspace and switch-workspace decide the same way what leaving a workspace is."""

    _leftovers = base.V1314TransitionArchiveTests._leftovers
    _hold_sync_lock = base.V1313TransitionTests._hold_sync_lock

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"CLOCKIFY_API_KEY": "k1"})
        env.start()
        self.addCleanup(env.stop)
        clockify.save_config({"defaultProjectId": "p1"})  # key from the environment, no workspace saved

    def _switch(self, workspace):
        ident = clockify.Identity("u1", workspace, "Tester")
        with mock.patch.object(clockify, "open_client", return_value=(base.FakeClockify(), ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            return clockify.cmd_switch_workspace(clockify.build_parser().parse_args(["switch-workspace", "--workspace", workspace]))

    def _both(self, check):
        for name, choose in (("set-config", lambda ws: self._set_config("--workspace", ws)), ("switch-workspace", self._switch)):
            with self.subTest(name):
                clockify.clear_pending()
                clockify.clear_cache()
                clockify.save_config({"defaultProjectId": "p1"})
                check(choose)

    def test_choosing_the_workspace_the_queue_was_written_under_keeps_it(self):
        def check(choose):
            self._seed_cache()
            self._enqueue(self._op())
            choose("w1")
            cfg = clockify.load_config()
            self.assertEqual((cfg["workspaceId"], cfg["defaultProjectId"]), ("w1", "p1"))
            self.assertNotIn("authEpoch", cfg)
            self.assertEqual([o["opId"] for o in self._pending()], ["A"])
            self.assertTrue(clockify.cache_path().exists())
            # The queue decides even without a cache.
            clockify.save_config({})
            clockify.clear_cache()
            choose("w1")
            self.assertEqual([o["opId"] for o in self._pending()], ["A"])

        self._both(check)

    def test_the_cache_alone_identifies_the_workspace(self):
        def check(choose):
            self._seed_cache()
            choose("w1")
            cfg = clockify.load_config()
            self.assertEqual((cfg["workspaceId"], cfg["defaultProjectId"], "authEpoch" in cfg), ("w1", "p1", False))
            self.assertTrue(clockify.cache_path().exists())

        self._both(check)

    def test_another_or_an_unknown_workspace_is_a_real_switch(self):
        def check(choose):
            choose("w1")  # nothing cached or queued: unknown
            self.assertTrue(clockify.load_config().get("authEpoch"))
            clockify.save_config({"defaultProjectId": "p1"})
            self._seed_cache()
            self._enqueue(self._op())
            choose("w2")
            cfg = clockify.load_config()
            self.assertTrue(cfg.get("authEpoch"))
            self.assertEqual((cfg["workspaceId"], cfg["defaultProjectId"]), ("w2", ""))
            self.assertFalse(clockify.pending_path().exists() or clockify.cache_path().exists())
            self.assertEqual(self._leftovers(), [])

        self._both(check)

    def test_state_of_another_key_does_not_count_as_this_workspace(self):
        def check(choose):
            self._seed_cache()
            self._enqueue(self._op())
            with mock.patch.dict(os.environ, {"CLOCKIFY_API_KEY": "k2"}):
                choose("w1")
            self.assertTrue(clockify.load_config().get("authEpoch"))
            self.assertFalse(clockify.pending_path().exists())

        self._both(check)

    def test_without_the_environment_key_the_queue_is_still_recognised(self):
        self._seed_cache()
        self._enqueue(self._op())
        with mock.patch.dict(os.environ, {"CLOCKIFY_API_KEY": ""}):
            self._set_config("--workspace", "w1")
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_saving_the_workspace_in_use_waits_for_a_replay(self):
        # A replay is bound to the saved workspace value: writing it mid-replay would abort the replay.
        self._seed_cache()
        self._enqueue(self._op())
        self._hold_sync_lock()
        with mock.patch.object(clockify, "TRANSITION_LOCK_TIMEOUT", 0.2), self.assertRaises(clockify.SyncBusyError):
            self._set_config("--workspace", "w1")
        self.assertNotIn("workspaceId", clockify.load_config())

    def test_switch_to_the_saved_workspace_keeps_its_queue_but_drops_a_stranded_one(self):
        clockify.save_config({"workspaceId": "w1", "authEpoch": "e1"})
        self._seed_cache()
        self._enqueue(self._op())
        self.assertEqual(self._switch("w1")["note"], "This workspace is already in use")
        self.assertEqual(clockify.load_config()["authEpoch"], "e1")
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])
        with mock.patch.dict(os.environ, {"CLOCKIFY_API_KEY": "k2"}):  # that queue can never be sent now
            self.assertEqual(self._switch("w1")["note"], "Workspace switched")
        self.assertFalse(clockify.pending_path().exists())


class DamagedStateTests(_StateCase):
    """Wrong types in a state file never cost the JSON answer, and never lift a hold."""

    def _write(self, path, data):
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def _marker(self, **fields):
        return dict({"version": 2, "opIds": ["other"], "pendingPath": str(clockify.pending_path()), "authEpoch": ""}, **fields)

    def test_quota_file(self):
        now = int(time.time())
        for entry in ({"timestamps": 1}, {"exhaustedUntil": "x"}, {"timestamps": "abc", "exhaustedUntil": []}, [],
                      {"timestamps": [None, "x", True, {}, 10 ** 400, now - 5], "exhaustedUntil": 10 ** 400}):
            with self.subTest(str(entry)[:60]):
                self._write(clockify.quota_path(), {"version": 1, "workspaces": {"w1": entry}})
                self.assertTrue(self._main("set-config")["ok"])
                res = self._main("set-config", "--billable", "maybe")
                self.assertIn("boolean", res["error"])
                self.assertIs(res["quotaExhausted"], False)
                clockify.record_workspace_request("w1", 200)
                self.assertGreaterEqual(clockify.quota_status("w1", {})["quotaUsed"], 1)
        self._write(clockify.quota_path(), '{"version": 1, "workspaces": {"w1": {"timestamps": [NaN, Infinity], "exhaustedUntil": Infinity}}}')
        self.assertTrue(self._main("set-config")["ok"])

    def test_default_tags(self):
        for value in (5, "g1", {"a": 1}, True):
            with self.subTest(value):
                clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "defaultTagIds": value})
                res = self._main("set-config")
                self.assertEqual((res["ok"], res["defaultTagIds"]), (True, []))
                self.assertIn("boolean", self._main("set-config", "--billable", "maybe")["error"])

    def test_a_damaged_marker_holds_the_whole_queue(self):
        self._seed_cache()
        self._enqueue(self._op())
        api = base.FakeClockify()
        damaged = ("", "{", "[]", '"x"', self._marker(opIds=1), self._marker(opIds=[1]), self._marker(opIds=None),
                   self._marker(version=1), self._marker(pendingPath=3), self._marker(pendingPath=""), self._marker(authEpoch=7),
                   self._marker(opIds=1, released="yes"))
        for path in clockify.clear_block_paths():
            for data in damaged:
                with self.subTest(copy=path.parent.name, data=data):
                    self._write(path, data)
                    self.assertTrue(self._main("set-config")["pendingClearBlocked"])
                    res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key")
                    self.assertTrue(res["clearBlocked"])
                    self.assertEqual(api.calls, [])
                    self.assertTrue(path.exists())
            path.unlink()

    def test_a_damaged_marker_also_holds_later_changes_and_goes_once_the_user_sends(self):
        self._seed_cache()
        self._enqueue(self._op("A"))
        marker = clockify.clear_block_paths()[1]
        self._write(marker, self._marker(opIds=1))
        self._enqueue(self._op("B"))
        self.assertTrue(all(o.get("clearHeld") for o in self._pending()[1:]))
        api = base.FakeClockify()
        res = clockify.flush_pending(clockify.load_config(), api, self.ident, "api-key", user_sync=True,
                                     queue_token_arg=clockify.pending_queue_token())
        self.assertEqual((res["synced"], res["remaining"]), (2, 0))
        self.assertFalse(clockify.clear_block_active())
        self.assertFalse(marker.exists())

    def test_markers_that_hold_nothing_here_still_do_not(self):
        self._seed_cache()
        self._enqueue(self._op())
        for data in (self._marker(), self._marker(opIds=[]), self._marker(pendingPath="/elsewhere", opIds=1),
                     self._marker(authEpoch="older", opIds=["A"]), self._marker(released=True)):
            with self.subTest(data=data):
                self._write(clockify.clear_block_paths()[1], data)
                self.assertFalse(clockify.held_op_ids(self._pending()))

    def test_the_error_answer_survives_whatever_failed(self):
        for name in ("load_config", "_apply_prefs_to_payload", "resolve_auth", "_credential_fingerprint", "load_cache",
                     "quota_status", "pending_snapshot", "_is_desktop_session_expired"):
            with self.subTest(name):
                with mock.patch.object(clockify, "cmd_status", side_effect=TypeError("first failure")), \
                     mock.patch.object(clockify, name, side_effect=TypeError("again")):
                    res = self._main("status")
                self.assertIs(res["ok"], False)
                self.assertIn("first failure", res["error"])
                if name in ("resolve_auth", "_credential_fingerprint"):
                    self.assertNotIn("configured", res)  # unknown is not "disconnected"
                if name in ("quota_status", "pending_snapshot"):
                    self.assertTrue(res["configured"])
                    self.assertNotIn("pendingCount", res)  # unknown is not "nothing queued"


class ErrorStateTests(_StateCase):
    def test_desktop_session_expired_is_truthful(self):
        for config, token, want in (({"useDesktopSession": True}, "", True), ({"useDesktopSession": True}, "tok", False),
                                    ({"apiKey": "k1", "useDesktopSession": True}, "", False), ({}, "", False)):
            with self.subTest(config=config, token=token):
                clockify.save_config(config)
                with mock.patch.object(clockify, "_discover_desktop_access_token", return_value=token):
                    for argv, status in ((["set-config", "--billable", "maybe"], 0), (["set-config", "--panel-width", "x"], 2)):
                        self.assertIs(self._main(*argv, status=status)["desktopSessionExpired"], want)
                    with mock.patch.object(clockify, "cmd_status", side_effect=RuntimeError("boom")):
                        self.assertIs(self._main("status")["desktopSessionExpired"], want)

    BAD_KEYS = ("SECRET\rKEY", "SECRET\x00KEY", "SECRET\tKEY", "SECRET\x7fKEY", "SECRET\u2019KEY", "SECRET\u00e9KEY", "SECRET\udcffKEY")

    def _assert_silent(self, res):
        self.assertIs(res["ok"], False)
        self.assertIn("control or non-ASCII", res["error"])
        text = json.dumps(res) + self.stderr
        self.assertNotIn("SECRET", text)
        self.assertNotIn("KEY", text)

    def test_a_key_that_cannot_be_sent_is_refused_without_repeating_it(self):
        before = clockify.config_path().read_bytes()
        addresses = mock.patch.object(clockify.Api, "_resolve", return_value=[(2, ("192.0.2.1", 443))])
        opened = mock.patch.object(clockify.Api, "_open", return_value=clockify.http.client.HTTPSConnection("192.0.2.1"))
        connect = mock.patch.object(clockify.http.client.HTTPSConnection, "connect", side_effect=OSError("no network in tests"))
        with addresses, opened, connect:
            for key in self.BAD_KEYS:
                with self.subTest(repr(key)):
                    with mock.patch.object(sys, "stdin", io.StringIO(key + "\n", newline="\n")):
                        self._assert_silent(self._main("set-key"))
                    self.assertEqual(clockify.config_path().read_bytes(), before)
                    if "\x00" not in key:
                        with mock.patch.dict(os.environ, {"CLOCKIFY_API_KEY": key}):
                            clockify.save_config({"workspaceId": "w1"})
                            self._assert_silent(self._main("status"))
                    clockify.save_config({"apiKey": key, "workspaceId": "w1"})
                    res = self._main("status")
                    self._assert_silent(res)
                    self.assertTrue(res["configured"])
                    clockify.config_path().write_bytes(before)

    def test_undecodable_or_missing_key_on_stdin(self):
        with mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"SECRET\xffKEY\n"), encoding="utf-8")):
            self._assert_silent(self._main("set-key"))
        with mock.patch.object(sys, "stdin", io.StringIO("\n")):
            res = self._main("set-key")
        self.assertEqual((res["ok"], res["error"], res["configured"]), (False, "No API key received", True))


class SetConfigFailureTests(_StateCase):
    def _refused(self, *argv, status=0):
        before = clockify.config_path().read_bytes()
        res = self._main("set-config", *argv, status=status)
        self.assertIs(res["ok"], False, msg=argv)
        self.assertTrue(res["error"], msg=argv)
        self.assertTrue(res["configured"], msg=argv)  # a failed save never looks like a lost connection
        self.assertEqual(res["authSource"], "api-key", msg=argv)
        self.assertEqual(clockify.config_path().read_bytes(), before, msg=argv)
        return res

    def test_command_line_errors_are_json(self):
        for argv in (["--panel-width", "abc"], ["--daily-target-hours", "x"], ["--week-start", "friday"],
                     ["--no-such-option", "1"], ["--panel-width"]):
            with self.subTest(argv):
                self.assertIn(argv[0], self._refused(*argv, status=2)["error"])
                self.assertIn("usage:", self.stderr)
        self.assertIs(self._main("no-such-command", status=2)["ok"], False)
        self.assertIs(self._main(status=2)["ok"], False)

    def test_command_line_error_of_the_real_process_is_argparse_plus_json(self):
        proc = subprocess.run([sys.executable, "-B", str(PLUGIN_DIR / "clockify.py"), "set-config", "--panel-width", "abc"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertTrue(proc.stderr.startswith("usage: clockify.py set-config"), msg=proc.stderr)
        self.assertTrue(proc.stderr.endswith("error: argument --panel-width: invalid int value: 'abc'\n"), msg=proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual((res["ok"], res["configured"]), (False, True))
        self.assertIn("invalid int value", res["error"])

    def test_help_still_prints_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            clockify.main(["set-config", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--panel-width", out.getvalue())

    def test_values_are_validated(self):
        self._refused("--billable", "maybe")
        for option in ("--daily-target-hours", "--weekly-target-hours"):
            for value in ("nan", "inf", "-inf", "1e999"):
                with self.subTest(option=option, value=value):
                    self.assertIn("must be a number of hours", self._refused("%s=%s" % (option, value))["error"])
        res = self._main("set-config", "--daily-target-hours", "7.256", "--weekly-target-hours", "500")
        self.assertEqual((res["dailyTargetHours"], res["weeklyTargetHours"]), (7.26, 168.0))

    def test_unwritable_settings_are_reported(self):
        with mock.patch.object(clockify.os, "replace", side_effect=PermissionError(13, "Permission denied")):
            self.assertIn("Could not save the preferences", self._refused("--panel-width", "700")["error"])

    def test_unreadable_settings_are_reported_and_kept(self):
        clockify.config_path().write_text("{broken", encoding="utf-8")
        res = self._main("set-config", "--panel-width", "700")
        self.assertIs(res["ok"], False)
        self.assertIn("not valid JSON", res["error"])
        self.assertEqual(clockify.config_path().read_text(encoding="utf-8"), "{broken")

    @unittest.skipIf(os.getuid() == 0, "root ignores directory permissions")
    def test_a_config_directory_that_cannot_be_created_is_reported(self):
        root = Path(self._tmp.name) / "locked"
        root.mkdir()
        root.chmod(0o500)
        self.addCleanup(lambda: root.exists() and root.chmod(0o700))
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root), "CLOCKIFY_API_KEY": "k1"}):
            res = self._main("set-config", "--panel-width", "700")
        root.chmod(0o700)
        self.assertIs(res["ok"], False)
        self.assertIn("Permission denied", res["error"])

    def test_unexpected_failure_keeps_the_connection_state(self):
        self._seed_cache()
        self._enqueue(self._op())
        with mock.patch.object(clockify, "cmd_set_config", side_effect=RuntimeError("boom")):
            res = self._refused("--panel-width", "700")
        self.assertIn("boom", res["error"])
        self.assertEqual(res["pendingCount"], 1)

    def test_non_finite_numbers_in_the_settings_file_fall_back_to_defaults(self):
        clockify.config_path().write_text('{"apiKey": "k1", "workspaceId": "w1", "dailyTargetHours": NaN, '
                                          '"weeklyTargetHours": Infinity, "panelWidth": Infinity}', encoding="utf-8")
        res = self._main("set-config")
        self.assertTrue(res["ok"])
        self.assertEqual((res["dailyTargetHours"], res["weeklyTargetHours"], res["panelWidth"]), (8.0, 40.0, 560))


class ExportFolderTests(_StateCase):
    def setUp(self):
        super().setUp()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("XDG_DOWNLOAD_DIR", None)
        self.user_dirs = Path(os.environ["XDG_CONFIG_HOME"]) / "user-dirs.dirs"

    def _export(self, *argv):
        api = mock.MagicMock()
        with mock.patch.object(clockify, "open_client", return_value=(api, self.ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"recentEntries": []}), \
             mock.patch.object(clockify, "remember_host"):
            return self._main("export-csv", "--start-date", "2026-12-01", "--end-date", "2026-12-04", *argv)

    def _lands_in(self, folder):
        res = self._export()
        path = Path(folder) / "clockify-report-2026-12-01_to_2026-12-04.csv"
        self.assertTrue(res["ok"], msg=res["error"])
        self.assertEqual(res["exportPath"], str(path))
        self.assertIn(path.name, res["note"])
        self.assertTrue(path.is_file())
        path.unlink()

    def test_folder_order(self):
        home, tmp = self.home, Path(self._tmp.name)
        self._lands_in(home / "Downloads")  # nothing configured
        self.user_dirs.write_text('# comment\nXDG_DESKTOP_DIR="$HOME/Desk"\nXDG_DOWNLOAD_DIR="$HOME/My Files/dl"\n')
        self._lands_in(home / "My Files" / "dl")
        self.user_dirs.write_text('XDG_DOWNLOAD_DIR="%s/abs"\n' % tmp)
        self._lands_in(tmp / "abs")
        with mock.patch.dict(os.environ, {"XDG_DOWNLOAD_DIR": str(tmp / "env")}):
            self._lands_in(tmp / "env")
        with mock.patch.dict(os.environ, {"XDG_DOWNLOAD_DIR": "relative/dir"}):
            self._lands_in(tmp / "abs")  # ignored: next source
        for disabled in (str(home), str(home) + "/"):
            with mock.patch.dict(os.environ, {"XDG_DOWNLOAD_DIR": disabled}):
                self._lands_in(home / "Downloads")

    def test_user_dirs_file_is_data(self):
        home = self.home
        marker = Path(self._tmp.name) / "evaluated"
        cases = {
            '"$HOME/"': home / "Downloads",  # disabled
            '"$HOME"': home / "Downloads",
            '"Downloads"': home / "Downloads",
            '"../x"': home / "Downloads",
            '"$HOMEX/x"': home / "Downloads",
            '"$OTHER/x"': home / "Downloads",
            '"$HOME/$(touch %s)"' % marker: home / "Downloads",
            '"$HOME/`touch %s`"' % marker: home / "Downloads",
            '"$HOME/x"; touch %s' % marker: home / "Downloads",
            '$HOME/unquoted': home / "Downloads",
            '"$HOME/nul\0x"': home / "Downloads",
            '"$HOME/a \\"q\\" \\$b"': home / 'a "q" $b',
            '"$HOME/x" # my downloads "here"': home / "x",
            '"$HOME/x"\t#': home / "x",
            '"$HOME/x"#glued': home / "Downloads",
            '"$HOME/a # b"': home / "a # b",
        }
        for value, want in cases.items():
            with self.subTest(value):
                self.user_dirs.write_text("XDG_DOWNLOAD_DIR=%s\n" % value)
                self.assertEqual(clockify.default_download_dir(), want)
        self.assertFalse(marker.exists())
        self.user_dirs.write_text('XDG_DOWNLOAD_DIR="$HOME/one"\nXDG_DOWNLOAD_DIR="$HOME/two"\nXDG_DOWNLOAD_DIR="bad"\n')
        self.assertEqual(clockify.default_download_dir(), home / "two")

    def test_user_dirs_file_is_read_bounded_and_never_blocks(self):
        fallback = self.home / "Downloads"
        self.user_dirs.write_text('XDG_DOWNLOAD_DIR="$HOME/dl"\n' + "#" * clockify.USER_DIRS_READ_CAP)
        self.assertEqual(clockify.default_download_dir(), fallback)
        self.user_dirs.write_bytes(b'XDG_DOWNLOAD_DIR="$HOME/dl"\n\xff\xfe')
        self.assertEqual(clockify.default_download_dir(), fallback)
        self.user_dirs.unlink()
        os.mkfifo(self.user_dirs)
        self.assertEqual(clockify.default_download_dir(), fallback)
        self.user_dirs.unlink()
        real = self.user_dirs.with_name("dotfiles-user-dirs")
        real.write_text('XDG_DOWNLOAD_DIR="$HOME/linked"\n')
        self.user_dirs.symlink_to(real)
        self.assertEqual(clockify.default_download_dir(), self.home / "linked")

    def test_explicit_output_wins_and_an_unusable_folder_is_a_clear_error(self):
        out = Path(self._tmp.name) / "mine.csv"
        with mock.patch.dict(os.environ, {"XDG_DOWNLOAD_DIR": str(Path(self._tmp.name) / "env")}):
            self.assertEqual(self._export("--output", str(out))["exportPath"], str(out))
        blocker = Path(self._tmp.name) / "file"
        blocker.write_text("x")
        with mock.patch.dict(os.environ, {"XDG_DOWNLOAD_DIR": str(blocker / "sub")}):
            res = self._export()
        self.assertIs(res["ok"], False)
        self.assertIn("Cannot write the report to %s" % (blocker / "sub"), res["error"])
        self.assertTrue(res["configured"])


class UserAgentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "plugin").mkdir()
        (self.dir / "bin").mkdir()
        shutil.copy(PLUGIN_DIR / "clockify.py", self.dir / "plugin" / "clockify.py")
        self.manifest = self.dir / "plugin" / "manifest.json"
        self.link = self.dir / "bin" / "clockify-ctl"
        self.link.symlink_to(self.dir / "plugin" / "clockify.py")

    def _user_agent(self):
        loader = importlib.machinery.SourceFileLoader("clockify_ctl_copy", str(self.link))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        return module.user_agent()

    def test_version_comes_from_the_manifest_beside_the_resolved_file(self):
        (self.dir / "bin" / "manifest.json").write_text('{"version": "9.9.9"}')
        self.manifest.write_text('{"version": "1.4.0"}')
        self.assertEqual(self._user_agent(), "omarchy-clockify/1.4.0")

    def test_fallback_without_a_plain_version(self):
        self.assertEqual(self._user_agent(), "omarchy-clockify")  # no manifest
        for text in ('{"version": "1.0\\r\\nX-Evil: 1"}', '{"version": "1.0\\n"}', '{"version": 1.4}', '{"version": ""}', "[]", "{",
                     '{"version": "%s"}' % ("1" * 400), '{"version": "1.4.0", "x": "%s"}' % ("y" * clockify.MANIFEST_READ_CAP)):
            with self.subTest(text[:40]):
                self.manifest.write_text(text)
                self.assertEqual(self._user_agent(), "omarchy-clockify")
        self.manifest.unlink()
        os.mkfifo(self.manifest)
        self.assertEqual(self._user_agent(), "omarchy-clockify")

    def test_the_repo_version_is_what_requests_send(self):
        version = json.loads((PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))["version"]
        api = clockify.Api("k1", addresses=[(2, ("192.0.2.1", 443))])
        response = mock.MagicMock(status=200)
        response.read.return_value = b"{}"
        response.getheader.return_value = None
        conn = mock.MagicMock()
        conn.getresponse.return_value = response
        with mock.patch.object(api, "_open", return_value=conn):
            api.call("GET", "/user")
        self.assertEqual(conn.request.call_args.args[3]["User-Agent"], "omarchy-clockify/" + version)


class OrphanTempFileTests(_StateCase):
    def _aged(self, path, content="secret", hours=2.0):
        path.write_text(content)
        stamp = time.time() - hours * 3600
        os.utime(path, (stamp, stamp))
        return path

    def test_file_left_by_a_killed_write_is_removed_by_the_next_command_once_old(self):
        code = ("import os, sys; sys.path.insert(0, %r); import clockify\n"
                "clockify.os.replace = lambda *a: os._exit(9)\n"
                "clockify.save_config({'apiKey': 'k-secret'})\n" % str(PLUGIN_DIR))
        self.assertEqual(subprocess.run([sys.executable, "-B", "-c", code], timeout=30).returncode, 9)
        left = [p for p in clockify.config_path().parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(len(left), 1)
        self.assertIn("k-secret", left[0].read_text())
        self._main("set-config")
        self.assertTrue(left[0].exists())  # it could be a write in progress
        stamp = time.time() - 3700
        os.utime(left[0], (stamp, stamp))
        self._main("set-config")
        self.assertFalse(left[0].exists())
        self.assertEqual(clockify.load_config()["apiKey"], "k1")

    def test_every_state_file_and_directory_is_covered(self):
        written = set()
        real = clockify._write_private_json

        def _write(path, *a, **kw):
            written.add(Path(path))
            return real(path, *a, **kw)

        with mock.patch.object(clockify, "_write_private_json", side_effect=_write):  # what the writer is really given
            self._seed_cache()
            self._enqueue(self._op())
            clockify.record_workspace_request("w1", 200)
            with clockify._state_lock():
                clockify._record_confirmed_id_locked("w1", "u1", self.fp, "local:x", "srv-x")
            clockify.write_clear_block(["A"])
            self._set_config("--workspace", "w2")
        self.assertLessEqual(written, set(clockify._private_json_paths()))
        self.assertGreaterEqual(len(written), 7)
        state, run = clockify.config_path().parent, Path(os.environ["XDG_RUNTIME_DIR"])
        names = ["clockify.json"] + ["clockify-%s.json" % n for n in (
            "cache", "quota", "pending", "confirmed-ids", "transition", "set-aside", "set-aside-op", "clear-blocked")]
        self.assertEqual({p for p in clockify._private_json_paths()},
                         {state / n for n in names} | {run / "clockify-clear-blocked.json"})
        files = [self._aged(p.with_name(".%s.ab_d9xyz.tmp" % p.name)) for p in clockify._private_json_paths()]
        self.assertEqual({p.parent for p in files}, {clockify.config_path().parent, Path(os.environ["XDG_RUNTIME_DIR"])})
        clockify.sweep_orphan_temp_files()
        self.assertEqual([p for p in files if p.exists()], [])

    def test_nothing_else_is_touched(self):
        state, run = clockify.config_path().parent, Path(os.environ["XDG_RUNTIME_DIR"])
        names = [
            "clockify.json.tmp", ".clockify.json.tmp", "clockify.json.abcdefgh.tmp", ".clockify.json.abcdefg.tmp",
            ".clockify.json.abcdefghi.tmp", ".clockify.json.ABCDEFGH.tmp", ".clockify.json.abcdefgh.tmp.bak",
            ".clockify.json.abcd.fgh.tmp", ".clockify.json.abcdefgh", ".other.json.abcdefgh.tmp", ".shell.json.abcdefgh.tmp",
            "clockify-pending.json.transition-archive", "clockify-pending.json.set-aside",
            ".clockify-pending.json.set-aside.abcdefgh.tmp", ".clockify-pending.json.transition-archive.abcdefgh.tmp",
            "clockify-set-aside-op.json.stale-0123456789ab", "clockify.lock", "clockify-sync.lock",
        ]
        kept = [self._aged(state / n) for n in names]
        kept.append(self._aged(run / ".clockify.json.abcdefgh.tmp"))  # the settings are never written there
        kept.append(self._aged(state / ".clockify.json.recent00.tmp", hours=0.9))
        kept.append(self._aged(state / ".clockify.json.future00.tmp", hours=-5))
        target = self._aged(state / "elsewhere")
        link = state / ".clockify.json.symlink0.tmp"
        link.symlink_to(target)
        os.utime(link, (1, 1), follow_symlinks=False)
        hard = state / ".clockify.json.hardlink.tmp"
        os.link(target, hard)
        folder = state / ".clockify.json.folder00.tmp"
        folder.mkdir()
        os.utime(folder, (1, 1))
        fifo = state / ".clockify.json.fifo0000.tmp"
        os.mkfifo(fifo)
        os.utime(fifo, (1, 1))
        kept += [target, hard, folder, fifo]
        orphan = self._aged(state / ".clockify.json.abcdefgh.tmp")
        with mock.patch.object(clockify.os, "getuid", return_value=os.getuid() + 1):
            clockify.sweep_orphan_temp_files()
        self.assertTrue(orphan.exists())  # not ours
        clockify.sweep_orphan_temp_files()
        self.assertFalse(orphan.exists())
        self.assertEqual([str(p) for p in kept if not p.exists()], [])
        self.assertTrue(link.is_symlink())

    def test_files_are_removed_only_under_the_state_lock(self):
        orphan = self._aged(clockify.config_path().parent / ".clockify.json.abcdefgh.tmp")
        held, release = threading.Event(), threading.Event()

        def _writer():
            with clockify._state_lock():
                held.set()
                release.wait(5)
                os.utime(orphan)  # a slow write that is still going on

        writer = threading.Thread(target=_writer)
        writer.start()
        self.addCleanup(writer.join, 5)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        sweeper = threading.Thread(target=clockify.sweep_orphan_temp_files)
        sweeper.start()
        sweeper.join(0.3)
        self.assertTrue(sweeper.is_alive(), msg="did not wait for the lock")
        self.assertTrue(orphan.exists())
        release.set()
        sweeper.join(5)
        self.assertTrue(orphan.exists())  # looked at again under the lock: no longer old

    def test_it_never_fails_a_command_and_takes_no_lock_without_orphans(self):
        with mock.patch.object(clockify, "_state_lock", side_effect=AssertionError("no lock needed")):
            clockify.sweep_orphan_temp_files()
        orphan = self._aged(clockify.config_path().parent / ".clockify.json.abcdefgh.tmp")
        for patch in (mock.patch.object(clockify.os, "unlink", side_effect=PermissionError(13, "no")),
                      mock.patch.object(clockify.os, "listdir", side_effect=RuntimeError("odd"))):
            with patch:
                clockify.sweep_orphan_temp_files()
        with mock.patch.object(clockify.os, "unlink", side_effect=PermissionError(13, "no")):
            self.assertTrue(self._main("set-config")["ok"])
        self.assertTrue(orphan.exists())


class DefaultsAndRemovedCodeTests(_StateCase):
    def test_pomodoro_is_on_unless_turned_off(self):
        self.assertIs(clockify.base_payload()["pomodoroEnabled"], True)
        self.assertIs(self._main("set-config")["pomodoroEnabled"], True)
        self.assertIs(self._main("set-config", "--pomodoro", "false")["pomodoroEnabled"], False)
        self.assertIs(self._main("set-config")["pomodoroEnabled"], False)

    def test_payloads_carry_the_count_but_no_summary_text(self):
        self._seed_cache()
        self._enqueue(self._op())
        for argv in (["set-config"], ["status", "--from-cache"], ["set-config", "--billable", "maybe"]):
            res = self._main(*argv)
            self.assertEqual(res["pendingCount"], 1, msg=argv)
            self.assertNotIn("pendingSummary", res, msg=argv)
        self.assertNotIn("pendingSummary", clockify.base_payload())

    def test_dead_helpers_are_gone(self):
        for name in ("save_pending", "_unlink_durably", "_pending_summary_text"):
            self.assertFalse(hasattr(clockify, name), msg=name)
        self.assertNotIn("verified", inspect.signature(clockify.stop_running).parameters)


if __name__ == "__main__":
    unittest.main()
