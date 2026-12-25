"""Offline regression checks for Windows workflows. All writes use temporary directories."""
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

WIN = Path(__file__).resolve().parents[1] / "win"
for directory in ("AIO", "moving", "tagging_by_mac", "preprocessing"):
    sys.path.insert(0, str(WIN / directory))

import aio_app as aio
import mac_tag_app as gui
import mac_tag_client as client
import tag_move_app as move

try:
    import PIL
except ImportError:
    PIL = None
else:
    import qq_cache_preclassifier as pre


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "images"
        self.folder.mkdir()
        self.source = self.folder / "sample.jpg"
        self.source.write_bytes(b"original")
        self.library = self.root / "library"
        self.reports = self.root / "reports"
        cache = patch.object(move, "PROJECT_DIR", self.root)
        cache.start()
        self.addCleanup(cache.stop)

    def report(self):
        writer = client.IncrementalReportWriter(self.reports, self.folder, "http://mac.test")
        writer.append(client.TagRecord(str(self.source), "success", 1, "other", ["示例"]))
        return writer.finish(1, "completed")

    def plan(self):
        self.report()
        return move.make_plans(move.load_latest_successful_tags(self.reports), self.library)[0]

    def test_monitor_checks_permission_again_after_scan(self):
        for enabled, current, revision, changed, expected in [
            (False, False, 0, False, False), (True, False, 1, False, False),
            (True, True, 2, False, False), (True, True, 0, True, False),
            (True, True, 0, False, True),
        ]:
            with self.subTest(enabled=enabled, current=current, revision=revision, changed=changed):
                app = Mock(events=queue.Queue(), auto_busy=False, monitor_revision=0, last_move_at=0)
                app.auto_enabled.get.return_value = enabled
                app._auto_settings.return_value = (self.reports, self.library, 1, None)
                app._config_data.return_value = {"count": 1}
                app.archive_module.make_plans.return_value = [SimpleNamespace(state="ready")]
                aio.AioApp._start_check(app, "手动检查")
                event = app.events.get(timeout=3)
                app.events.put(event)
                app.auto_enabled.get.return_value = current
                app.monitor_revision = revision
                if changed:
                    app._config_data.return_value = {"count": 2}
                aio.AioApp._poll_events(app)
                self.assertEqual(app._start_auto_move.called, expected)
                self.assertEqual(app.auto_busy, expected)

    def test_same_second_reports_do_not_overwrite(self):
        with patch.object(client, "datetime", wraps=client.datetime) as clock:
            clock.now.return_value = client.datetime(2026, 1, 1)
            first = self.report()
            second = self.report()
        self.assertNotEqual(first, second)
        self.assertTrue((first / "image_tags.csv").is_file())

    def test_unauthorized_stops_single_and_fallback(self):
        service = Mock()
        service.tag.side_effect = client.TagServiceError(401, "unauthorized")
        service.tag_batch.side_effect = client.TagServiceError(413, "too large")
        for count in (1, 3):
            service.reset_mock()
            with self.assertRaises(client.TagServiceError):
                list(client.tag_batch_records(service, [self.source] * count))
            service.tag.assert_called_once()

    def test_cancel_before_upload(self):
        app = Mock(cancel_event=threading.Event())
        app.cancel_event.set()
        gui.MacTagApp._begin_tagging(app, Mock(), self.folder, self.reports, [self.source], 1, None, None, 0)
        app._tag_worker.assert_not_called()
        app._set_busy.assert_called_once_with(False)
        self.assertFalse(self.reports.exists())

    def test_scan_can_stop_early(self):
        cancelled = Mock(return_value=True)
        self.assertEqual(client.scan_images(self.folder, cancelled=cancelled), [])
        cancelled.assert_called_once()

    def test_clock_stops(self):
        app = Mock(started_at=1.0)
        app._active_elapsed_seconds.return_value = 12
        gui.MacTagApp._stop_clock(app)
        gui.MacTagApp._update_clock(app)
        app.elapsed_var.set.assert_called_once_with("已用时间：12 秒")

    def test_source_replaced_before_delete(self):
        plan = self.plan()
        def change(kind, data):
            if kind == "delete":
                self.source.write_bytes(b"new file at same path")
        result = move.execute_safe_move([plan], self.library, change)
        self.assertEqual(len(result["delete_failed"]), 1)
        self.assertEqual(result["moved"], 0)
        self.assertEqual(self.source.read_bytes(), b"new file at same path")
        self.assertEqual(plan.destination.read_bytes(), b"original")

    def test_cannot_move_after_editing_report_directory(self):
        app = Mock(busy=False, plan_roots=(self.reports, self.library))
        app._current_roots.return_value = (self.root / "other", self.library)
        with patch.object(move.messagebox, "showerror") as error:
            move.TagMoveApp._start_move(app)
        error.assert_called_once()
        app._set_busy.assert_not_called()

    def test_sync_failure_does_not_show_success(self):
        app = Mock(events=queue.Queue())
        app.events.put(("move_finished", dict(moved=1, delete_failed=[], copy_failures=[],
                                              csv_error="sync failed", csv_path=None)))
        with patch.object(move.messagebox, "showwarning") as warn, patch.object(move.messagebox, "showinfo") as info:
            move.TagMoveApp._poll_events(app)
        warn.assert_called_once()
        info.assert_not_called()

    def test_staging_target_removed_before_delete(self):
        plan = self.plan()
        staged = self.library / move.STAGING_DIR_NAME / "run" / plan.destination.relative_to(self.library)
        staged.parent.mkdir(parents=True)
        staged.write_bytes(self.source.read_bytes())
        plans, _ = move.load_staging_recovery_plans(self.reports, self.library)
        def change(kind, data):
            if kind == "recover_delete":
                plan.destination.unlink()
        result = move.execute_staging_recovery(plans, self.library, change)
        self.assertEqual(len(result["delete_failed"]), 1)
        self.assertTrue(self.source.is_file())

    def test_move_and_cleanup_protect_unrelated_files(self):
        plan = self.plan()
        result = move.execute_safe_move([plan], self.library, Mock())
        self.assertEqual(result["moved"], 1)
        self.assertFalse(self.source.exists())
        self.assertEqual(plan.destination.read_bytes(), b"original")
        self.assertTrue(result["csv_path"].is_file())
        plans, _, _ = move.find_fully_archived_reports(self.reports, self.library)
        self.assertEqual(len(plans), 1)
        extra = plans[0].report_dir / "unrelated.png"
        extra.write_bytes(b"keep")
        deleted, failed = move.delete_archived_reports(self.reports, plans, Mock())
        self.assertFalse(deleted)
        self.assertEqual(len(failed), 1)
        self.assertTrue(extra.is_file())
        extra.unlink()
        self.assertEqual(move.delete_archived_reports(self.reports, plans, Mock()), (plans, []))

    @unittest.skipUnless(PIL, "Pillow required")
    def test_unknown_size_is_not_deleted(self):
        unknown = pre.ClassifiedFile(self.source, "99_无法读取", 0, None, None, "", "OSError")
        with patch.object(pre, "classify", return_value=unknown):
            pre.run_preclassification(self.folder, self.library, "move", True, discard_small=True)
        self.assertTrue(self.source.exists())

    @unittest.skipUnless(PIL, "Pillow required")
    def test_nested_output_rejected(self):
        with self.assertRaises(ValueError):
            pre.run_preclassification(self.folder, self.folder / "sub", "move", True)
        self.assertTrue(self.source.exists())

    @unittest.skipUnless(PIL, "Pillow required")
    def test_stop_during_folder_scan(self):
        stop = threading.Event()
        def candidates():
            stop.set()
            yield self.source
            self.fail("Scan did not stop")
        with patch.object(pre, "iter_candidates", return_value=candidates()):
            items, _, stopped = pre.run_preclassification(
                self.folder, self.library, "move", True, stop_event=stop)
        self.assertTrue(stopped)
        self.assertEqual(items, [])
        self.assertTrue(self.source.exists())


if __name__ == "__main__":
    unittest.main()
