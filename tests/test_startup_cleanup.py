import io
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from itertools import combinations
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import console_server as server
import ldplayer
from console_store import DEFAULT_SETTINGS


class StartupCleanupTests(unittest.TestCase):
    def test_every_combination_only_touches_selected_packages_after_boot(self):
        groups = {
            "accounts": [],
            "google": ["com.google.android.gms", "com.google.android.gsf"],
            "gmail": ["com.google.android.gm"],
            "playStore": ["com.android.vending"],
        }
        for count in range(5):
            for selected in combinations(groups, count):
                with (
                    self.subTest(selected=selected),
                    patch.object(ldplayer, "ensure_instance", return_value="emulator-5560") as boot,
                    patch.object(ldplayer, "_google_accounts", return_value=[]) as accounts,
                    patch.object(ldplayer, "adb_sh", return_value=(True, "Success", "")) as shell,
                    redirect_stdout(io.StringIO()),
                ):
                    actions = Mock()
                    actions.attach_mock(boot, "boot")
                    actions.attach_mock(accounts, "accounts")
                    actions.attach_mock(shell, "shell")
                    self.assertEqual(ldplayer.prepare_instance("3", cleanup=selected), "emulator-5560")
                    expected = [call.boot("3", 5561, wait_boot=True)]
                    if "accounts" in selected:
                        expected.append(call.accounts(5561))
                    for key in selected:
                        for package in groups[key]:
                            expected.extend([
                                call.shell(5561, "am", "force-stop", package, timeout=20),
                                call.shell(5561, "pm", "clear", package, timeout=60),
                            ])
                    self.assertEqual(actions.mock_calls, expected)

    def test_account_removal_is_targeted_and_verified(self):
        before = """User UserInfo{0:Owner:13}:
          Accounts: 2
            Account {name=other@example.org, type=other}
            Account {name=target@gmail.com, type=com.google}
          History:
            Account {name=old@gmail.com, type=com.google}"""
        after = "Accounts: 1\n  Account {name=other@example.org, type=other}"
        for label in ("移除账号", "删除帐号", "Remove account"):
            with (
                self.subTest(label=label),
                patch.object(ldplayer, "adb_sh", side_effect=[
                    (True, before, ""), (True, before, ""), (True, "", ""),
                    (True, "", ""), (True, after, ""),
                ]),
                patch.object(ldplayer, "_dump_nodes", side_effect=[
                    [("other@example.org", 1, 1), ("target@gmail.com", 2, 2)],
                    [(label, 3, 3)], [(label, 4, 4)],
                ]),
                patch.object(ldplayer, "_tap") as tap,
                patch.object(ldplayer.time, "sleep"),
                redirect_stdout(io.StringIO()) as output,
            ):
                warn = Mock()
                ldplayer._cleanup_on_start(5555, ("accounts",), warn)
                warn.assert_not_called()
                self.assertEqual(tap.call_args_list, [call(5555, i, i) for i in (2, 3, 4)])
                self.assertNotIn("@", output.getvalue())

    def test_partial_failures_are_reported_without_skipping_other_selections(self):
        warn = Mock()
        with (
            patch.object(ldplayer, "_google_accounts", return_value=["sample@gmail.com"]),
            patch.object(ldplayer, "remove_all_accounts", return_value=0),
            patch.object(ldplayer, "adb_sh", side_effect=[
                (True, "", ""), (True, "", ""), (True, "Failed", ""),
                (True, "", ""), (True, "Success", ""),
            ]),
            redirect_stdout(io.StringIO()) as output,
        ):
            ldplayer._cleanup_on_start(5555, ("accounts", "gmail", "playStore"), warn)
        self.assertEqual(warn.call_count, 2)
        self.assertIn("仍有 1", warn.call_args_list[0].args[0])
        self.assertIn("com.google.android.gm", warn.call_args_list[1].args[0])
        self.assertIn("com.android.vending", output.getvalue())

    def test_unreadable_account_list_is_not_reported_as_empty(self):
        with (
            patch.object(ldplayer, "adb_sh", return_value=(True, "Accounts: 1\n  unavailable", "")),
            patch.object(ldplayer, "remove_all_accounts") as remove,
        ):
            warnings = []
            ldplayer._cleanup_on_start(5555, ("accounts",), warnings.append)
            remove.assert_not_called()
            self.assertIn("无法读取", warnings[0])


class ConsoleStartupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(server, "RUNSTATE", Path(temp)))
        stack.enter_context(patch.object(server, "AUTO_PREPARE_EMULATOR", True))
        stack.enter_context(patch.object(server, "STORE")).get_settings.return_value = DEFAULT_SETTINGS
        stack.enter_context(patch.object(ldplayer, "list_instances", return_value=[Mock(index=3)]))
        self.manager = server.TaskManager()

    def test_manual_launch_needs_explicit_valid_selection_and_instance(self):
        with (
            patch.object(ldplayer, "ensure_instance") as boot,
            patch.object(ldplayer, "prepare_instance") as prepare,
        ):
            self.manager.launch_instance({"index": 3})
            boot.assert_called_once_with("3", 5561, wait_boot=True)
            for payload in (
                {"startupCleanup": ["gmail"]},
                {"index": 1, "startupCleanup": ["google"]},
                {"index": 3, "startupCleanup": "gmail"},
                {"index": 3, "startupCleanup": ["com.example.app"]},
            ):
                with self.subTest(payload=payload), self.assertRaises(server.ApiError):
                    self.manager.launch_instance(payload)
            prepare.assert_not_called()
            self.manager.launch_instance({"index": 3, "startupCleanup": ["gmail"]})
            self.assertEqual(prepare.call_args.args, ("3", 5561))
            self.assertEqual(prepare.call_args.kwargs["cleanup"], ("gmail",))

    def test_busy_instance_is_protected(self):
        payload = {"index": 3, "startupCleanup": ["accounts"]}
        with patch.object(ldplayer, "prepare_instance") as prepare:
            self.manager._task = Mock(instance=3, state="running")
            with self.assertRaises(server.ApiError):
                self.manager.launch_instance(payload)
            self.manager._task = None
            with patch.object(server.LOGINS, "list_active", return_value=[{"environment": {"instance": 3}}]):
                with self.assertRaises(server.ApiError):
                    self.manager.launch_instance(payload)
            prepare.assert_not_called()

    def test_launch_route_reports_cleanup_failures_and_releases_the_instance(self):
        handler = Mock(path="/api/instance/launch")
        handler._read_json.return_value = {"index": 3, "startupCleanup": ["gmail"]}
        with (
            patch.object(server, "TASKS", self.manager),
            patch.object(ldplayer, "ensure_instance", side_effect=[RuntimeError("offline"), "emulator-5560"]),
            patch.object(ldplayer, "adb_sh", return_value=(False, "", "denied")) as shell,
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                server.Handler._route_post(handler)
            shell.assert_not_called()
            server.Handler._route_post(handler)
        response = handler._send_json.call_args.args[1]
        self.assertEqual(response["device"], "emulator-5560")
        self.assertIn("denied", response["warnings"][0])

    def test_cleanup_is_only_forwarded_to_the_first_fresh_launch(self):
        for mode in ("new", "phone", "security"):
            with self.subTest(mode=mode), patch.object(server.subprocess, "Popen") as launch:
                launch.return_value.wait.return_value = 0
                task, command, env = self.manager._prepare({
                    "instance": 3, "mode": mode, "quantity": 2, "startupCleanup": ["gmail", "google"],
                })
                self.manager._task = task
                self.manager._run_batch(task, command, env)
                expected = [command]
                if mode == "new":
                    expected.insert(0, [*command, "--startup-cleanup", "gmail", "google"])
                self.assertEqual([c.args[0] for c in launch.call_args_list], expected)


if __name__ == "__main__":
    unittest.main()
