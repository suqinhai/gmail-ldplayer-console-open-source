import sys
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_ROOT))

import ldplayer


class LDPlayerAdapterTests(unittest.TestCase):
    def test_candidates_include_ldplayer14_on_d_drive(self):
        candidates = ldplayer._console_candidates()
        self.assertIn(Path(r"D:\LDPlayer\LDPlayer14\ldconsole.exe"), candidates)

    def test_parse_new_and_legacy_device_names(self):
        self.assertEqual(5555, ldplayer.parse_adb_port("emulator-5554"))
        self.assertEqual(5557, ldplayer.parse_adb_port("127.0.0.1:5557"))

    def test_default_ports_follow_instance_index(self):
        self.assertEqual(5555, ldplayer.default_adb_port(0))
        self.assertEqual(5561, ldplayer.default_adb_port(3))

    def test_list2_parser(self):
        output = "0,LDPlayer,2032678,1704928,1,7456,3500\n1,Worker,0,0,0,0,0"
        with patch.object(ldplayer, "console", return_value=(True, output, "")):
            items = ldplayer.list_instances()
        self.assertEqual([0, 1], [item.index for item in items])
        self.assertEqual("Worker", items[1].name)
        self.assertTrue(items[0].android_started)
        self.assertFalse(items[1].android_started)

    def test_list2_parser_accepts_starting_state_2(self):
        output = "0,LDPlayer,0,0,2,123,456"
        with patch.object(ldplayer, "console", return_value=(True, output, "")):
            item = ldplayer.list_instances()[0]
        self.assertTrue(item.android_started)

    def test_list2_preserves_chinese_instance_names(self):
        output = "0,雷电模拟器,0,0,0,-1,-1,540,960,240\r\n1,测试机,0,0,1,123,456\r\n"
        with patch.object(ldplayer, "find_console", return_value="ldconsole.exe"), patch.object(
            ldplayer.subprocess, "run"
        ) as run:
            for encoding in ("gbk", "utf-8", "utf-8-sig"):
                with self.subTest(encoding=encoding):
                    run.return_value = ldplayer.subprocess.CompletedProcess([], 0, output.encode(encoding), b"")
                    self.assertEqual(["雷电模拟器", "测试机"], [item.name for item in ldplayer.list_instances()])

    def test_command_decodes_stderr_separately_from_stdout(self):
        result = ldplayer.subprocess.CompletedProcess([], 1, "输出".encode("utf-8"), "找不到实例".encode("gbk"))
        with patch.object(ldplayer.subprocess, "run", return_value=result):
            self.assertEqual((False, "输出", "找不到实例"), ldplayer.run_cmd(["ldconsole.exe"]))

    def test_resolve_device_prefers_emulator_serial(self):
        with patch.object(ldplayer, "_online_devices", return_value={"emulator-5554"}):
            self.assertEqual("emulator-5554", ldplayer.resolve_device(5555, connect=False))

    def test_resolve_device_supports_tcp_serial(self):
        with patch.object(ldplayer, "_online_devices", return_value={"127.0.0.1:5555"}):
            self.assertEqual("127.0.0.1:5555", ldplayer.resolve_device(5555, connect=False))

    def test_set_and_clear_android_proxy_use_http_proxy_setting(self):
        with patch.object(ldplayer, "adb_sh", return_value=(True, "ok", "")) as adb_mock:
            self.assertTrue(ldplayer.set_android_proxy(5555, 12345, proxy_host="10.0.2.2")[0])
            self.assertEqual(
                ("settings", "put", "global", "http_proxy", "10.0.2.2:12345"),
                adb_mock.call_args.args[1:],
            )

    def test_disposable_instance_creation_and_removal(self):
        with patch.object(ldplayer, "console", side_effect=[(True, "", ""), (True, "", "")]) as console_mock, patch.object(
            ldplayer, "_instance_by_name_or_index", side_effect=[RuntimeError("missing"), ldplayer.LDInstance(7, "gm-prod-abc", False, 0, 0)]
        ), patch.object(ldplayer, "instance_index", return_value=7):
            item = ldplayer.create_disposable_instance(prefix="gm-prod-", from_index=0)
            ldplayer.remove_instance(item.index)
        self.assertEqual(7, item.index)
        self.assertEqual("copy", console_mock.call_args_list[0].args[0])
        self.assertEqual("remove", console_mock.call_args_list[1].args[0])

    def test_snapshot_environment_writes_file(self):
        import tempfile

        instance = ldplayer.LDInstance(3, "Prod", False, 0, 0)
        with tempfile.TemporaryDirectory() as temp_dir:
            target_dir = __import__("pathlib").Path(temp_dir)
            expected = target_dir / "env-3-20260808-000000.ldbk"
            expected.write_bytes(b"backup")
            with patch.object(ldplayer, "_instance_by_name_or_index", return_value=instance), patch.object(
                ldplayer, "clear_android_proxy", return_value=(True, "")
            ), patch.object(
                ldplayer, "console", return_value=(True, "", "")
            ), patch.object(ldplayer.time, "strftime", return_value="20260808-000000"):
                path = ldplayer.snapshot_environment(instance, target_dir)
            self.assertTrue(__import__("pathlib").Path(path).is_file())


if __name__ == "__main__":
    unittest.main()
