from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_automation.api import _job_runtime_state
from video_automation.api_job_utils import job_files


class JobRuntimeStateTests(unittest.TestCase):
    def test_completed_queue_with_running_job_file_is_stale_and_recoverable(self) -> None:
        runtime = _job_runtime_state(
            "transcribing",
            {"id": "queue-one", "status": "completed", "worker_pid": None},
            [],
        )

        self.assertFalse(runtime["active"])
        self.assertTrue(runtime["stale"])
        self.assertTrue(runtime["can_cancel"])
        self.assertTrue(runtime["can_delete"])

    @patch("video_automation.api_job_utils.pid_is_alive", return_value=True)
    def test_live_queue_worker_keeps_running_job_protected(self, _alive) -> None:
        runtime = _job_runtime_state(
            "transcribing",
            {"id": "queue-one", "status": "running", "worker_pid": 1234},
            [],
        )

        self.assertTrue(runtime["active"])
        self.assertFalse(runtime["stale"])
        self.assertTrue(runtime["can_cancel"])
        self.assertFalse(runtime["can_delete"])

    def test_terminal_job_remains_deletable_without_cancel(self) -> None:
        runtime = _job_runtime_state("failed", None, [])

        self.assertFalse(runtime["active"])
        self.assertFalse(runtime["stale"])
        self.assertFalse(runtime["can_cancel"])
        self.assertTrue(runtime["can_delete"])


class JobFilesListingTests(unittest.TestCase):
    """job_files() lists a job folder that workers and saves keep changing (409 follow-up item 2)."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.job_dir = Path(self.temp_dir.name) / "job-one"
        self.job_dir.mkdir()
        (self.job_dir / "job.json").write_text("{}", encoding="utf-8")
        self.addCleanup(self.temp_dir.cleanup)

    def _names(self, files: list[dict]) -> list[str]:
        return [item["name"] for item in files]

    def test_lists_every_file_below_the_job_with_its_fields_in_path_order(self) -> None:
        (self.job_dir / "covers").mkdir()
        (self.job_dir / "covers" / "cover-1.jpg").write_bytes(b"jpg")
        (self.job_dir / ".hidden.tmp").write_bytes(b"t")
        (self.job_dir / "cuts.json").write_bytes(b"{}")
        files = job_files(self.job_dir)
        self.assertEqual(self._names(files), [".hidden.tmp", "covers/cover-1.jpg", "cuts.json", "job.json"])
        cover = files[1]
        self.assertEqual(set(cover), {"name", "path", "size_bytes", "modified_at"})
        self.assertEqual((cover["path"], cover["size_bytes"]), (str(self.job_dir / "covers" / "cover-1.jpg"), 3))
        self.assertEqual(job_files(self.job_dir / "missing"), [])

    def test_a_temp_file_renamed_into_place_after_it_was_listed_is_skipped(self) -> None:
        # write_json_atomic: the temp file is listed and found, then os.replace moves it before its stat().
        temp = self.job_dir / ".job.json.1234.5678.tmp"
        temp.write_text('{"status": "rendering_review"}', encoding="utf-8")
        real_is_file = Path.is_file

        def is_file_then_replaced(path: Path) -> bool:
            found = real_is_file(path)
            if found and path.name == temp.name:
                os.replace(path, self.job_dir / "job.json")
            return found

        with patch.object(Path, "is_file", is_file_then_replaced):
            files = job_files(self.job_dir)
        self.assertEqual(self._names(files), ["job.json"])

    def test_a_work_folder_removed_while_the_job_is_listed_is_skipped(self) -> None:
        # render_final_video (segment rendering) removes job_dir/.render_segments when it is done.
        segments = self.job_dir / ".render_segments"
        segments.mkdir()
        (segments / "segment_000.mp4").write_bytes(b"x")
        real_scandir = os.scandir
        removed: list[bool] = []

        def scandir_after_removal(path):
            # On Linux, shutil.rmtree scans by directory file descriptor (an int): those go straight through.
            if not isinstance(path, int) and Path(path).name == ".render_segments" and not removed:
                removed.append(True)
                shutil.rmtree(path)  # rmtree scans the folder too, through this same function
            return real_scandir(path)

        with patch("os.scandir", scandir_after_removal):
            files = job_files(self.job_dir)
        self.assertEqual(removed, [True])  # the folder was removed while the job was being listed
        self.assertFalse(segments.exists())
        self.assertEqual(self._names(files), ["job.json"])


if __name__ == "__main__":
    unittest.main()
