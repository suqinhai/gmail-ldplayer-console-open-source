import sys
import tempfile
import unittest
from pathlib import Path


MODULE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_ROOT))

from console_store import ConsoleStore, current_totp, normalize_totp_secret
from task_status import PLAY_STORE_HANDOFF_EXIT


class ConsoleStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = ConsoleStore(Path(self.temp_dir.name) / "console.db")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_history_reinterprets_only_legacy_finished_batches(self):
        for key, state, completed, failed, code, expected in (
            ("all_failed", "finished", 0, 1, 1, "failed"),
            ("mixed", "finished", 1, 1, 0, "partial"),
            ("success", "finished", 1, 0, 0, "finished"),
            ("stopped", "stopped", 0, 1, 1, "stopped"),
            ("running", "running", 0, 1, 1, "running"),
            ("handoff", "finished", 0, 1, PLAY_STORE_HANDOFF_EXIT, "play_store_manual"),
        ):
            with self.subTest(key=key):
                self.store.save_task({
                    "id": key, "state": state, "completed": completed,
                    "failed": failed, "exitCode": code, "total": completed + failed,
                })
                row = next(item for item in self.store.task_history() if item["id"] == key)
                self.assertEqual(row["state"], expected)
                self.assertEqual(row["exitCode"], code)
                self.assertEqual(row["failed"], 0 if key == "handoff" else failed)

    def test_account_secrets_round_trip_and_stay_out_of_list(self):
        account = self.store.upsert_account(
            {
                "email": "sample@gmail.com",
                "password": "Pass1234!",
                "phone": "+15551234",
                "status": "active",
            }
        )
        self.assertEqual("Pass1234!", account["password"])
        listed = self.store.list_accounts()["items"][0]
        self.assertNotIn("password", listed)
        self.assertTrue(listed["hasPassword"])
        self.assertEqual("+15551234", self.store.get_account(account["id"], True)["phone"])

    def test_totp_matches_rfc_vector(self):
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        code, _ = current_totp(secret, now=59)
        self.assertEqual("287082", code)

    def test_totp_generation_updates_account(self):
        account = self.store.upsert_account({"email": "totp@gmail.com"})
        updated = self.store.set_totp(account["id"], generate=True)
        self.assertEqual("pending", updated["twofaStatus"])
        self.assertEqual(32, len(normalize_totp_secret(updated["totpSecret"])))
        self.assertEqual(6, len(updated["code"]))

    def test_invalid_totp_secret_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.upsert_account({"email": "bad-totp@gmail.com", "totpSecret": "not-valid-***"})

    def test_settings_are_merged_and_encrypted(self):
        token = "test-sms-token"
        settings = self.store.save_settings({"registration": {"quantity": 4}, "sms": {"token": token}})
        self.assertEqual(4, settings["registration"]["quantity"])
        self.assertTrue(settings["registration"]["secondLogin"])
        self.assertEqual(token, self.store.get_settings()["sms"]["token"])
        raw = (Path(self.temp_dir.name) / "console.db").read_bytes()
        self.assertNotIn(token.encode(), raw)

    def test_environment_fields_round_trip(self):
        account = self.store.upsert_account(
            {
                "email": "env@gmail.com",
                "proxyUrl": "socks5://user:pass@example.com:1000",
                "environmentPath": "D:/env/sample.ldbk",
                "environmentFingerprint": {"android_id": "abc123", "model": "Pixel 6"},
                "smsProvider": "hero",
                "smsCountry": "8",
                "androidId": "abc123",
            }
        )
        listed = self.store.list_accounts()["items"][0]
        self.assertEqual("socks5://user:pass@example.com:1000", listed["proxyUrl"])
        self.assertEqual("D:/env/sample.ldbk", listed["environmentPath"])
        self.assertEqual("abc123", listed["environmentFingerprint"]["android_id"])
        self.assertEqual("hero", listed["smsProvider"])


if __name__ == "__main__":
    unittest.main()
