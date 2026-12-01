import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.db import DB, insert_repository
from app.engine import Worker, register, run_cycle, source_client, verify_live
from app.gitstore import SyncBlocked, RemoteReadUnavailable
from app.github import AuthError, GitHub
from app.errors import protection_notice
from test_safefork import A, B, MAIN, MemoryStore, config, metadata


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DB(Path(self.tmp.name) / "state" / "forkiq.db")
        self.addCleanup(self.db.close)
        self.cfg = config()
        self.source, self.target = metadata(self.cfg)
        self.client = Mock()
        self.client.get_repo.side_effect = lambda name: self.source if name == self.cfg["source"] else self.target
        self.client.actions_enabled.return_value = False
        self.client.has_active_runs.return_value = False
        self.client.installation_token.return_value = "fixture-target"
        self.store = MemoryStore()

    def add(self, enabled=1, review=0, dry=0):
        repo = insert_repository(self.db, owner="owner", name="project-SafeFork", full_name=self.cfg["target"],
                                 upstream_full_name=self.cfg["source"])
        self.db.run("UPDATE repositories SET config_json=?,enabled=?,review_required=?,dry_run_requested=? WHERE id=?",
                    (json.dumps(self.cfg, sort_keys=True), enabled, review, dry, repo))
        return repo

    def cycle(self, **kwargs):
        run_cycle(self.db, self.client, store_type=lambda *args: self.store, **kwargs)

    def row(self, repo=1):
        return self.db.one("SELECT * FROM repositories WHERE id=?", (repo,))

    def pause(self):
        self.db.run("UPDATE repositories SET enabled=0,status='paused',control_epoch=control_epoch+1")

    def test_register_pins_identity_and_stays_paused(self):
        repo = register(self.db, self.client, self.cfg["source"], self.cfg["target"], "public-fork", {}, {})
        row = self.row(repo)
        self.assertEqual((row["enabled"], row["review_required"]), (0, 1))
        self.assertEqual(json.loads(row["config_json"])["source_id"], 11)
        with self.assertRaises(SyncBlocked):
            register(self.db, self.client, self.cfg["source"], self.cfg["target"], "public-fork", {}, {})

    def test_private_registration_requires_authorization_before_read(self):
        with self.assertRaises(SyncBlocked):
            register(self.db, self.client, "a/b", "c/d", "standalone-private", {}, {})
        self.client.get_repo.assert_not_called()

    def test_paused_repo_never_contacts_remote(self):
        self.add(enabled=0)
        self.cycle()
        self.client.get_repo.assert_not_called()
        self.assertEqual(self.store.writes, [])

    def test_dry_run_clears_review_but_never_enables(self):
        self.add(enabled=0, review=1, dry=1)
        self.cycle()
        row = self.row()
        self.assertEqual((row["enabled"], row["review_required"], row["status"]), (0, 0, "paused"))
        self.assertIsNotNone(row["plan_json"])
        self.assertIsNone(row["last_success_at"])
        self.assertEqual(self.store.writes, [])

    def test_conflict_diagnostic_is_not_a_plan_or_new_success_snapshot(self):
        self.add(enabled=0, review=1, dry=1)
        old_time = "2026-01-01T00:00:00+00:00"
        self.db.run("UPDATE repositories SET snapshot_at=?,fork_sha=?,upstream_sha=?", (old_time, A, A))
        self.store.is_ancestor.return_value = False
        self.store.history_difference = Mock(return_value={"target_only": 1, "source_only": 2, "common_ancestor": True})
        self.cycle()
        row = self.row()
        diagnostic = json.loads(row["diagnostic_json"])
        self.assertEqual((row["enabled"], row["review_required"], row["plan_json"]), (0, 1, None))
        self.assertEqual((row["fork_sha"], row["upstream_sha"], row["snapshot_at"]), (A, A, old_time))
        self.assertEqual((diagnostic["target_ref"], diagnostic["target_only"], diagnostic["source_only"]), (MAIN, 1, 2))
        self.assertEqual(self.store.writes, [])
        self.db.run("UPDATE repositories SET dry_run_requested=1")
        self.store.is_ancestor.return_value = True
        self.cycle()
        self.assertIsNone(self.row()["diagnostic_json"])
        self.assertEqual(self.row()["snapshot_at"], self.row()["last_check_at"])
        self.assertEqual(self.row()["enabled"], 0)

    def test_counting_failure_does_not_replace_or_relax_history_protection(self):
        self.add()
        self.store.is_ancestor.return_value = False
        self.store.history_difference = Mock(side_effect=RuntimeError("secret-fixture"))
        self.cycle()
        row = self.row()
        self.assertEqual((row["enabled"], row["review_required"]), (0, 1))
        self.assertIn("不是快进", row["last_error"])
        self.assertIsNone(json.loads(row["diagnostic_json"])["target_only"])
        self.assertNotIn("secret-fixture", row["diagnostic_json"] + row["last_error"])

    def test_success_requires_persisted_latch_then_reenables(self):
        self.add()
        push = self.store.push
        def inspect(updates, expected):
            row = self.row()
            self.assertEqual((row["enabled"], row["review_required"]), (0, 1))
            push(updates, expected)
        self.store.push = inspect
        self.cycle()
        row = self.row()
        self.assertEqual((row["enabled"], row["review_required"], row["status"]), (1, 0, "synced"))
        self.assertEqual(row["fork_sha"], B)

    def test_manual_cycle_does_not_resync_unrequested_enabled_repo(self):
        self.add()
        self.cycle(only_requested=True)
        self.client.get_repo.assert_not_called()
        self.assertIsNone(self.row()["last_success_at"])
        self.db.run("UPDATE repositories SET sync_requested=1")
        self.cycle(only_requested=True)
        self.assertEqual(self.row()["status"], "synced")
        self.assertEqual(self.row()["sync_requested"], 0)

    def test_requested_preview_still_runs_while_paused(self):
        self.add(enabled=0, review=1, dry=1)
        self.cycle(only_requested=True)
        self.assertEqual((self.row()["enabled"], self.row()["review_required"]), (0, 0))
        self.assertEqual(self.store.writes, [])

    def test_actions_enabled_or_in_flight_blocks_all_writes(self):
        for enabled, active in ((True, False), (False, True)):
            self.db.run("DELETE FROM repositories")
            repo = self.add()
            self.client.actions_enabled.return_value = enabled
            self.client.has_active_runs.return_value = active
            self.cycle()
            row = self.row(repo)
            self.assertEqual((row["enabled"], row["review_required"]), (0, 1))
            self.assertEqual(self.store.writes, [])

    def test_removed_source_stays_pinned_and_paused(self):
        self.add()
        self.client.get_repo.side_effect = RuntimeError("fixture-token-must-not-leak")
        self.cycle()
        row = self.row()
        self.assertEqual(row["enabled"], 0)
        self.assertNotIn("fixture-token", row["last_error"])
        self.assertEqual(json.loads(row["config_json"]), self.cfg)

    def test_source_404_preserves_reason_and_stops_without_writes(self):
        self.add()
        self.client.get_repo.side_effect = AuthError("fixture-sensitive-response", status=404)
        self.cycle()
        row = self.row()
        self.assertEqual((row["enabled"], row["review_required"], row["status"]), (0, 1, "needs_attention"))
        self.assertIn("上游仓库不可访问（HTTP 404）", row["last_error"])
        self.assertNotIn("fixture-sensitive", row["last_error"])
        self.assertEqual(protection_notice(row["last_error"])["label"], "上游不可用")
        self.assertEqual(json.loads(row["config_json"]), self.cfg)
        self.assertEqual(self.store.writes, [])
        self.assertEqual(self.row()["retry_count"], 0)

    def test_target_404_and_source_401_are_not_classified_as_deleted_upstream(self):
        for side, status in (("source", 401), ("source", 403), ("target", 404)):
            with self.subTest(side=side, status=status):
                self.db.run("DELETE FROM repositories")
                key = self.add()
                def metadata_read(name):
                    if name == self.cfg[side]:
                        raise AuthError("fixture-sensitive-response", status=status)
                    return self.source if name == self.cfg["source"] else self.target
                self.client.get_repo.side_effect = metadata_read
                self.cycle()
                row = self.row(key)
                self.assertEqual((row["enabled"], row["review_required"]), (0, 1))
                self.assertIsNone(protection_notice(row["last_error"]))
                self.assertNotIn("fixture-sensitive", row["last_error"])
                self.assertEqual(self.store.writes, [])

    def test_metadata_error_keeps_http_status_without_payload(self):
        client = GitHub(token="fixture-only")
        for status in (401, 403, 404):
            with patch.object(client, "_request", return_value=(status, {"secret": "fixture-response"}, {})):
                with self.assertRaises(AuthError) as error:
                    client.get_repo("owner/repo")
            self.assertEqual(error.exception.status, status)
            self.assertNotIn("fixture-response", str(error.exception))

    def test_pause_during_fetch_blocks_push_and_preserves_pause(self):
        self.add()
        self.store.fetch = lambda side, refs: self.pause() if side == "target" else None
        self.cycle()
        self.assertEqual(self.store.writes, [])
        self.assertEqual((self.row()["enabled"], self.row()["status"]), (0, "paused"))

    def test_pause_during_push_is_not_overwritten_by_success(self):
        self.add()
        push = self.store.push
        def pause_after_write(updates, expected):
            push(updates, expected)
            self.pause()
        self.store.push = pause_after_write
        self.cycle()
        self.assertEqual(len(self.store.writes), 1)
        self.assertEqual((self.row()["enabled"], self.row()["status"]), (0, "paused"))
        self.assertEqual(self.row()["review_required"], 1)

    def test_pause_while_archive_is_saved_stops_remote_push(self):
        self.add()
        preserve = self.store.preserve
        def save_then_pause(cfg, expected, archive):
            result = preserve(cfg, expected, archive)
            self.pause()
            return result
        self.store.preserve = save_then_pause
        self.cycle()
        self.assertEqual(self.store.archived[MAIN], B)
        self.assertEqual(self.store.writes, [])
        self.assertEqual((self.row()["enabled"], self.row()["status"]), (0, "paused"))

    def test_crash_during_archive_is_latched_and_never_auto_retried(self):
        self.add()
        self.store.preserve = Mock(side_effect=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.cycle()
        self.assertEqual((self.row()["enabled"], self.row()["review_required"]), (0, 1))
        self.cycle()
        self.store.preserve.assert_called_once()
        self.assertEqual(self.store.writes, [])

    def test_new_preview_is_not_erased_by_old_task(self):
        self.add()
        push = self.store.push
        def newer_request(updates, expected):
            push(updates, expected)
            self.db.run("UPDATE repositories SET enabled=0,status='paused',dry_run_requested=1,control_epoch=control_epoch+1")
        self.store.push = newer_request
        self.cycle()
        self.assertEqual((self.row()["enabled"], self.row()["dry_run_requested"]), (0, 1))

    def test_shutdown_during_fetch_blocks_write(self):
        self.add()
        stopped = []
        self.store.fetch = lambda *args: stopped.append(True)
        self.cycle(cancelled=lambda: bool(stopped))
        self.assertEqual(self.store.writes, [])
        self.assertEqual(self.row()["enabled"], 0)

    def test_disconnect_during_fetch_blocks_write(self):
        self.add()
        self.store.fetch = lambda *args: self.db.set_setting("github_installation_id", "changed")
        self.cycle()
        self.assertEqual(self.store.writes, [])
        self.assertEqual(self.row()["enabled"], 0)

    def test_crash_after_intent_is_latched_across_restart(self):
        self.add()
        self.store.push = Mock(side_effect=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.cycle()
        self.assertEqual((self.row()["enabled"], self.row()["review_required"]), (0, 1))
        self.store.push.reset_mock()
        self.cycle()
        self.store.push.assert_not_called()

    def test_uncertain_push_stops_without_automatic_retry(self):
        self.add()
        self.store.push = Mock(side_effect=RuntimeError("secret-fixture"))
        self.cycle()
        self.cycle()
        self.store.push.assert_called_once()
        self.assertEqual(self.row()["enabled"], 0)
        self.assertNotIn("secret-fixture", self.row()["last_error"])

    def test_separate_private_credential_is_required(self):
        cfg = config(mode="standalone-private", authorized=True, source_secret="source_read")
        root = Path(self.tmp.name)
        with patch.dict(os.environ, FORKIQ_SOURCE_SECRETS_DIR=str(root)):
            with self.assertRaisesRegex(SyncBlocked, "尚未挂载"):
                source_client(cfg, self.client)
            (root / "source_read").write_text("fixture-target")
            with self.assertRaisesRegex(SyncBlocked, "不能与目标"):
                source_client(cfg, self.client)
            (root / "source_read").write_text("fixture-source")
            source = source_client(cfg, self.client)
            self.assertEqual(source.installation_token(), "fixture-source")
            with self.assertRaises(SyncBlocked):
                source_client({**cfg, "source_secret": "../outside"}, self.client)

    def test_read_retry_is_durable_due_bounded_and_cleared_on_success(self):
        self.add()
        fetch = self.store.fetch
        self.store.fetch = Mock(side_effect=RemoteReadUnavailable("read unavailable"))
        with patch("app.engine.time.time", return_value=1000):
            self.cycle()
        self.assertEqual((self.row()["enabled"], self.row()["review_required"], self.row()["status"]), (1, 0, "retrying"))
        self.assertEqual((self.row()["retry_count"], self.row()["next_retry_at"]), (1, 1060))
        self.db.close()
        with patch("app.engine.time.time", return_value=1059):
            self.cycle()  # natural schedule cannot bypass backoff
            self.cycle(only_requested=True)
        self.store.fetch.assert_called_once()
        self.store.fetch = fetch
        with patch("app.engine.time.time", return_value=1060):
            self.cycle(only_requested=True)
        self.assertEqual((self.row()["retry_count"], self.row()["next_retry_at"], self.row()["status"]), (0, 0, "synced"))

    def test_read_retry_budget_exhaustion_stops_and_never_writes(self):
        self.add()
        self.store.refs = Mock(side_effect=RemoteReadUnavailable("read unavailable"))
        clock = 1000
        for count, delay in enumerate((60, 300, 900, 1800, 3600), 1):
            with patch("app.engine.time.time", return_value=clock):
                self.cycle(only_requested=count > 1)
            self.assertEqual((self.row()["retry_count"], self.row()["next_retry_at"]), (count, clock + delay))
            clock += delay
        with patch("app.engine.time.time", return_value=clock):
            self.cycle(only_requested=True)
        self.assertEqual((self.row()["enabled"], self.row()["next_retry_at"]), (0, 0))
        self.assertIn("耗尽", self.row()["last_error"])
        self.assertEqual(self.store.writes, [])
        self.cycle()
        self.assertEqual(self.store.refs.call_count, 6)

    def test_read_error_after_save_or_push_never_auto_retries(self):
        for stage in ("preserve", "push"):
            self.db.run("DELETE FROM repositories")
            repo = self.add()
            self.store = MemoryStore()
            setattr(self.store, stage, Mock(side_effect=RemoteReadUnavailable("read unavailable")))
            self.cycle()
            self.cycle()
            getattr(self.store, stage).assert_called_once()
            self.assertEqual(self.row(repo)["enabled"], 0)
            if stage == "preserve":
                self.assertEqual(self.row(repo)["next_retry_at"], 0)
            else:
                self.assertEqual(self.row(repo)["status"], "verifying")

    def test_pause_disconnect_and_preview_never_gain_retry_authority(self):
        for action in ("pause", "disconnect", "preview"):
            self.db.run("DELETE FROM repositories")
            repo = self.add(enabled=int(action != "preview"), review=int(action == "preview"), dry=int(action == "preview"))
            def fail(*args):
                if action == "pause":self.pause()
                if action == "disconnect":self.db.set_setting("github_installation_id", "changed")
                raise RemoteReadUnavailable("read unavailable")
            self.store.fetch = fail
            self.cycle()
            self.assertEqual((self.row(repo)["enabled"], self.row(repo)["next_retry_at"]), (0, 0))
            self.assertEqual(self.store.writes, [])

    def test_metadata_network_retry_but_auth_errors_stop(self):
        from app.github import AuthError
        for error in (RemoteReadUnavailable("read unavailable"), AuthError("denied")):
            self.db.run("DELETE FROM repositories")
            repo = self.add()
            self.client.get_repo.side_effect = error
            self.cycle()
            self.assertEqual(self.row(repo)["status"], "retrying" if isinstance(error, RemoteReadUnavailable) else "needs_attention")
            self.assertEqual(self.store.writes, [])


class ScheduleTests(unittest.TestCase):
    def test_disabled_verifying_intent_wakes_for_read_only_check(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker(root, str(Path(root) / "unused.pem"))
            with closing(DB(Path(root) / "forkiq.db")) as db:
                insert_repository(db, owner="owner", name="project", full_name="owner/project", upstream_full_name="upstream/project")
                db.run("UPDATE repositories SET enabled=0,review_required=1,status='verifying',push_intent_json='{}',next_retry_at=20")
                db.set_setting("check_interval", "60")
            clock, calls = [0], []
            def wait(seconds):
                clock[0] += seconds
                if clock[0] >= 30: worker.stop_flag.set()
            def cycle(db, client, **kwargs):
                calls.append((clock[0], kwargs["only_requested"]))
                if clock[0] == 20: db.run("UPDATE repositories SET next_retry_at=0,push_intent_json=NULL,status='paused'")
            worker.wake = Mock(wait=wait)
            with patch("app.engine.time.monotonic", side_effect=lambda: clock[0]), patch("app.engine.time.time", side_effect=lambda: clock[0]), \
                 patch("app.engine.client_from_settings", return_value=Mock()), patch("app.engine.run_cycle", side_effect=cycle):
                worker.run()
            self.assertEqual(calls, [(0, False), (20, True)])

    def test_due_retry_wakes_without_postponing_natural_schedule(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker(root, str(Path(root) / "unused.pem"))
            with closing(DB(Path(root) / "forkiq.db")) as db:
                insert_repository(db, owner="owner", name="project", full_name="owner/project", upstream_full_name="upstream/project")
                db.run("UPDATE repositories SET enabled=1,review_required=0,status='retrying',next_retry_at=20")
                db.set_setting("check_interval", "60")
            clock, calls = [0], []
            def wait(seconds):
                clock[0] += seconds
                if clock[0] >= 70:worker.stop_flag.set()
            def cycle(db, client, **kwargs):
                calls.append((clock[0], kwargs["only_requested"]))
                if clock[0] == 20:db.run("UPDATE repositories SET next_retry_at=0,status='synced'")
            worker.wake = Mock(wait=wait)
            with patch("app.engine.time.monotonic", side_effect=lambda: clock[0]), patch("app.engine.time.time", side_effect=lambda: clock[0]), \
                 patch("app.engine.client_from_settings", return_value=Mock()), patch("app.engine.run_cycle", side_effect=cycle):
                worker.run()
            self.assertEqual(calls, [(0, False), (20, True), (60, False)])

    def test_completed_long_cycle_has_a_fresh_idle_heartbeat(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker(root, str(Path(root) / "unused.pem"))
            clock = [1]
            def cycle(*args, **kwargs):
                clock[0] += 120
            def wait(seconds):
                self.assertEqual(worker.busy_since, 0)
                self.assertEqual(worker.last_tick, clock[0])
                worker.stop_flag.set()
            worker.wake = Mock(wait=wait)
            with patch("app.engine.time.monotonic", side_effect=lambda: clock[0]), \
                    patch("app.engine.client_from_settings", return_value=Mock()), \
                    patch("app.engine.run_cycle", side_effect=cycle):
                worker.run()

    def test_manual_request_does_not_delay_scheduled_cycle(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker(root, str(Path(root) / "unused.pem"))
            with closing(DB(Path(root) / "forkiq.db")) as db:
                repo = insert_repository(db, owner="owner", name="project", full_name="owner/project",
                                         upstream_full_name="upstream/project")
                db.set_setting("check_interval", "60")
            clock, calls = [0], []
            def wait(seconds):
                clock[0] += seconds
                if clock[0] == 5:
                    with closing(DB(Path(root) / "forkiq.db")) as db:
                        db.run("UPDATE repositories SET dry_run_requested=1 WHERE id=?", (repo,))
                if clock[0] >= 70:
                    worker.stop_flag.set()
            def cycle(db, client, **kwargs):
                calls.append((clock[0], kwargs["only_requested"]))
                db.run("UPDATE repositories SET dry_run_requested=0,sync_requested=0")
            worker.wake = Mock(wait=wait)
            with patch("app.engine.time.monotonic", side_effect=lambda: clock[0]), \
                    patch("app.engine.client_from_settings", return_value=Mock()), \
                    patch("app.engine.run_cycle", side_effect=cycle):
                worker.run()
            self.assertEqual(calls, [(0, False), (5, True), (60, False)])


class MigrationTests(unittest.TestCase):
    def test_legacy_migration_preserves_copy_and_never_inherits_enable(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "forkiq.db"
            from app.db import SCHEMA
            with closing(sqlite3.connect(path)) as conn:
                conn.executescript(SCHEMA)
                conn.execute("INSERT INTO repositories(owner,name,full_name,created_at,updated_at,enabled,"
                             "sync_requested,restore_backup_id,self_update_interval) VALUES('a','b','a/b','old','old',1,1,8,60)")
                conn.commit()
            db = DB(path)
            row = db.one("SELECT * FROM repositories")
            self.assertEqual((row["enabled"], row["review_required"], row["sync_requested"]), (0, 1, 0))
            self.assertIsNone(row["restore_backup_id"])
            self.assertIsNone(row["self_update_interval"])
            backup = Path(str(path) + ".before-safefork")
            before = backup.read_bytes()
            db.close()
            db = DB(path)
            self.assertEqual(backup.read_bytes(), before)
            self.assertEqual(db.one("SELECT status FROM repositories")["status"], "paused")
            db.close()
            with closing(sqlite3.connect(backup)) as conn:
                self.assertEqual(conn.execute("SELECT enabled FROM repositories").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
