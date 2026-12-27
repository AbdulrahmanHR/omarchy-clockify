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
REAL_API = clockify.Api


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

    def _mock_api(self, *workspaces):
        """Every Api the commands create is this in-memory one, listing these workspaces."""
        api = base.FakeClockify()
        if workspaces:
            api.workspaces = [{"id": w, "name": w} for w in workspaces]
        patcher = mock.patch.object(clockify, "Api", return_value=api)
        patcher.start()
        self.addCleanup(patcher.stop)
        return api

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

    def setUp(self):
        super().setUp()
        self.api = self._mock_api()

    def _connected(self, **extra):
        clockify.save_config(dict({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1", "defaultProjectId": "p1",
                                   "defaultTaskId": "t1", "defaultTagIds": ["g1"], "defaultBillable": True}, **extra))
        self._seed_cache()
        self._enqueue(self._op())
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_another_workspace_is_a_full_account_transition(self):
        self._connected()
        stale_sig = clockify._auth_signature(clockify.load_config())
        res = self._set_config("--workspace", "w2", "--time-step-min", "7", *base.discard_queue_args())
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
        self._set_config("--workspace", "w2", "--project", "p9", "--tags", "g8,g9", *base.discard_queue_args())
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
        clockify.Api.assert_not_called()  # and never needs the network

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
                    self.assertIs(self._main("set-config", "--workspace", "w2", *base.discard_queue_args(), *bad)["ok"], False)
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
            res = self._main("set-config", "--workspace", "w2", "--panel-width", "700", *base.discard_queue_args())
        self.assertEqual((res["ok"], res["error"], res["httpStatus"]), (False, clockify.SYNC_BUSY_MSG, 409))
        self.assertTrue(res["configured"])
        self.assertEqual((res["workspaceId"] or "w1", res["pendingCount"]), ("w1", 1))
        self.assertEqual(self._files(), before)

    def test_a_failed_save_restores_the_old_workspace_and_queue(self):
        self._connected()
        before = self._files()
        with mock.patch.object(clockify, "save_config", side_effect=OSError(28, "No space left on device")):
            res = self._main("set-config", "--workspace", "w2", *base.discard_queue_args())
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
                    self._set_config("--workspace", "w2", *base.discard_queue_args())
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

        def _switch(i):  # confirms whatever is queued until it goes through
            token = []
            while True:
                try:
                    return self._set_config("--workspace", "w%d" % (1 + i % 2), *token)
                except clockify.WorkspaceSwitchBlocked as error:
                    token = ["--discard-queue", error.fields["workspaceSwitchToken"]]

        steps = (
            _switch,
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
        self.api = self._mock_api()

    def _switch(self, workspace, *argv):
        ident = clockify.Identity("u1", workspace, "Tester")
        with mock.patch.object(clockify, "open_client", return_value=(base.FakeClockify(), ident, "api-key")), \
             mock.patch.object(clockify, "snapshot", return_value={"ok": True, "configured": True}):
            return clockify.cmd_switch_workspace(clockify.build_parser().parse_args(["switch-workspace", "--workspace", workspace, *argv]))

    def _both(self, check):
        for name, choose in (("set-config", lambda ws, *argv: self._set_config("--workspace", ws, *argv)), ("switch-workspace", self._switch)):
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
            clockify.Api.assert_not_called()  # not a switch: nothing to verify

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
            choose("w2", *base.discard_queue_args())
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
                with self.assertRaises(clockify.WorkspaceSwitchBlocked) as ctx:
                    choose("w1")
                self.assertEqual([o["opId"] for o in self._pending()], ["A"])
                choose("w1", "--discard-queue", ctx.exception.fields["workspaceSwitchToken"])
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
            with self.assertRaises(clockify.WorkspaceSwitchBlocked) as ctx:
                self._switch("w1")
            self.assertTrue(clockify.pending_path().exists())
            res = self._switch("w1", "--discard-queue", ctx.exception.fields["workspaceSwitchToken"])
            self.assertEqual(res["note"], "Workspace switched")
        self.assertFalse(clockify.pending_path().exists())


class WorkspaceSwitchGuardTests(_StateCase):
    """Leaving the workspace in use needs Clockify to list the new one, and never deletes unsent
    changes without a confirmation of exactly those. Same rules for both commands."""

    _leftovers = base.V1314TransitionArchiveTests._leftovers
    SWITCH_FIELDS = {"workspaceSwitchBlocked", "workspaceSwitchTarget", "workspaceSwitchPendingCount", "workspaceSwitchToken"}

    def setUp(self):
        super().setUp()
        self.api = self._mock_api("w1", "w2")
        self.real_load = clockify.open_client, clockify.snapshot
        for attr, value in (("open_client", (self.api, clockify.Identity("u1", "w2", "Tester"), "api-key")),
                            ("snapshot", {"ok": True, "configured": True})):
            patcher = mock.patch.object(clockify, attr, side_effect=lambda *a, _v=value, **kw: _v)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _state(self):
        root = Path(os.environ["XDG_CONFIG_HOME"])
        return {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file() and not p.name.endswith(".lock")}

    def _each_command(self):
        """Per command: a fresh connected account with one unsent change, and a runner."""
        for command, extra in (("switch-workspace", []), ("set-config", ["--panel-width", "700"])):
            with self.subTest(command):
                for path in clockify._queue_state_paths():
                    path.unlink(missing_ok=True)
                clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1", "defaultProjectId": "p1"})
                self._seed_cache()
                self._enqueue(self._op())
                self.api.calls.clear()
                self.api.hooks.clear()
                yield lambda ws, *argv, _c=command, _e=extra: self._main(_c, "--workspace", ws, *_e, *argv)

    def _assert_refused(self, res, before, status, *words):
        self.assertEqual((res["ok"], res["httpStatus"]), (False, status), msg=res)
        for word in words:
            self.assertIn(word, res["error"])
        self.assertEqual(self._state(), before)

    def _assert_blocked(self, res, before, count):
        self._assert_refused(res, before, 409, "%d change%s not been sent" % (count, " has" if count == 1 else "s have"), "nothing was changed")
        self.assertEqual({k: res[k] for k in self.SWITCH_FIELDS}, {
            "workspaceSwitchBlocked": True, "workspaceSwitchTarget": "w2", "workspaceSwitchPendingCount": count,
            "workspaceSwitchToken": clockify.pending_queue_token()})
        self.assertTrue(res["workspaceSwitchToken"])

    def _assert_switched(self, res):
        self.assertTrue(res["ok"], msg=res)
        self.assertFalse(self.SWITCH_FIELDS & set(res))
        cfg = clockify.load_config()
        self.assertEqual((cfg["workspaceId"], cfg["defaultProjectId"]), ("w2", ""))
        self.assertNotEqual(cfg["authEpoch"], "e1")
        self.assertFalse(clockify.pending_path().exists())
        self.assertEqual(self._leftovers(), [])

    def test_a_mistyped_workspace_is_refused_even_when_confirmed(self):
        for run in self._each_command():
            before = self._state()
            for typed in ("w22", "W2", "w", "nope"):
                for confirm in ([], base.discard_queue_args()):
                    res = run(typed, *confirm)
                    self._assert_refused(res, before, 404, typed, "nothing was changed")
                    self.assertFalse(self.SWITCH_FIELDS & set(res))  # no confirmation is asked for it
            self.assertEqual({c[:2] for c in self.api.calls}, {("GET", "/workspaces")})

    def test_a_failed_check_changes_nothing(self):
        def _raises(error):
            def _hook(*_a):
                raise error
            return _hook

        cases = {
            "offline": (_raises(clockify.ApiError("Clockify did not answer (timed out after 5s)")), 0),
            "401": (_raises(clockify.ApiError("Clockify rejected credentials", 401)), 401),
            "403": (_raises(clockify.ApiError("Clockify denied the request", 403)), 403),
            "429": (_raises(clockify.ApiError("Clockify rate limit reached", 429, retry_after=120)), 429),
            "500": (_raises(clockify.ApiError("Clockify returned HTTP 500", 500)), 500),
            "object": (lambda *a: {"id": "w2"}, 0),
            "text": (lambda *a: "w2", 0),
            "odd items": (lambda *a: ["w2", None, 5, ["w2"], {"id": ["w2"]}, {"name": "w2"}], 404),
            "empty": (lambda *a: [], 404),
        }
        for run in self._each_command():
            for name, (hook, status) in cases.items():
                with self.subTest(name):
                    self.api.hooks["GET"] = hook
                    before = self._state()
                    res = run("w2", *base.discard_queue_args())
                    self._assert_refused(res, before, status, "nothing was changed")
                    self.assertEqual(res.get("rateLimited"), True if name == "429" else None)
                    self.assertEqual(res.get("retryAfterSec"), 120 if name == "429" else None)
                    self.assertEqual(res["pendingCount"], 1)
            self.api.hooks.clear()
            with mock.patch.object(self.api, "call", return_value=None):  # 200 without a body
                self._assert_refused(run("w2", *base.discard_queue_args()), before, 0, "unexpected answer")
            with mock.patch.object(clockify, "Api", side_effect=clockify.ApiError("Could not resolve api.clockify.me")):
                self._assert_refused(run("w2", *base.discard_queue_args()), before, 0, "Could not resolve")

    def test_without_a_credential_nothing_can_be_switched(self):
        for run in self._each_command():
            for cfg, words in (({"workspaceId": "w1"}, "no Clockify account is connected"),
                               ({"workspaceId": "w1", "useDesktopSession": True}, "Desktop session has expired")):
                clockify.save_config(cfg)
                before = self._state()
                with mock.patch.object(clockify, "_discover_desktop_access_token", return_value=""):
                    self._assert_refused(run("w2", *base.discard_queue_args()), before, 0, words)
            self.assertEqual(self.api.calls, [])

    def test_a_read_only_desktop_session_can_check_and_switch(self):
        conn = mock.MagicMock()
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b'[{"id": "w2", "name": "Two"}]'
        for run in self._each_command():
            clockify.clear_pending()
            clockify.save_config({"workspaceId": "w1", "authEpoch": "e1", "useDesktopSession": True})
            client = REAL_API("jwt", "X-Auth-Token", auth_source="desktop-app", addresses=[(2, ("192.0.2.1", 443))])
            with mock.patch.object(clockify, "_discover_desktop_access_token", return_value="jwt"), \
                 mock.patch.object(client, "_open", return_value=conn), \
                 mock.patch.object(clockify, "Api", return_value=client) as factory:
                self._assert_switched(run("w2"))
            self.assertEqual(factory.call_args.args[:2], ("jwt", "X-Auth-Token"))
            self.assertEqual(conn.request.call_args.args[:2], ("GET", clockify.API_PATH + "/workspaces"))

    def test_unsent_changes_need_a_confirmation_of_exactly_those(self):
        for run in self._each_command():
            before = self._state()
            for argv in ([], ["--discard-queue", ""], ["--discard-queue", "0" * 32]):
                self._assert_blocked(run("w2", *argv), before, 1)
            shown = run("w2")
            self.assertEqual(shown["workspaceSwitchToken"], shown["pendingQueueToken"])
            self._enqueue(self._op("B"))  # queued between the question and the answer
            before = self._state()
            again = run("w2", "--discard-queue", shown["workspaceSwitchToken"])
            self._assert_blocked(again, before, 2)
            self.assertIn("no longer the ones you confirmed", again["error"])
            self.assertNotEqual(again["workspaceSwitchToken"], shown["workspaceSwitchToken"])
            self._assert_switched(run("w2", "--discard-queue", again["workspaceSwitchToken"]))

    def test_a_refused_set_config_saves_none_of_its_preferences(self):
        for run in self._each_command():
            run("w2")
            run("w9")
            self.assertNotIn("panelWidth", clockify.load_config())
        self._main("set-config", "--workspace", "w1", "--panel-width", "700")
        self.assertEqual(clockify.load_config()["panelWidth"], 700)

    def test_changes_queued_while_clockify_is_asked_are_not_lost(self):
        for run in self._each_command():
            clockify.clear_pending()

            def _hook(*_a):
                self._enqueue(self._op("LATE"))

            self.api.hooks["GET"] = _hook
            res = run("w2")
            self.assertEqual((res["workspaceSwitchBlocked"], res["workspaceSwitchPendingCount"]), (True, 1))
            self.assertEqual([o["opId"] for o in self._pending()], ["LATE"])
            self.assertEqual(clockify.load_config()["workspaceId"], "w1")

    def test_without_unsent_changes_no_confirmation_is_needed(self):
        for run in self._each_command():
            token = base.discard_queue_args()
            clockify.clear_pending()
            for argv in ([], token):  # an old confirmation of changes that were sent meanwhile is harmless
                clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1", "defaultProjectId": "p1"})
                self._assert_switched(run("w2", *argv))

    def test_the_question_to_clockify_is_asked_without_a_lock(self):
        free = []

        def _hook(*_a):
            def _probe():
                try:
                    with clockify._sync_lock(timeout=0.2), clockify._state_lock():
                        free.append(True)
                except clockify.SyncBusyError:
                    free.append(False)

            self.assertEqual((getattr(clockify._SYNC_LOCK_HELD, "depth", 0), getattr(clockify._STATE_LOCK_HELD, "depth", 0)), (0, 0))
            other = threading.Thread(target=_probe, daemon=True)
            other.start()
            other.join(5)

        for run in self._each_command():
            free.clear()
            self.api.hooks["GET"] = _hook
            self._assert_switched(run("w2", *base.discard_queue_args()))
            self.assertEqual(free, [True])

    def test_an_account_that_changes_during_the_check_is_checked_itself(self):
        def _becomes(config):
            def _hook(*_a):
                if clockify.load_config().get("apiKey") != config["apiKey"] or clockify.load_config().get("authEpoch") != config["authEpoch"]:
                    clockify.save_config(config)
                    return None  # the old account does have w2
                return [{"id": "w1"}]  # the new one does not
            return _hook

        for run in self._each_command():
            for name, config in (("key", {"apiKey": "k2", "workspaceId": "w1", "authEpoch": "e1"}),
                                 ("generation", {"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e2"})):
                with self.subTest(name):
                    clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1"})
                    queue = clockify.pending_path().read_bytes()
                    self.api.hooks["GET"] = _becomes(config)
                    res = run("w2", *base.discard_queue_args())
                    self.assertEqual((res["ok"], res["httpStatus"]), (False, 404), msg=res)
                    self.assertEqual(clockify.load_config(), config)
                    self.assertEqual(clockify.pending_path().read_bytes(), queue)

    def test_an_account_that_keeps_changing_is_refused(self):
        for run in self._each_command():
            seen = []

            def _hook(*_a):
                seen.append(1)
                clockify.save_config(dict(clockify.load_config(), authEpoch="x%d" % len(seen)))

            self.api.hooks["GET"] = _hook
            queue = clockify.pending_path().read_bytes()
            res = run("w2", *base.discard_queue_args())
            self.assertEqual((res["ok"], res["httpStatus"]), (False, 409))
            self.assertIn("account changed", res["error"])
            self.assertFalse(self.SWITCH_FIELDS & set(res))
            self.assertLess(len(seen), 10)
            self.assertEqual(clockify.load_config()["workspaceId"], "w1")
            self.assertEqual(clockify.pending_path().read_bytes(), queue)

    def test_a_damaged_queue_is_never_deleted_by_a_switch(self):
        for run in self._each_command():
            for damaged in (b"{", b"[1]", b"\xff\xfe", b'{"version": 1, "ops": {"a": 1}}', b'{"version": 1, "ops": "x"}', b'{"version": 1}'):
                with self.subTest(damaged):
                    clockify.pending_path().write_bytes(damaged)
                    before = self._state()
                    self._assert_refused(run("w2", *base.discard_queue_args()), before, 0, str(clockify.pending_path()), "damaged")
            real = clockify._read_state_bytes

            def _read(path, *a, **kw):
                if Path(path) == clockify.pending_path():
                    raise clockify.StateFileError("%s cannot be opened (Permission denied)" % path, 0)
                return real(path, *a, **kw)

            with mock.patch.object(clockify, "_read_state_bytes", side_effect=_read):
                res = run("w2")
            self._assert_refused(res, before, 0, "Permission denied")

    def test_a_queue_of_another_account_or_format_needs_the_same_confirmation(self):
        for run in self._each_command():
            queue = json.loads(clockify.pending_path().read_bytes())
            for change in ({"authFingerprint": "other"}, {"userId": "u9"}, {"authEpoch": "old"}, {"workspaceId": "w7"}, {"version": 99}):
                with self.subTest(change):
                    clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1", "defaultProjectId": "p1"})
                    clockify.pending_path().write_text(json.dumps(dict(queue, **change)))
                    before = self._state()
                    res = run("w2")
                    self._assert_blocked(res, before, 1)
                    self._assert_switched(run("w2", "--discard-queue", res["workspaceSwitchToken"]))

    def test_changes_held_by_a_failed_clear_need_the_same_confirmation(self):
        for run in self._each_command():
            clockify.hold_queue_after_failed_clear()
            before = self._state()
            res = run("w2")
            self.assertTrue(res["pendingClearBlocked"])
            self._assert_blocked(res, before, 1)
            self._assert_switched(run("w2", "--discard-queue", res["workspaceSwitchToken"]))
            self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))

    def test_only_a_2xx_answer_verifies_the_workspace(self):
        response = mock.MagicMock()
        response.getheader.return_value = None
        conn = mock.MagicMock()
        conn.getresponse.return_value = response
        for run in self._each_command():
            before = self._state()
            for status, body in ((302, b'[{"id": "w2"}]'), (304, b""), (300, b'[{"id": "w2"}]'), (199, b'[{"id": "w2"}]')):
                with self.subTest(status):
                    response.status = status
                    response.read.return_value = body
                    client = REAL_API("k1", addresses=[(2, ("192.0.2.1", 443))])
                    with mock.patch.object(client, "_open", return_value=conn), mock.patch.object(clockify, "Api", return_value=client):
                        res = run("w2", *base.discard_queue_args())
                    self._assert_refused(res, before, status, "could not be checked", "HTTP %d" % status, "nothing was changed")

    def test_the_refusal_names_the_option_that_confirms(self):
        for run in self._each_command():
            self.assertIn("--discard-queue <token>", run("w2")["error"])

    def _switch_then_fail(self, **patches):
        """switch-workspace from a connected w1 with one unsent change, where loading w2 fails."""
        clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1", "defaultProjectId": "p1"})
        self._seed_cache()
        self._enqueue(self._op())
        for _ in range(3):
            clockify.record_workspace_request("w1", 200)
        self.api.workspaces = [{"id": "w1", "name": "One"}, {"id": "w2", "name": "Two"}]
        with contextlib.ExitStack() as stack:
            for attr, value in patches.items():
                stack.enter_context(mock.patch.object(clockify, attr, side_effect=value))
            return self._main("switch-workspace", "--workspace", "w2", *base.discard_queue_args())

    def _assert_switched_not_loaded(self, res, reason, name="Two"):
        self.assertIs(res["ok"], False, msg=res)
        self.assertEqual(res["error"], "Switched to %s, but it could not be loaded: %s" % (name or "w2", reason))
        self.assertEqual((res["workspaceSwitched"], res["workspaceId"], res["workspaceName"]), (True, "w2", name))
        self.assertEqual(clockify.load_config()["workspaceId"], "w2")
        self.assertFalse(clockify.pending_path().exists())
        # The new scope only: nothing queued, nothing counted or shown from w1.
        self.assertEqual((res["pendingCount"], res["pendingQueueToken"], res["quotaUsed"], res["defaultProjectId"]), (0, "", 0, ""))
        self.assertEqual((res["projects"], res["recentEntries"], res["running"], res["userId"]), ([], [], None, ""))
        self.assertFalse(self.SWITCH_FIELDS & set(res))

    def test_a_switch_that_cannot_be_loaded_is_reported_as_done(self):
        limited = clockify.ApiError("Clockify rate limit reached", 429, retry_after=120)
        for where in ("open_client", "snapshot", "remember_host"):
            for error, status in ((limited, 429), (clockify.ApiError("Clockify rejected credentials", 401), 401),
                                  (clockify.ApiError("Clockify did not answer (timed out)"), 0), (RuntimeError("boom"), None),
                                  (OSError(28, "No space left on device"), None)):
                with self.subTest(where=where, error=str(error)):
                    res = self._switch_then_fail(**{where: error})
                    self._assert_switched_not_loaded(res, str(error))
                    self.assertEqual((res["configured"], res["authSource"]), (True, "api-key"))
                    self.assertEqual(res.get("httpStatus"), status)
                    self.assertEqual((res.get("rateLimited"), res.get("retryAfterSec")), (True, 120) if status == 429 else (None, None))

    def test_a_rate_limit_or_a_failed_cache_write_after_the_real_load_started(self):
        def _limited(method, path, *_a):
            if path == "/user":
                return {"id": "u1", "name": "Tester"}
            if path.startswith("/workspaces/w2/"):
                raise clockify.ApiError("Clockify rate limit reached", 429)

        def _empty(method, path, *_a):
            return {"id": "u1", "name": "Tester"} if path == "/user" else ([] if path.startswith("/workspaces/w2/") else None)

        load = dict(zip(("open_client", "snapshot"), self.real_load), _worker_api=lambda api: api)
        self.api.hooks["GET"] = _limited
        res = self._switch_then_fail(**load)
        self._assert_switched_not_loaded(res, "Clockify rate limit reached")
        self.assertTrue(res["rateLimited"])
        self.api.hooks["GET"] = _empty
        res = self._switch_then_fail(save_cache=OSError(28, "No space left on device"), **load)
        self._assert_switched_not_loaded(res, "[Errno 28] No space left on device")
        self.assertTrue(self._switch_then_fail(**load)["ok"])  # the same load without the failure

    def test_an_old_cache_that_could_not_be_removed_is_not_shown_for_the_new_workspace(self):
        res = self._switch_then_fail(clear_cache=lambda: None, snapshot=clockify.ApiError("nope", 500))
        self.assertTrue(clockify.cache_path().exists())
        self._assert_switched_not_loaded(res, "nope")

    def test_a_session_that_ends_right_after_the_switch(self):
        res = self._switch_then_fail(open_client=lambda *a, **kw: (None, None, ""))
        self._assert_switched_not_loaded(res, "no Clockify account is connected")

    def test_an_unnamed_workspace_is_reported_by_its_id(self):
        self.api.hooks["GET"] = lambda *_a: [{"id": "w2"}]
        res = self._switch_then_fail(snapshot=clockify.ApiError("nope", 500))
        self._assert_switched_not_loaded(res, "nope", name="")

    def test_a_failure_without_a_switch_does_not_claim_one(self):
        for run in self._each_command():
            for ws, argv in (("w2", []), ("w9", base.discard_queue_args())):
                self.assertNotIn("workspaceSwitched", run(ws, *argv))
        with mock.patch.object(clockify, "snapshot", side_effect=clockify.ApiError("nope", 500)):
            res = self._main("switch-workspace", "--workspace", "w1")
        self.assertEqual((res["ok"], res["error"], res["httpStatus"]), (False, "nope", 500))
        self.assertNotIn("workspaceSwitched", res)

    def test_choosing_the_workspace_in_use_asks_nothing(self):
        for run in self._each_command():
            queue = clockify.pending_path().read_bytes()
            self.assertTrue(run("w1")["ok"])
            clockify.Api.assert_not_called()
            self.assertEqual(clockify.pending_path().read_bytes(), queue)
            self.assertEqual(clockify.load_config()["authEpoch"], "e1")


