"""Fail-closed desktop policy and manual-only callback regressions."""
from tests import signal_safety as _signal_safety  # noqa: F401

import ast
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tuxindrive.callbacks import ChangeMonitor
from tuxindrive.engine import SyncEngine
from tuxindrive.managed_policy import ManagedPolicy, desktop_policy
from tuxindrive.models import Account, AppSettings, Provider, SyncJob, SyncMode
from tuxindrive.peer import PeerError, PeerManager
from tuxindrive.provider_probe import ProviderCapabilityProbe
from tuxindrive.proton import ProtonDriveClient, ProtonDriveError
from tuxindrive.rclone import RcloneClient, RcloneError


class InvalidPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "policy.json"

    def test_absent_policy_preserves_personal_desktop_defaults(self):
        policy = desktop_policy(self.path, require_root=False)
        self.assertFalse(policy.active)
        self.assertFalse(policy.blocked_reason)
        self.assertTrue(policy.provider_allowed(Provider.DROPBOX))
        self.assertTrue(policy.mail_provider_allowed("gmail"))

    def test_malformed_policy_blocks_providers_and_content_but_keeps_diagnostics(self):
        for text in ("{", "[]", '{"schema":999}', '{"allowed_providers":["unknown"]}'):
            with self.subTest(text=text):
                self.path.write_text(text)
                policy = desktop_policy(self.path, require_root=False)
                self.assertTrue(policy.active)
                self.assertTrue(policy.blocked_reason)
                self.assertFalse(policy.provider_allowed(Provider.GOOGLE_DRIVE))
                self.assertFalse(policy.mail_provider_allowed("microsoft365"))
                self.assertFalse(policy.allow_cloud_to_cloud)
                self.assertTrue(policy.allow_audit_export)
                settings = AppSettings(search_content_indexing=True)
                policy.apply(settings)
                self.assertFalse(settings.search_content_indexing)
                self.assertIn("restart", policy.summary)

    def test_unreadable_metadata_and_file_are_blocked(self):
        self.path.write_text("{}")
        for target in ("lstat", "read_text"):
            with self.subTest(target=target), patch.object(Path, target, side_effect=PermissionError("synthetic")):
                self.assertTrue(desktop_policy(self.path, require_root=False).blocked_reason)

    def test_unsafe_ownership_and_permissions_are_not_optional(self):
        self.path.write_text("{}")
        self.path.chmod(0o666)
        self.assertTrue(desktop_policy(self.path).blocked_reason)

    def test_dangling_symbolic_link_is_not_absent_policy(self):
        self.path.symlink_to(self.path.with_name("absent.json"))
        self.assertTrue(desktop_policy(self.path, require_root=False).blocked_reason)

    def test_invalid_utf8_and_directory_are_blocked(self):
        self.path.write_bytes(b"\xff")
        self.assertTrue(desktop_policy(self.path, require_root=False).blocked_reason)
        self.assertTrue(desktop_policy(self.path.parent, require_root=False).blocked_reason)

    def test_valid_policy_behavior_is_unchanged(self):
        self.path.write_text('{"allowed_providers":["google_drive"],"allowed_mail_providers":["gmail"]}')
        policy = desktop_policy(self.path, require_root=False)
        self.assertFalse(policy.blocked_reason)
        self.assertTrue(policy.provider_allowed(Provider.GOOGLE_DRIVE))
        self.assertFalse(policy.provider_allowed(Provider.DROPBOX))


class ProviderAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.policy = ManagedPolicy.invalid("synthetic policy failure")
        self.reason = self.policy.blocked_reason
        self.job = SyncJob("synthetic", "/never-created-by-test", initialized=True)

    def test_rclone_operations_stop_before_runtime_credentials_or_oauth(self):
        client = RcloneClient(admission=lambda: self.reason)
        with patch.object(client, "available") as available, patch("tuxindrive.rclone.spawn_process") as spawn:
            for action in (client.ensure_available, lambda: client._run(["lsjson", "synthetic:"]),
                           lambda: client._run_oauth(["config"], "synthetic", 1)):
                with self.assertRaisesRegex(RcloneError, "invalid managed"):
                    action()
        available.assert_not_called()
        spawn.assert_not_called()

    def test_proton_operations_stop_before_install_login_or_process(self):
        client = ProtonDriveClient(admission=lambda: self.reason)
        with patch.object(client, "resolve") as resolve, patch.object(client, "_platform_name") as platform:
            for action in (client.install, client.login, lambda: client._run(["ls"], timeout=1)):
                with self.assertRaisesRegex(ProtonDriveError, "invalid managed"):
                    action()
        resolve.assert_not_called()
        platform.assert_not_called()

    def test_engine_rejects_manual_dry_run_mount_callback_and_incremental(self):
        engine = SyncEngine(admission=lambda _job: self.reason)
        callback = Mock()
        with patch.object(Path, "mkdir") as mkdir, patch("tuxindrive.engine.ChangeMonitor") as monitor, \
                patch("tuxindrive.engine.spawn_process") as spawn:
            self.assertFalse(engine.run_async(self.job, callback))
            self.assertFalse(engine.run_async(self.job, callback, dry_run=True))
            self.assertTrue(callback.call_args.args[0].cancelled)
            self.assertFalse(engine.start_mount(self.job).success)
            engine.start_callbacks(self.job, callback, Mock())
            self.assertFalse(engine._apply_incremental(self.job, [], callback))
        mkdir.assert_not_called()
        spawn.assert_not_called()
        monitor.assert_not_called()
        self.assertTrue(self.job.enabled)
        self.assertEqual(engine.running_jobs, set())

    def test_queued_worker_rechecks_admission_before_transfer(self):
        engine = SyncEngine(admission=lambda _job: self.reason)
        callback = Mock()
        with patch.object(engine, "_run_git_sync") as git:
            self.job.repository_url = "https://github.com/example/synthetic"
            engine._run_worker(self.job, Path("/unused.log"), callback, False)
        git.assert_not_called()
        self.assertTrue(callback.call_args.args[0].cancelled)

    def test_peer_sharing_discovery_and_connection_are_blocked_before_work(self):
        peer = PeerManager(root=Path("/never-created-by-test"), audit=Mock(), admission=lambda: self.reason)
        with patch("tuxindrive.peer.spawn_process") as spawn, patch.object(peer.discovery, "start") as discover, \
                patch("tuxindrive.peer.resolve_rclone") as resolve:
            for action in (lambda: peer.start(Mock()), peer.start_discovery, peer.discover,
                           lambda: peer.request_access(Mock()), lambda: peer.configure_connection("synthetic", Mock()), peer._rclone):
                with self.assertRaisesRegex(PeerError, "invalid managed"):
                    action()
        spawn.assert_not_called()
        discover.assert_not_called()
        resolve.assert_not_called()

    def test_capability_probe_blocks_before_runner_and_does_not_cache_failure(self):
        reason = [self.reason]
        runner = Mock(return_value=SimpleNamespace(returncode=1, stderr="synthetic"))
        probe = ProviderCapabilityProbe(runner=runner, admission=lambda: reason[0])
        account = Account("synthetic", Provider.GOOGLE_DRIVE, "Synthetic")
        result = probe.probe(account)
        self.assertFalse(result.verified)
        self.assertIn("invalid managed", result.detail)
        runner.assert_not_called()
        self.assertEqual(probe._cache, {})
        reason[0] = ""
        probe.probe(account)
        runner.assert_called_once()

    def test_controller_blocks_sync_runtime_and_mail_without_mutating_saved_state(self):
        from tests.test_sync_commands import controller_methods
        scope, _ = controller_methods()
        controller = SimpleNamespace(managed_policy=self.policy, window=None, engine=Mock())
        scope["run_job"](controller, self.job)
        controller.engine.configure_jobs.assert_not_called()
        self.assertTrue(self.job.enabled)
        source = Path(__file__).parents[1] / "src/tuxindrive/app.py"
        tree = ast.parse(source.read_text())
        app = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TuxInDriveApplication")
        selected = [n for n in app.body if isinstance(n, ast.FunctionDef) and n.name in {"_load_runtime", "_mail_admission"}]
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        scope = {"LOGGER": logging.getLogger(__name__)}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *selected], type_ignores=[])), str(source), "exec"), scope)
        with self.assertRaisesRegex(RuntimeError, "invalid managed"):
            scope["_load_runtime"](controller)
        self.assertEqual(scope["_mail_admission"](controller), self.reason)


class CallbackAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.job = SyncJob("synthetic", "/synthetic", initialized=True, ai_connector="codex", ai_backup_content="all")

    def test_manual_only_and_disabled_jobs_retire_existing_monitor(self):
        for disabled, manual in ((False, True), (True, False)):
            with self.subTest(disabled=disabled, manual=manual):
                self.job.enabled, self.job.manual_only = not disabled, manual
                engine, existing = SyncEngine(), Mock()
                engine._monitors[self.job.id] = existing
                with patch("tuxindrive.engine.ChangeMonitor") as monitor:
                    engine.start_callbacks(self.job, Mock(), Mock())
                monitor.assert_not_called()
                existing.stop.assert_called_once()
                self.assertNotIn(self.job.id, engine.callback_jobs)

    def test_manual_monitor_does_not_scan_or_create_filesystem_watch(self):
        self.job.manual_only = True
        monitor = ChangeMonitor(self.job, lambda: "rclone", Mock(), Mock(), event_factory=Mock())
        with patch.object(monitor, "local_snapshot") as local, patch.object(monitor, "remote_snapshot") as remote:
            monitor._run()
        local.assert_not_called()
        remote.assert_not_called()
        monitor.event_factory.assert_not_called()

    def test_changing_to_manual_during_initial_scan_stops_before_watch_or_remote(self):
        monitor = ChangeMonitor(self.job, lambda: "rclone", Mock(), Mock(), event_factory=Mock())
        def scan():
            self.job.manual_only = True
            return {}
        with patch.object(monitor, "local_snapshot", side_effect=scan), patch.object(monitor, "remote_snapshot") as remote:
            monitor._run()
        monitor.event_factory.assert_not_called()
        remote.assert_not_called()

    def test_monitor_rechecks_after_initial_wait(self):
        monitor = ChangeMonitor(self.job, lambda: "rclone", Mock(), Mock(), event_factory=Mock())
        def wait(_delay):
            self.job.manual_only = True
            return False
        with patch.object(monitor, "local_snapshot", return_value={}), \
                patch.object(monitor.stop_event, "wait", side_effect=wait), \
                patch.object(monitor, "remote_snapshot") as remote:
            monitor._run()
        remote.assert_not_called()
        monitor.event_factory.return_value.close.assert_called_once()

    def test_ordinary_automatic_backup_still_creates_monitor(self):
        engine = SyncEngine()
        with patch("tuxindrive.engine.ChangeMonitor") as monitor:
            engine.start_callbacks(self.job, Mock(), Mock())
        monitor.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
