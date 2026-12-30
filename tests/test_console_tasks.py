import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import console_server as server
from console_store import DEFAULT_SETTINGS
from task_status import PLAY_STORE_HANDOFF_EXIT


class BatchTests(unittest.TestCase):
    def test_log_keeps_chinese_characters_across_read_boundaries(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(server, "RUNSTATE", Path(temp)),
            patch.dict(server.os.environ, {"PYTHONIOENCODING": "gbk"}),
            patch.object(server.STORE, "get_settings", return_value=DEFAULT_SETTINGS),
            patch.object(server.ldplayer, "list_instances", return_value=[Mock(index=0)]),
        ):
            manager = server.TaskManager()
            task, _, env = manager._prepare({"instance": 0})
            manager._task = task
            with task.log_handle as log:
                prefix = "a" * 255_999
                log.write(prefix + "中文日志\n")
                first = manager.read_log(0)
                self.assertEqual(len(prefix), first["offset"])
                self.assertEqual(prefix, first["text"])
                second = manager.read_log(first["offset"])
                self.assertEqual("中文日志", second["text"].rstrip())
                self.assertEqual(task.log_path.stat().st_size, second["offset"])
                self.assertEqual("utf-8", env["PYTHONIOENCODING"])

    def run_batch(self, codes, total):
        manager = server.TaskManager()
        task = server.RunningTask(
            id="test", instance=0, prefix="", total=total, started_at=1,
            log_path=Path("unused.log"), log_handle=io.StringIO(), command=[], environment={},
        )
        manager._task = task
        processes = [Mock(wait=Mock(return_value=code)) for code in codes]
        with (
            patch.object(server, "STORE") as store,
            patch.object(server.subprocess, "Popen", side_effect=processes) as launch,
        ):
            manager._run_batch(task, [], {})
        self.assertEqual(launch.call_count, len(codes))
        self.assertTrue(task.log_handle.closed)
        self.assertEqual(manager.snapshot(), store.save_task.call_args.args[0])
        return manager.snapshot(), store

    def test_handoff_stops_remaining_items_without_importing_a_stale_account(self):
        task, store = self.run_batch([PLAY_STORE_HANDOFF_EXIT], total=3)
        self.assertEqual(task["state"], "play_store_manual")
        self.assertEqual((task["completed"], task["failed"]), (0, 0))
        self.assertEqual(task["exitCode"], PLAY_STORE_HANDOFF_EXIT)
        store.import_legacy.assert_not_called()

    def test_batch_status_includes_earlier_failures(self):
        for codes, expected in (([1], "failed"), ([1, 0], "partial"), ([0], "finished")):
            with self.subTest(codes=codes):
                task, _ = self.run_batch(codes, total=len(codes))
                self.assertEqual(task["state"], expected)
                self.assertEqual(task["exitCode"], codes[-1])


if __name__ == "__main__":
    unittest.main()
