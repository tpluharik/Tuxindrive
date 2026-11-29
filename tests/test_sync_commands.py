"""Exercise production sync commands without GTK startup or cloud access."""
from tests import signal_safety as _signal_safety  # noqa: F401

import ast
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import tempfile
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tuxindrive.config import ConfigStore
from tuxindrive.models import AppConfig, SyncJob, SyncMode
from tuxindrive.network_recovery import retry_wait_seconds
from tuxindrive.policies import PolicyDecision


def controller_methods():
    source = Path(__file__).parents[1] / "src/tuxindrive/app.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    controller = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                      and node.name == "TuxInDriveApplication")
    names = {"run_job", "synchronize_all_now", "_toggle_pause_all", "_sync_pause_menu", "save"}
    selected = [node for node in controller.body if isinstance(node, ast.FunctionDef)
                and node.name in names]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *selected], type_ignores=[]))
    policy = Mock(return_value=SimpleNamespace(evaluate=Mock(return_value=PolicyDecision(True))))
    scope = dict(datetime=datetime, timezone=timezone, SyncMode=SyncMode,
                 retry_wait_seconds=retry_wait_seconds, TransferPolicy=policy,
                 LOGGER=logging.getLogger(__name__), GLib=Mock(), Gtk=Mock())
    exec(compile(module, str(source), "exec"), scope)
    return scope, names


class SyncCommandTests(unittest.TestCase):
    def setUp(self):
        self.scope, names = controller_methods()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.job = SyncJob("cloud", "/synthetic/folder", enabled=False, initialized=True,
                           consecutive_failures=3, last_failure_signature="old failure",
                           network_failures=2, network_retry_at="2026-12-01T00:00:00+00:00",
                           last_error="Keep this diagnostic until a successful retry")
        self.engine = Mock(running_jobs=set())
        self.engine.run_async.return_value = True
        self.store = ConfigStore(Path(self.temporary.name) / "config.json")
        self.controller = SimpleNamespace(
            config=AppConfig(jobs=[self.job]), engine=self.engine, store=self.store,
            window=None, audit=Mock(), _last_started={}, _nautilus_active_jobs=set(),
            _refresh_tray_from_jobs=Mock(), _publish_nautilus_state=Mock(),
            _job_finished=Mock(), _refresh_job_progress=Mock(), stop_job=Mock(),
        )
        for name in names:
            if name in self.scope:
                setattr(self.controller, name, MethodType(self.scope[name], self.controller))

    def test_all_enables_and_persists_folders_streams_and_manual_backups(self):
        stream = SyncJob("cloud", "/synthetic/stream", enabled=False, mode=SyncMode.VIRTUAL_DRIVE)
        backup = SyncJob("cloud", "/synthetic/backup", enabled=False, ai_connector="codex", manual_only=True)
        self.controller.config.jobs += [stream, backup]
        def start(job, callback, **kwargs):
            self.assertTrue(all(j.enabled for j in self.store.load().jobs))
            self.assertTrue(all(j.enabled for j in self.controller.config.jobs))
            self.assertEqual(kwargs["priority"], 0)
            return True
        self.engine.run_async.side_effect = start
        self.controller.synchronize_all_now()
        self.assertEqual(self.engine.run_async.call_count, 3)
        self.assertTrue(backup.manual_only)
        self.assertFalse(backup.allows_automatic_runs)
        self.assertTrue(self.job.initialized)
        self.assertEqual(self.job.consecutive_failures, 0)
        self.assertEqual(self.job.network_retry_at, "")
        self.assertTrue(self.job.last_error)
        self.scope["TransferPolicy"].return_value.evaluate.assert_called_once()

    def test_manual_enable_is_durable_even_when_policy_defers(self):
        denied = PolicyDecision(False, "Paused on a metered network")
        self.controller.run_job(self.job, decision=denied)
        restored = self.store.load().jobs[0]
        self.assertTrue(restored.enabled)
        self.assertEqual(restored.consecutive_failures, 0)
        self.assertEqual(restored.network_retry_at, "")
        self.engine.run_async.assert_not_called()
        self.assertEqual(self.job.last_status, denied.reason)

    def test_configuration_sees_enabled_stream_before_allocating_budget(self):
        self.job.mode = SyncMode.VIRTUAL_DRIVE
        def configured(jobs, accounts):
            self.assertTrue(self.job.enabled)
        self.engine.configure_jobs.side_effect = configured
        self.controller.run_job(self.job)

    def test_automatic_requests_do_not_reenable_or_clear_failures(self):
        self.controller.run_job(self.job, quiet=True)
        self.assertFalse(self.job.enabled)
        self.assertEqual(self.job.consecutive_failures, 3)
        self.engine.configure_jobs.assert_not_called()
        self.assertFalse(self.store.path.exists())

    def test_bulk_resume_still_pauses_again_if_a_safety_check_fails(self):
        from tests.test_network_recovery import application_methods
        from tuxindrive.engine import JobResult
        apply_result = application_methods()["_apply_job_result"]
        self.engine.finalize_traffic.return_value = (0, 0)
        self.controller.notify = Mock()
        for flag in ("requires_resync", "mass_change_blocked", "verification_blocked", "integrity_blocked"):
            with self.subTest(flag=flag):
                self.controller.synchronize_all_now()
                self.assertTrue(self.job.enabled)
                result = JobResult(self.job.id, False, "Synthetic safety failure", Path("/unused.log"), **{flag: True})
                apply_result(self.controller, result)
                self.assertFalse(self.job.enabled)
                self.assertFalse(self.store.load().jobs[0].enabled)

    def test_all_skips_running_jobs_and_never_repeats_completed_one_time_drop(self):
        retired = SyncJob("peer", "/synthetic/drop", one_time_drop_id="retired", initialized=True, enabled=False)
        self.controller.config.jobs.append(retired)
        self.engine.running_jobs.add(self.job.id)
        self.controller.synchronize_all_now()
        self.engine.run_async.assert_not_called()
        self.assertTrue(self.store.load().jobs[0].enabled)
        self.assertFalse(retired.enabled)

    def test_all_with_denied_policy_enables_without_starting_transfers(self):
        self.scope["TransferPolicy"].return_value.evaluate.return_value = PolicyDecision(False, "Battery")
        self.controller.synchronize_all_now()
        self.assertTrue(self.store.load().jobs[0].enabled)
        self.engine.run_async.assert_not_called()

    def test_all_continues_when_one_job_cannot_be_prepared(self):
        other = SyncJob("cloud", "/synthetic/healthy", enabled=False)
        self.controller.config.jobs.append(other)
        self.engine.run_async.side_effect = [False, True]
        self.controller.synchronize_all_now()
        self.assertEqual(self.engine.run_async.call_count, 2)
        self.assertIn(other.id, self.controller._nautilus_active_jobs)
        self.assertNotIn(self.job.id, self.controller._nautilus_active_jobs)

    def test_bulk_resume_saves_once_not_once_per_job(self):
        self.controller.config.jobs.extend(SyncJob("cloud", f"/synthetic/{i}", enabled=False) for i in range(80))
        original = self.store.save
        self.store.save = Mock(wraps=original)
        self.controller.synchronize_all_now()
        self.assertEqual(self.store.save.call_count, 1)
        self.assertEqual(self.engine.run_async.call_count, 81)

    def test_empty_bulk_command_does_not_probe_policy(self):
        self.controller.config.jobs.clear()
        self.controller.synchronize_all_now()
        self.scope["TransferPolicy"].assert_not_called()

    def test_pause_menu_update_blocks_signal_and_does_not_change_jobs(self):
        item = Mock()
        item.get_active.return_value = False
        self.controller._pause_all_item = item
        self.controller._pause_all_handler = 42
        self.controller._sync_pause_menu()
        item.handler_block.assert_called_once_with(42)
        item.set_active.assert_called_once_with(True)
        item.handler_unblock.assert_called_once_with(42)
        self.assertFalse(self.job.enabled)
        self.controller.stop_job.assert_not_called()

    def test_pause_all_can_stop_and_resume_without_reactivating_retired_drop(self):
        retired = SyncJob("peer", "/synthetic/drop", one_time_drop_id="retired", initialized=True, enabled=False)
        self.controller.config.jobs.append(retired)
        item = Mock()
        item.get_active.return_value = True
        self.controller._toggle_pause_all(item)
        self.assertFalse(self.job.enabled)
        self.controller.stop_job.assert_called_once_with(self.job)
        item.get_active.return_value = False
        self.controller._toggle_pause_all(item)
        self.assertTrue(self.job.enabled)
        self.assertFalse(retired.enabled)


