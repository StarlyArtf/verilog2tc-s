import sys
import tempfile
import time
import unittest
from pathlib import Path

from tools.layout_quality_observatory import (
    classify_task_failure,
    load_completed_task,
    run_worker_process,
)


class LayoutQualityTaskTests(unittest.TestCase):
    def test_worker_timeout_preserves_progress_and_continues(self):
        with tempfile.TemporaryDirectory() as root:
            result = Path(root) / "result.json"
            progress = Path(root) / "progress.json"
            progress.write_text('{"stage": "routing"}', encoding="utf-8")
            status = run_worker_process(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=0.15,
                result_path=result,
                progress_path=progress,
            )

        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["failure_stage"], "timeout")
        self.assertEqual(status["last_completed_stage"], "routing")
        self.assertAlmostEqual(status["elapsed_seconds"], 0.15, places=2)

    def test_failure_classifier_distinguishes_route_validation_and_postprocess(self):
        self.assertEqual(
            classify_task_failure("topology", "Maze route failed with 3 nets"),
            "routing_failed",
        )
        self.assertEqual(
            classify_task_failure("semantic", "GeometryError: collision"),
            "validation_failed",
        )
        self.assertEqual(
            classify_task_failure("topology_post", "Local router could not reconnect"),
            "postprocessing_failed",
        )

    def test_completed_task_can_be_reused_after_interruption(self):
        with tempfile.TemporaryDirectory() as root:
            result = Path(root) / "result.json"
            board = Path(root) / "circuit.data"
            board.write_bytes(b"board")
            result.write_text(
                '{"status":"ok","requested_layout":"topology","board_file":"circuit.data"}',
                encoding="utf-8",
            )
            loaded = load_completed_task(result, requested_layout="topology")

        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["board_file"], "circuit.data")

    def test_completed_task_is_not_reused_when_configuration_signature_changes(self):
        with tempfile.TemporaryDirectory() as root:
            result = Path(root) / "result.json"
            board = Path(root) / "circuit.data"
            board.write_bytes(b"board")
            result.write_text(
                '{"status":"ok","requested_layout":"topology","board_file":"circuit.data"}',
                encoding="utf-8",
            )
            (Path(root) / "signature.txt").write_text("old", encoding="utf-8")

            self.assertIsNone(load_completed_task(
                result,
                requested_layout="topology",
                expected_signature="new",
            ))


if __name__ == "__main__":
    unittest.main()
