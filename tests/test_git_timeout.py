"""Timeout injection at the real Git runner; no network or live credentials."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.db import DB, insert_repository
from app.engine import run_cycle
from app.gitstore import GitStore, SyncBlocked
from test_safefork import MemoryStore, config, metadata


def timeout_run(store, *args, **kwargs):
    proc = Mock(pid=12345, wait=Mock(side_effect=[subprocess.TimeoutExpired("fixture", 600), 0]))
    with patch("app.gitstore.subprocess.Popen", return_value=proc), \
         patch("app.gitstore.subprocess.run"), \
         patch("app.gitstore.os.killpg", create=True), \
         patch("app.gitstore.process_capacity", return_value=None):
        return store.run(*args, **kwargs)


class GitTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = GitStore(self.tmp.name, "source/repo", "target/repo")
        self.store.path = Path(self.tmp.name)

    def test_read_and_scratch_timeout_can_restart_whole_plan(self):
        prefix = "--git-dir=" + str(self.store.path / "archive.git")
        cases = [
            (("init", "--bare"), {}),
            (("fsck", "--connectivity-only", "--no-dangling"), {}),
            ((prefix, "fsck", "--connectivity-only", "--no-dangling"), {"local": True}),
            ((prefix, "for-each-ref", "refs/heads/"), {"local": True}),
            ((prefix, "rev-parse", "--is-bare-repository"), {"local": True}),
            (("merge-base", "--is-ancestor", "a" * 40, "b" * 40), {}),
            (("ls-tree", "-r", "a" * 40), {}),
            (("clone", "--local", "--bare", "--no-hardlinks", "archive.git", str(self.store.path / "seeded.git")), {"local": True}),
            (("fetch", "--no-tags", "archive.git"), {"local": True}),
            (("update-ref", "--stdin"), {"input_text": "fixture-secret"}),
        ]
        for args, kwargs in cases:
            with self.subTest(operation=args[:2]):
                with self.assertRaises(SyncBlocked) as caught:
                    timeout_run(self.store, *args, **kwargs)
                self.assertEqual(type(caught.exception).__name__, "PreparationTimeout")
                self.assertNotIn("fixture-secret", str(caught.exception))
                self.assertNotIn(self.tmp.name, str(caught.exception))

    def test_persistent_writes_and_unknown_operations_stay_blocked(self):
        prefix = "--git-dir=" + str(self.store.path / "archive.git")
        cases = [
            ("init", "--bare", str(self.store.path / "archive.git")),
            (prefix, "fetch", "--atomic", "scratch.git"),
            (prefix, "update-ref", "--stdin"),
            (prefix, "symbolic-ref", "HEAD", "refs/heads/main"),
            ("clone", "--bare", "archive.git", str(self.store.path.parent / "outside.git")),
            ("fsck", "--lost-found"),
            ("unknown-fixture-secret",),
        ]
        for args in cases:
            with self.subTest(operation=args[:2]):
                with self.assertRaises(SyncBlocked) as caught:
                    timeout_run(self.store, *args, local=True)
                self.assertIs(type(caught.exception), SyncBlocked)
                self.assertNotIn("fixture-secret", str(caught.exception))
                self.assertNotIn(self.tmp.name, str(caught.exception))

    def test_network_timeout_classification_is_preserved(self):
        for operation, expected in (("ls-remote", "TransientGitRead"), ("fetch", "RemoteReadUnavailable"), ("push", "PushNetworkError")):
            with self.subTest(operation=operation), self.assertRaises(SyncBlocked) as caught:
                timeout_run(self.store, operation, "https://github.com/owner/repo", side="target")
            self.assertEqual(type(caught.exception).__name__, expected)

    def test_preparation_timeout_queues_bounded_retry_but_archive_phase_does_not(self):
        db = DB(Path(self.tmp.name) / "forkiq.db")
        self.addCleanup(db.close)
        cfg = config()
        source, target = metadata(cfg)
        client = Mock()
        client.get_repo.side_effect = lambda name: source if name == cfg["source"] else target
        client.actions_enabled.return_value = client.has_active_runs.return_value = False
        key = insert_repository(db, owner="owner", name="project-SafeFork", full_name=cfg["target"], upstream_full_name=cfg["source"])
        db.run("UPDATE repositories SET config_json=?,enabled=1,review_required=0 WHERE id=?", (json.dumps(cfg), key))
        memory = MemoryStore()
        memory.seed_archive = lambda cfg: timeout_run(self.store, "fsck", "--connectivity-only")
        clock = 1000
        for count, delay in enumerate((60, 300, 900, 1800, 3600), 1):
            with patch("app.engine.time.time", return_value=clock):
                run_cycle(db, client, store_type=lambda *a: memory)
            row = db.one("SELECT * FROM repositories WHERE id=?", (key,))
            self.assertEqual((row["enabled"], row["review_required"], row["status"]), (1, 0, "retrying"))
            self.assertEqual((row["retry_count"], row["next_retry_at"]), (count, clock + delay))
            clock += delay
        with patch("app.engine.time.time", return_value=clock):
            run_cycle(db, client, store_type=lambda *a: memory)
        self.assertEqual(db.one("SELECT enabled FROM repositories WHERE id=?", (key,))[0], 0)
        self.assertEqual(memory.writes, [])
        db.run("UPDATE repositories SET enabled=1,review_required=0,retry_count=0,next_retry_at=0 WHERE id=?", (key,))
        memory.seed_archive = lambda cfg: None
        memory.preserve = lambda *a: timeout_run(self.store, "fsck", "--connectivity-only")
        run_cycle(db, client, store_type=lambda *a: memory)
        row = db.one("SELECT * FROM repositories WHERE id=?", (key,))
        self.assertEqual((row["enabled"], row["review_required"], row["next_retry_at"]), (0, 1, 0))
        self.assertEqual(memory.writes, [])


if __name__ == "__main__":
    unittest.main()