class AccountChangeGuardTests(_StateCase):
    """set-key, connect-desktop and clear-key never delete unsent changes without a confirmation of
    exactly those, and never ask for one before the new credential is known to work."""

    _leftovers = base.V1314TransitionArchiveTests._leftovers
    _state = WorkspaceSwitchGuardTests._state
    FIELDS = {"accountChangeBlocked", "accountChangePendingCount", "accountChangeToken"}
    COMMANDS = ("set-key", "connect-desktop", "clear-key")
    DAMAGED = (b"{", b"[1]", b"\xff\xfe", b'{"version": 1, "ops": {"a": 1}}', b'{"version": 1}', b'{"ops": ' + b"[" * 200000)

    def setUp(self):
        super().setUp()
        self.api = self._mock_api()
        self.user = {"id": "u1", "name": "Tester", "activeWorkspace": "w1"}
        for attr, kwargs in (("snapshot", {"return_value": {"ok": True, "configured": True}}),
                             ("_discover_desktop_access_token", {"return_value": "SECRET-jwt"})):
            patcher = mock.patch.object(clockify, attr, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, command, *argv):
        with mock.patch.object(sys, "stdin", io.StringIO("SECRET-key\n")):
            res = self._main(command, *argv)
        self.assertNotIn("SECRET", json.dumps(res) + self.stderr)
        return res

    def _each_command(self, commands=COMMANDS):
        """Per command: a fresh account (key k1) with one unsent change, and a runner."""
        for command in commands:
            with self.subTest(command):
                self._reset()
                yield command, lambda *argv, _c=command: self._run(_c, *argv)

    def _reset(self, **config):
        for path in clockify._queue_state_paths():
            path.unlink(missing_ok=True)
        clockify.save_config(dict({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1"}, **config))
        self._seed_cache()
        self._enqueue(self._op())
        self.api.calls.clear()
        self.api.hooks["GET"] = lambda method, path, *_a: dict(self.user) if path == "/user" else None

    def _assert_unchanged(self, res, before, status):
        self.assertEqual((res["ok"], res.get("httpStatus")), (False, status), msg=res)
        self.assertEqual(self._state(), before)

    def _assert_blocked(self, res, before, command, count):
        self._assert_unchanged(res, before, 409)
        self.assertEqual({k: res[k] for k in self.FIELDS}, {
            "accountChangeBlocked": command, "accountChangePendingCount": count, "accountChangeToken": clockify.pending_queue_token()})
        self.assertTrue(res["accountChangeToken"])
        self.assertIn("%d change%s not been sent" % (count, " has" if count == 1 else "s have"), res["error"])
        self.assertIn("--discard-queue <token>", res["error"])
        self.assertIn("accountChangeToken", res["error"])
        self.assertNotIn("workspaceSwitchBlocked", res)

    def _assert_changed(self, res, command):
        self.assertTrue(res["ok"], msg=res)
        self.assertFalse(self.FIELDS & set(res))
        cfg = clockify.load_config()
        self.assertEqual((cfg.get("apiKey"), cfg.get("useDesktopSession")), {
            "set-key": ("SECRET-key", None), "connect-desktop": (None, True), "clear-key": (None, None)}[command])
        self.assertNotEqual(cfg["authEpoch"], "e1")
        self.assertFalse(clockify.pending_path().exists() or clockify.cache_path().exists())
        self.assertEqual(self._leftovers(), [])

    def test_unsent_changes_need_a_confirmation_of_exactly_those(self):
        for command, run in self._each_command():
            before = self._state()
            for argv in ([], ["--discard-queue", ""], ["--discard-queue", "0" * 32]):
                res = run(*argv)
                self._assert_blocked(res, before, command, 1)
                # Still the account in use, with its queue.
                self.assertEqual((res["configured"], res["authSource"], res["pendingCount"], res["pendingQueueToken"]),
                                 (True, "api-key", 1, res["accountChangeToken"]))
            self._enqueue(self._op("B"))
            again = run("--discard-queue", res["accountChangeToken"])
            self._assert_blocked(again, self._state(), command, 2)
            self.assertIn("no longer the ones you confirmed", again["error"])
            self._assert_changed(run("--discard-queue", again["accountChangeToken"]), command)

    def test_the_panel_can_confirm_with_the_queue_token_it_shows(self):
        for command, run in self._each_command():
            self._assert_changed(run("--discard-queue", self._main("status", "--from-cache")["pendingQueueToken"]), command)

    def test_without_unsent_changes_nothing_is_asked(self):
        for command, run in self._each_command():
            clockify.clear_pending()
            self._assert_changed(run(), command)

    def test_changes_queued_just_before_the_change_are_not_lost(self):
        real = clockify._account_transition_lock

        def _late():
            self._enqueue(self._op("LATE"))
            return real()

        for command, run in self._each_command():
            token = base.discard_queue_args()
            with mock.patch.object(clockify, "_account_transition_lock", _late):
                res = run(*token)
            self._assert_blocked(res, self._state(), command, 2)
            self.assertEqual([o["opId"] for o in self._pending()], ["A", "LATE"])
            self.assertEqual(clockify.load_config()["apiKey"], "k1")

    def test_a_credential_that_does_not_work_never_leads_to_a_confirmation(self):
        def _raises(error):
            def _hook(*_a):
                raise error
            return _hook

        for command, run in self._each_command(("set-key", "connect-desktop")):
            before = self._state()
            for hook, status in ((_raises(clockify.ApiError("Clockify rejected credentials", 401)), 401),
                                 (_raises(clockify.ApiError("Clockify did not answer")), 0),
                                 (_raises(clockify.ApiError("Clockify rate limit reached", 429)), 429),
                                 (lambda *_a: {}, 0)):
                self.api.hooks["GET"] = hook
                for argv in ([], base.discard_queue_args()):
                    res = run(*argv)
                    self._assert_unchanged(res, before, status)
                    self.assertFalse(self.FIELDS & set(res))
                    self.assertEqual((res["configured"], res["pendingCount"]), (True, 1))
        self._reset()
        before = self._state()
        with mock.patch.object(clockify, "_discover_desktop_access_token", return_value=""):
            res = self._run("connect-desktop")
        self._assert_unchanged(res, before, 0)
        self.assertFalse(self.FIELDS & set(res))

    def test_a_saved_credential_whose_account_cannot_be_loaded_is_reported_as_saved(self):
        self.user = {"id": "u2", "name": "Other", "email": "o@example.com", "activeWorkspace": "w9"}
        limited = clockify.ApiError("Clockify rate limit reached", 429, retry_after=120)
        said = {"set-key": "The new API key was saved", "connect-desktop": "Connected to Clockify Desktop"}
        source = {"set-key": "api-key", "connect-desktop": "desktop-app"}
        for command, run in self._each_command(("set-key", "connect-desktop")):
            for where in ("snapshot", "remember_host"):
                for error, status in ((limited, 429), (clockify.ApiError("Clockify rejected credentials", 401), 401),
                                      (OSError(28, "No space left on device"), None)):
                    with self.subTest(where=where, error=str(error)):
                        self._reset()
                        for _ in range(3):
                            clockify.record_workspace_request("w1", 200)
                        with mock.patch.object(clockify, where, side_effect=error), \
                             mock.patch.object(clockify, "clear_cache"):  # even if the old cache is still there
                            res = run(*base.discard_queue_args())
                        self.assertEqual((res["ok"], res.get("httpStatus"), res["workspaceSwitched"]), (False, status, True), msg=res)
                        self.assertEqual(res["error"], "%s, but the workspace could not be loaded: %s" % (said[command], error))
                        self.assertEqual((res["workspaceId"], res["workspaceName"], res["userId"], res["userName"], res["userEmail"]),
                                         ("w9", "", "u2", "Other", "o@example.com"))
                        self.assertEqual((res["configured"], res["authSource"]), (True, source[command]))
                        self.assertEqual((res.get("rateLimited"), res.get("retryAfterSec")), (True, 120) if status == 429 else (None, None))
                        # Nothing of the old account.
                        self.assertEqual((res["pendingCount"], res["pendingQueueToken"], res["quotaUsed"]), (0, "", 0))
                        self.assertEqual((res["projects"], res["recentEntries"], res["workspaces"], res["running"]), ([], [], [], None))
                        self.assertFalse(self.FIELDS & set(res))
                        self.assertEqual(clockify.load_config()["workspaceId"], "w9")

    def test_only_a_committed_change_claims_to_be_one(self):
        for command, run in self._each_command():
            token = base.discard_queue_args()
            self.assertNotIn("workspaceSwitched", run())  # not confirmed
            with mock.patch.object(clockify, "save_config", side_effect=OSError(28, "No space left on device")):
                res = run(*token)
            self.assertIn("nothing was changed", res["error"])
            self.assertNotIn("workspaceSwitched", res)
            if command != "clear-key":
                with mock.patch.object(clockify, "identity", side_effect=clockify.ApiError("Clockify rejected credentials", 401)):
                    self.assertNotIn("workspaceSwitched", run(*token))
            res = run(*token)
            self._assert_changed(res, command)
            self.assertNotIn("workspaceSwitched", res)

    def test_a_refusal_keeps_a_desktop_session(self):
        for command, run in self._each_command():
            self._reset(apiKey="", useDesktopSession=True)
            queue = json.loads(clockify.pending_path().read_bytes())
            queue["authFingerprint"] = clockify._credential_fingerprint("SECRET-jwt", "desktop-app")
            clockify.pending_path().write_text(json.dumps(queue))
            res = run()
            self._assert_blocked(res, self._state(), command, 1)
            self.assertEqual((res["configured"], res["authSource"], res["pendingCount"]), (True, "desktop-app", 1))

    def test_stranded_and_held_changes_need_the_same_confirmation(self):
        for command, run in self._each_command():
            for change in ({"authFingerprint": "other"}, {"userId": "u9"}, {"authEpoch": "old"}, {"workspaceId": "w7"}, {"version": 99}):
                with self.subTest(change):
                    self._reset()
                    queue = json.loads(clockify.pending_path().read_bytes())
                    clockify.pending_path().write_text(json.dumps(dict(queue, **change)))
                    res = run()
                    self._assert_blocked(res, self._state(), command, 1)
                    self._assert_changed(run("--discard-queue", res["accountChangeToken"]), command)
            self._reset()
            clockify.hold_queue_after_failed_clear()
            res = run()
            self._assert_blocked(res, self._state(), command, 1)
            self.assertTrue(res["pendingClearBlocked"])
            self._assert_changed(run("--discard-queue", res["accountChangeToken"]), command)
            self.assertFalse(any(p.exists() for p in clockify.clear_block_paths()))

    def test_clear_key_needs_no_network_and_no_working_key(self):
        self._reset()
        with mock.patch.object(clockify, "Api", side_effect=AssertionError("no network")):
            res = self._run("clear-key")
            self._assert_blocked(res, self._state(), "clear-key", 1)
            self._assert_changed(self._run("clear-key", "--discard-queue", res["accountChangeToken"]), "clear-key")

    def _kept(self):
        return sorted(clockify.pending_path().parent.glob("clockify-pending.json.damaged-*"))

    def test_a_damaged_queue_blocks_connecting_but_never_removing_the_key(self):
        for command, run in self._each_command(("set-key", "connect-desktop")):
            for damaged in self.DAMAGED:
                with self.subTest(damaged[:20]):
                    clockify.pending_path().write_bytes(damaged)
                    before = self._state()
                    res = run(*base.discard_queue_args())
                    self._assert_unchanged(res, before, 0)
                    self.assertIn(str(clockify.pending_path()), res["error"])
                    self.assertFalse(self.FIELDS & set(res))
        for damaged in self.DAMAGED:
            with self.subTest(damaged[:20]):
                self._reset()
                clockify.pending_path().write_bytes(damaged)
                res = self._run("clear-key")
                self._assert_changed(res, "clear-key")
                kept, = self._kept()
                self.assertEqual(kept.read_bytes(), damaged)
                self.assertIn(str(kept), res["note"])
                self._assert_changed(self._run("set-key"), "set-key")  # and connecting works again
                self.assertEqual(kept.read_bytes(), damaged)
                kept.unlink()

    def test_a_damaged_queue_is_kept_when_disconnecting_fails(self):
        self._reset()
        clockify.pending_path().write_bytes(b"{")
        before = self._state()
        with mock.patch.object(clockify, "save_config", side_effect=OSError(28, "No space left on device")):
            self._assert_unchanged(self._run("clear-key"), before, 0)
        with mock.patch.object(clockify, "_fsync_dirs", side_effect=OSError(5, "Input/output error")):
            self._assert_unchanged(self._run("clear-key"), before, 0)
        with mock.patch.object(clockify, "save_config", side_effect=base._Crash()), self.assertRaises(base._Crash):
            self._run("clear-key")
        self.assertTrue(self._main("set-config")["ok"])
        self.assertEqual(clockify.load_config()["apiKey"], "k1")
        self.assertEqual([p.read_bytes() for p in self._kept()], [b"{"])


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
            self._mock_api()
            self._set_config("--workspace", "w2", *base.discard_queue_args())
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
            "clockify-set-aside-op.json.stale-0123456789ab", "clockify-pending.json.damaged-0123456789ab", "clockify.lock", "clockify-sync.lock",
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


class _AccountApi(base.ScopedFakeClockify):
    """The in-memory Clockify with GET /user; `users` maps each key to its user."""

    def __init__(self, entries=None, users=None):
        super().__init__(entries)
        self.users = users or {"k1": "u1"}
        self.active_workspace = "w1"

    def connect(self, credential, *_args, **_kwargs):
        self.credential = credential
        return self

    def call(self, method, path, body=None, params=None, no_resend=False):
        if (method, path) == ("GET", "/user"):
            clockify._check_request_scope()
            self.calls.append((method, path, None))
            return {"id": self.users[self.credential], "name": "Tester", "activeWorkspace": self.active_workspace}
        return super().call(method, path, body=body, params=params, no_resend=no_resend)


class AutomaticTimerTests(_StateCase):
    """start --only-if-idle and the --expected-workspace / --expected-user of start and stop."""

    _hold_sync_lock = base.V1313TransitionTests._hold_sync_lock
    RUN = {"id": "srv-A", "description": "Mine", "projectId": "p1", "billable": False, "tagIds": [],
           "timeInterval": {"start": "2026-12-04T10:00:00Z"}}
    SCOPE = ("--expected-workspace", "w1", "--expected-user", "u1")
    START = ("start", "--description", "Focus", "--project", "p2", "--only-if-idle") + SCOPE
    SKIPPED = "The account or workspace changed — the automatic timer change was skipped"
    LEFT_ALONE = "A timer is already running — Pomodoro left it alone"

    def _api(self, *entries, users=None):
        api = _AccountApi(entries, users)
        patcher = mock.patch.object(clockify, "Api", side_effect=api.connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        return api

    def _view(self, raw):
        return clockify.entry_view(raw, {"p1": {"id": "p1"}})

    def _local_start(self):
        return {"opId": "S", "kind": "start", "localId": "local:S", "stopBeforeStart": False, "summary": "Start timer",
                "queuedAt": "2026-12-04T11:00:00Z", "body": {"start": "2026-12-04T11:00:00Z", "description": "Queued"}}

    def _answer_running_check(self, api, answer):
        """The in-progress request is answered with `answer` (raised if it is an exception)."""
        def _get(method, path, body, params):
            if (params or {}).get("in-progress") != "true":
                return None
            if isinstance(answer, Exception):
                raise answer
            return answer

        api.hooks["GET"] = _get

    def _assert_skipped(self, res):
        self.assertEqual((res["ok"], res["httpStatus"], res.get("automationSkipped"), res["error"]),
                         (False, 409, True, self.SKIPPED))

    # ---- only if idle

    def test_an_idle_account_gets_the_timer(self):
        self._seed_cache()
        clockify.update_config_guarded(None, {"defaultProjectId": "p1", "defaultTaskId": "t1"})
        api = self._api()
        res = self._main(*self.START)
        self.assertEqual((res["ok"], res["note"], res["running"]["id"]), (True, "Timer started", "srv-new-1"))
        self.assertNotIn("automationSkipped", res)
        self.assertEqual([c[0] for c in api.writes()], ["POST"])
        self.assertEqual(api.entries["srv-new-1"]["projectId"], "p2")
        self.assertEqual(self._pending(), [])
        cfg = clockify.load_config()  # "last used" is what the user chose, not what automation started
        self.assertEqual((cfg["defaultProjectId"], cfg["defaultTaskId"]), ("p1", "t1"))

    def test_idleness_is_checked_by_the_request_directly_before_the_create(self):
        self._seed_cache()
        api = self._api()
        seen = []
        api.hooks["GET"] = lambda m, p, b, params: seen.append((len(api.calls), (params or {}).get("in-progress")))
        self.assertTrue(self._main(*self.START)["ok"])
        post = [c[0] for c in api.calls].index("POST") + 1
        self.assertEqual(seen[-1], (post - 1, "true"))

    def test_a_timer_started_during_the_command_is_still_noticed(self):
        self._seed_cache()
        api = self._api()

        def _get(method, path, body, params):  # it starts right after the first request
            if len(api.calls) > 1:
                api.entries["srv-A"] = self.RUN

        api.hooks["GET"] = _get
        res = self._main(*self.START)
        self.assertEqual((res["ok"], res.get("automationSkipped"), res["running"]["id"]), (True, True, "srv-A"))
        self.assertEqual(api.writes(), [])

    def test_a_running_timer_is_left_alone_and_shown(self):
        for name, seed in (("the cache says idle", self._seed_cache), ("no cache", clockify.clear_cache),
                           ("the cache shows it", lambda: self._seed_cache(running=self._view(self.RUN)))):
            with self.subTest(name):
                seed()
                config = clockify.load_config()
                api = self._api(self.RUN)
                res = self._main(*self.START)
                self.assertEqual((res["ok"], res.get("automationSkipped"), res["note"], res["error"]),
                                 (True, True, self.LEFT_ALONE, ""))
                self.assertEqual((res["running"]["id"], res["running"]["running"]), ("srv-A", True))
                self.assertEqual(api.writes(), [])
                self.assertEqual(list(api.entries.values()), [self.RUN])
                self.assertEqual(self._pending(), [])
                saved = clockify.load_config()
                self.assertEqual({k: saved.get(k) for k in config}, config)
                self.assertNotIn("defaultProjectId", saved)

    def test_a_running_timer_is_reported_even_if_the_rest_cannot_be_loaded(self):
        api = self._api(self.RUN)  # no cache

        def _get(method, path, body, params):
            if sum("/time-entries" in c[1] for c in api.calls) > 2:
                raise clockify.ApiError("Too many requests", 429)

        api.hooks["GET"] = _get
        res = self._main(*self.START)
        self.assertEqual((res["ok"], res.get("automationSkipped"), res["running"]["id"]), (True, True, "srv-A"))
        self.assertEqual(api.writes(), [])

    def test_a_timer_running_in_the_local_queue_is_left_alone(self):
        self._seed_cache()
        self._enqueue(self._local_start())
        queue = clockify.pending_path().read_bytes()
        api = self._api()
        res = self._main(*self.START)
        self.assertEqual((res["ok"], res.get("automationSkipped"), res["note"]), (True, True, self.LEFT_ALONE))
        self.assertEqual(res["running"]["id"], "local:S")
        self.assertEqual(api.writes(), [])
        self.assertEqual(clockify.pending_path().read_bytes(), queue)

    def test_without_a_clear_answer_nothing_is_created_or_queued(self):
        for name, answer, status in (
            ("rate limit", clockify.ApiError("Too many requests", 429, retry_after=60), 429),
            ("offline", clockify.ApiError("Clockify did not answer"), 0),
            ("server error", clockify.ApiError("Clockify returned HTTP 503", 503), 503),
            ("not a list", {"message": "?"}, 0),
            ("a list of something else", ["?"], 0),
            ("an entry without an ID", [{}], 0),
        ):
            with self.subTest(name):
                self._seed_cache()
                api = self._api()
                self._answer_running_check(api, answer)
                res = self._main(*self.START)
                self.assertEqual((res["ok"], res["httpStatus"]), (False, status))
                self.assertTrue(res["error"])
                self.assertNotIn("automationSkipped", res)
                self.assertIs(res["queued"], False)
                self.assertEqual(api.writes(), [])
                self.assertEqual(self._pending(), [])
                self.assertNotIn("defaultProjectId", clockify.load_config())

    def test_an_empty_answer_is_not_an_idle_account(self):
        self._seed_cache()
        api = self._api()
        real = api.call
        # Api.call returns None for a 200 without a body.
        with mock.patch.object(api, "call", side_effect=lambda *a, **kw: None if (kw.get("params") or {}).get("in-progress") else real(*a, **kw)):
            res = self._main(*self.START)
        self.assertIs(res["ok"], False)
        self.assertEqual((api.writes(), self._pending()), ([], []))

    def test_a_refused_create_is_not_queued(self):
        for status in (429, 400, 403):
            with self.subTest(status):
                self._seed_cache()
                api = self._api()
                api.hooks["POST"] = mock.Mock(side_effect=clockify.ApiError("No", status))
                res = self._main(*self.START)
                self.assertEqual((res["ok"], res["httpStatus"]), (False, status))
                self.assertEqual(len(api.writes()), 1)
                self.assertEqual(self._pending(), [])
                self.assertIsNone(res["running"])

    def test_a_rate_limit_while_earlier_changes_are_sent_queues_no_start(self):
        self._seed_cache()
        self._enqueue(self._op())
        api = self._api()
        api.hooks["POST"] = mock.Mock(side_effect=clockify.ApiError("Too many requests", 429))
        res = self._main(*self.START)
        self.assertEqual((res["ok"], res["httpStatus"]), (False, 429))
        self.assertEqual([o["opId"] for o in self._pending()], ["A"])

    def test_only_an_unconfirmed_create_is_kept_and_it_stops_nothing_later(self):
        self._seed_cache()
        api = self._api()
        api.hooks["POST"] = mock.Mock(side_effect=clockify.ApiError("timed out", 0, ambiguous=True))
        res = self._main(*self.START)
        self.assertEqual((res["ok"], res["createUnconfirmed"], res["pendingCount"]), (True, True, 1))
        self.assertNotIn("defaultProjectId", clockify.load_config())
        op, = self._pending()
        self.assertEqual((op["kind"], op["createAmbiguous"], op["stopBeforeStart"]), ("start", True, False))
        # Meanwhile the user starts another timer; the next sync asks and changes nothing.
        api.hooks.clear()
        api.entries["srv-A"] = self.RUN
        del api.calls[:]
        self.assertIs(self._main("status")["ok"], False)
        self.assertEqual(api.writes(), [])
        self.assertEqual(list(api.entries.values()), [self.RUN])
        # Nor does another automatic start add to it.
        self.assertIs(self._main(*self.START).get("automationSkipped"), True)
        self.assertEqual((api.writes(), len(self._pending())), ([], 1))

    # ---- the expected account

    def test_another_workspace_or_user_is_skipped_before_anything_is_sent(self):
        def _expect(workspace, user):
            return ["--expected-workspace", workspace, "--expected-user", user]

        cases = {"workspace": _expect("w2", "u1"), "user in the same workspace": _expect("w1", "u2"),
                 "empty workspace": _expect("", "u1"), "empty user": _expect("w1", " "),
                 "only an empty workspace": ["--expected-workspace", ""], "only another user": ["--expected-user", "u2"]}
        self._seed_cache(running=self._view(self.RUN))
        self._enqueue(self._op())
        queue = clockify.pending_path().read_bytes()
        config = clockify.load_config()
        for command in (["start", "--only-if-idle"], ["start"], ["stop"], ["stop", "--expected-id", "srv-A"]):
            for name, options in cases.items():
                with self.subTest(name, command=command):
                    api = self._api(self.RUN)
                    self._assert_skipped(self._main(*command, *options))
                    self.assertEqual(api.calls, [])  # not even the earlier changes were sent
                    self.assertEqual(clockify.pending_path().read_bytes(), queue)
                    self.assertEqual(clockify.load_config(), config)

    def test_what_the_settings_already_rule_out_needs_no_request(self):
        api = self._api(self.RUN)  # no cache: the user would have to be asked for
        for workspace, user in (("w2", "u1"), ("", "u1"), ("w1", "")):
            with self.subTest(workspace=workspace, user=user):
                self._assert_skipped(self._main("stop", "--expected-workspace", workspace, "--expected-user", user))
                self.assertEqual(api.calls, [])

    def test_a_queued_local_timer_of_the_account_in_use_is_not_stopped_for_another(self):
        self._seed_cache()
        self._enqueue(self._local_start())
        api = self._api()
        self._assert_skipped(self._main("stop", "--expected-id", "local:S", "--expected-workspace", "w1", "--expected-user", "u2"))
        self.assertEqual([o["kind"] for o in self._pending()], ["start"])
        self.assertEqual(api.calls, [])

    def test_a_cache_of_the_previous_account_does_not_count(self):
        # The key was replaced (same workspace); the old account's cache is still there.
        self._seed_cache()
        clockify.save_config({"apiKey": "k2", "workspaceId": "w1", "authEpoch": "e2"})
        for command in (self.START, ("stop",) + self.SCOPE):
            with self.subTest(command[0]):
                api = self._api(self.RUN, users={"k1": "u1", "k2": "u2"})
                self._assert_skipped(self._main(*command))
                self.assertEqual([c[:2] for c in api.calls], [("GET", "/user")])

    def test_without_a_saved_workspace_the_one_really_used_is_compared(self):
        clockify.save_config({"apiKey": "k1"})
        api = self._api(self.RUN)
        api.active_workspace = "w2"
        self._assert_skipped(self._main("stop", *self.SCOPE))
        self.assertEqual([c[:2] for c in api.calls], [("GET", "/user")])
        api.active_workspace = "w1"
        self.assertEqual(self._main("stop", *self.SCOPE)["note"], "Timer stopped")

    def test_a_disconnected_account_is_skipped(self):
        clockify.save_config({"workspaceId": "w1"})
        api = self._api()
        for command in (self.START, ("stop",) + self.SCOPE):
            res = self._main(*command)
            self._assert_skipped(res)
            self.assertIs(res["configured"], False)
        self.assertEqual(api.calls, [])

    def test_an_account_changed_while_waiting_for_the_lock_is_noticed(self):
        for command in (self.START, ("stop",) + self.SCOPE):
            for name, change in (("workspace", {"workspaceId": "w2", "authEpoch": "e2"}), ("key", {"apiKey": "k2", "authEpoch": "e2"})):
                with self.subTest(command[0], change=name):
                    clockify.save_config({"apiKey": "k1", "workspaceId": "w1", "authEpoch": "e1"})
                    self._seed_cache(running=self._view(self.RUN))
                    api = self._api(self.RUN, users={"k1": "u1", "k2": "u2"})
                    real_lock = clockify._sync_lock

                    @contextlib.contextmanager
                    def _change_then_lock(timeout=None):
                        clockify.save_config(dict(clockify.load_config(), **change))
                        with real_lock(timeout):
                            yield

                    with mock.patch.object(clockify, "_sync_lock", _change_then_lock):
                        self._assert_skipped(self._main(*command))
                    self.assertEqual([c for c in api.calls if c[1] != "/user"], [])

    def test_settings_replaced_after_the_command_was_bound_are_the_same_refusal(self):
        # Every request would be refused; automation is told so in its own terms, before the first.
        self._seed_cache()
        api = self._api(self.RUN)
        real, reads = clockify.load_config, []

        def _load():
            config = real()
            reads.append(1)
            if len(reads) == 1:  # a writer without the lock, right after _user_write read them
                clockify.save_config(dict(config, authEpoch="other"))
            return config

        args = clockify.build_parser().parse_args(["stop", *self.SCOPE])
        with mock.patch.object(clockify, "load_config", side_effect=_load), self.assertRaises(clockify.AutomationSkipped):
            clockify.cmd_stop(args)
        self.assertEqual(api.calls, [])

    def test_a_stop_for_the_account_in_use_works_as_usual(self):
        self._seed_cache(running=self._view(self.RUN))
        api = self._api(self.RUN)
        res = self._main("stop", "--expected-id", "srv-A", *self.SCOPE)
        self.assertEqual((res["ok"], res["note"], res["running"]), (True, "Timer stopped", None))
        self.assertEqual([c[:2] for c in api.writes()], [("PUT", "/workspaces/w1/time-entries/srv-A")])

    def test_a_rate_limited_stop_is_still_queued(self):
        self._seed_cache(running=self._view(self.RUN))
        api = self._api(self.RUN)
        self._answer_running_check(api, clockify.ApiError("Too many requests", 429))
        self.assertIs(self._main("stop", "--expected-id", "srv-A", *self.SCOPE)["queued"], True)
        op, = self._pending()
        self.assertEqual((op["kind"], op["targetEntryId"]), ("stop", "srv-A"))

    # ---- without the options

    def test_without_the_options_a_start_replaces_and_queues_as_before(self):
        self._seed_cache(running=self._view(self.RUN))
        api = self._api(self.RUN)
        res = self._main("start", "--description", "Next", "--project", "p2")
        self.assertEqual((res["note"], res["running"]["id"]), ("Timer started", "srv-new-1"))
        self.assertEqual([c[0] for c in api.writes()], ["PUT", "POST"])
        self.assertEqual(clockify.load_config()["defaultProjectId"], "p2")
        api.hooks["POST"] = mock.Mock(side_effect=clockify.ApiError("Too many requests", 429))
        res = self._main("start", "--description", "Later")
        self.assertEqual((res["ok"], res["queued"]), (True, True))
        self.assertEqual([o["kind"] for o in self._pending()], ["start"])


if __name__ == "__main__":
    unittest.main()