@unittest.skipUnless(os.environ.get("TUXINDRIVE_GTK_TESTS") == "1", "Requires an isolated GTK display")
class TraySyncCommandsGtkTests(unittest.TestCase):
    def setUp(self):
        SyncCommandTests.setUp(self)
        from tuxindrive import app
        self.app = app
        app.Gtk.init([])
        self.controller._tray_menu_sections = []
        self.controller.activate = Mock()
        self.controller.quit = Mock()
        self.controller.notify = Mock()
        with patch.object(app, "AyatanaAppIndicator3", Mock()), \
                patch.object(app.GLib, "timeout_add_seconds"):
            app.TuxInDriveApplication._create_indicator(self.controller)
        self.menu = self.controller._tray_menu_sections[0][0]
        self.sync_item = next(item for item in self.menu.get_children()
                              if item.get_label() == "Synchronize all now")
        self.addCleanup(lambda: [menu.destroy() for menu, _ in self.controller._tray_menu_sections])

    def test_real_sync_menu_activation_clears_pause_without_emitting_bulk_toggle(self):
        self.assertTrue(self.controller._pause_all_item.get_active())
        self.controller.stop_job.assert_not_called()
        self.sync_item.activate()
        self.assertFalse(self.controller._pause_all_item.get_active())
        self.assertTrue(self.store.load().jobs[0].enabled)
        self.engine.run_async.assert_called_once()
        self.controller.stop_job.assert_not_called()

    def test_pause_check_follows_individual_resume_and_saved_pause(self):
        self.controller.run_job(self.job)
        self.assertFalse(self.controller._pause_all_item.get_active())
        self.controller._pause_all_item.set_active(True)
        self.assertFalse(self.store.load().jobs[0].enabled)
        self.controller.stop_job.assert_called_once_with(self.job)


if __name__ == "__main__":
    unittest.main()
