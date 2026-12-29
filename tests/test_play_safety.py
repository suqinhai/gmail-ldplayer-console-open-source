import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gmail_register_local as worker
import ldplayer


class PlaySafetyTests(unittest.TestCase):
    def test_prepare_only_checks_device_even_on_repeat(self):
        with (
            patch.object(ldplayer, "ensure_instance", return_value="emulator-5554") as ensure,
            patch.object(ldplayer, "factory_reset_google") as reset,
            patch.object(ldplayer, "adb_sh") as shell,
            patch.object(ldplayer, "remove_all_accounts") as remove,
            redirect_stdout(io.StringIO()) as output,
        ):
            for _ in range(2):
                self.assertEqual(ldplayer.prepare_instance("0", 5555), "emulator-5554")
        ensure.assert_called_with("0", 5555, wait_boot=True)
        reset.assert_not_called()
        shell.assert_not_called()
        remove.assert_not_called()
        self.assertNotIn("ready and clean", output.getvalue())

    def test_store_errors_stop_without_interacting_with_the_page(self):
        for screen, expected in (
            (["我们正在为您更新 Google Play", "无法完成更新", "前往 Google Play"], "无法完成更新"),
            (["从服务器检索信息时出错。DF-DFERH-01", "重试"], "DF-DFERH-01"),
        ):
            with (
                self.subTest(expected=expected),
                patch.object(worker.time, "sleep"),
                patch.object(worker, "visible_texts", return_value=screen) as read,
                redirect_stdout(io.StringIO()) as output,
            ):
                driver = Mock()
                with self.assertRaisesRegex(RuntimeError, expected):
                    worker.proceed_play_store_onboarding(driver)
                read.assert_called_once_with(driver)
                self.assertIn(screen[0], output.getvalue())
                self.assertEqual([c[0] for c in driver.method_calls], ["execute_script"])


if __name__ == "__main__":
    unittest.main()
