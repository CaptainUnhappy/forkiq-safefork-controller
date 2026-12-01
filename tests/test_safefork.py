"""No network: real bare Git integration plus fail-closed policy tests."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.gitstore import GitStore, SyncBlocked, TransientGitRead, transient_read_error, process_lock
from app.push_guard import matches
from app.safefork import make_plan, synchronize, validate_config, validate_identity, valid_ref, repo_name

A, B, C = "a" * 40, "b" * 40, "c" * 40
MAIN = "refs/heads/main"


def config(**changes):
    value = dict(source="upstream/project", target="owner/project-SafeFork", source_id=11, target_id=22,
                 mode="public-fork", primary="main", branch_map={}, preserved_tags={})
    value.update(changes)
    return value


def metadata(cfg):
    private = cfg["mode"] == "standalone-private"
    source = dict(id=11, full_name=cfg["source"], private=private,
                  visibility="private" if private else "public", default_branch="main")
    target = dict(id=22, full_name=cfg["target"], private=private,
                  visibility="private" if private else "public", fork=not private, archived=False)
    if not private:
        target["parent"] = dict(id=11, full_name=cfg["source"])
    return source, target


class MemoryStore:
    def __init__(self, root=None, source=None, target=None, *tokens):
        self.state = {"source": {MAIN: B}, "target": {MAIN: A}}
        self.writes = []
        self.archived = {}
        self.is_ancestor = Mock(return_value=True)
        self.files = Mock(return_value={"README.md", "code.py"})
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        pass
    def refs(self, side):
        return self.state[side].copy()
    def fetch(self, side, snapshot):
        pass
    def seed_archive(self, config):
        pass
    def archive_plan(self, config, expected):
        return {"path": "repositories/22.git", "before": self.archived.copy(), "local_only": [], "saved": False}
    def archive_refs(self, config):
        return self.archived.copy()
    def preserve(self, config, expected, archive):
        self.archived.update(expected)
        return {**archive, "saved": True, "ref_count": len(self.archived)}
    def push(self, updates, expected):
        self.writes.append(updates.copy())
        self.state["target"].update(updates)


class PolicyTests(unittest.TestCase):
    def test_exclusions_require_exact_non_primary_unmapped_names(self):
        for names in (None, "topic", ["topic", "topic"], ["*"], ["main"], ["sync-control"],
                      ["x..y"], [None], [{}], ["topic"] * 65):
            with self.subTest(names=names), self.assertRaises(SyncBlocked):
                validate_config(config(excluded_branches=names))
        for name in ("topic", "kept"):
            with self.assertRaises(SyncBlocked):
                validate_config(config(branch_map={"topic": "kept"}, excluded_branches=[name]))
        validate_config(config(excluded_branches=["topic/nested"]))

    def test_excluded_divergence_keeps_target_and_other_refs_sync(self):
        ref = "refs/heads/topic"
        store = MemoryStore()
        store.state["source"].update({ref: C, "refs/tags/v1": B})
        store.state["target"][ref] = A
        store.is_ancestor.side_effect = lambda old, new: (old, new) == (A, B)
        plan = synchronize(config(excluded_branches=["topic"]), store, lambda: None, dry_run=False)
        self.assertEqual(plan["updates"], {MAIN: B, "refs/tags/v1": B})
        self.assertEqual(store.state["target"][ref], A)
        self.assertEqual(store.archived[ref], A)
        self.assertEqual(plan["excluded_branches"], ["topic"])
        self.assertEqual(next(d for d in plan["decisions"] if d["source"] == ref)["action"], "excluded")

    def test_excluded_missing_branch_is_not_created_or_pruned(self):
        ref, ordinary = "refs/heads/topic", "refs/heads/old"
        cfg = config(excluded_branches=["topic"], prune_deleted_branches=True)
        plan = make_plan(cfg, {MAIN: A, ref: C}, {MAIN: A}, MemoryStore())
        self.assertEqual(plan["updates"], {})
        plan = make_plan(cfg, {MAIN: A}, {MAIN: A, ref: B, ordinary: C}, MemoryStore(),
                         managed_refs={ref: B, ordinary: C})
        self.assertEqual(plan["deletes"], {ordinary: C})
        self.assertIn(ref, plan["target_only"])

    def test_excluded_target_still_protects_namespace(self):
        with self.assertRaisesRegex(SyncBlocked, "名称冲突"):
            make_plan(config(excluded_branches=["topic"]),
                      {MAIN: A, "refs/heads/topic/nested": B},
                      {MAIN: A, "refs/heads/topic": C}, MemoryStore())

    def test_exclusions_do_not_relax_other_branch_or_tag_guards(self):
        for ref in (MAIN, "refs/heads/other", "refs/tags/v1"):
            store = MemoryStore()
            store.state["source"][MAIN] = A
            store.state["source"][ref] = B
            store.state["target"][ref] = A
            store.is_ancestor.return_value = False
            with self.subTest(ref=ref), self.assertRaises(SyncBlocked):
                synchronize(config(excluded_branches=["topic"]), store, lambda: None, dry_run=False)
            self.assertEqual(store.writes, [])
            self.assertEqual(store.archived, {})

    def test_remote_ref_read_retries_only_classified_transient_errors(self):
        store = GitStore("unused", "source/repo", "target/repo")
        store.run = Mock(side_effect=[TransientGitRead("network"), (0, B + "\t" + MAIN + "\n")])
        with patch("app.gitstore.time.sleep") as sleep:
            self.assertEqual(store.refs("source"), {MAIN: B})
            sleep.assert_called_once_with(1)
        self.assertEqual(store.run.call_count, 2)
        for error in (SyncBlocked("permission"), SyncBlocked("certificate")):
            store.run = Mock(side_effect=error)
            with self.assertRaises(SyncBlocked):store.refs("target")
            self.assertEqual(store.run.call_count, 1)

    def test_transient_ref_retries_are_bounded_and_push_is_not_retried(self):
        store = GitStore("unused", "source/repo", "target/repo")
        store.run = Mock(side_effect=TransientGitRead("network"))
        with patch("app.gitstore.time.sleep"), self.assertRaisesRegex(SyncBlocked, "3 次"):
            store.refs("target")
        self.assertEqual(store.run.call_count, 3)
        memory = MemoryStore();memory.push = Mock(side_effect=TransientGitRead("network"))
        with self.assertRaises(SyncBlocked):synchronize(config(), memory, lambda: None, dry_run=False)
        memory.push.assert_called_once()

    def test_git_network_classification_does_not_retry_access_or_certificate_errors(self):
        for error in ("fatal: unable to access: Failed to connect to github.com after 1403 ms", "gnutls_handshake() failed: The TLS connection was non-properly terminated.", "The requested URL returned error: 502", "unknown read error"):
            self.assertTrue(transient_read_error(error))
        for error in ("SSL certificate problem: unable to get local issuer certificate", "Authentication failed", "The requested URL returned error: 403", "The requested URL returned error: 429", "CONNECT tunnel failed, response 403", "Repository not found", "No space left on device", "cannot allocate memory", "fetch-pack died of signal 9"):
            self.assertFalse(transient_read_error(error))

    def test_git_stderr_classification_is_read_only_and_never_exposes_payload(self):
        with tempfile.TemporaryDirectory() as root:
            store = GitStore(root, "source/repo", "target/repo");store.path = Path(root)
            def process(*args, **kwargs):
                kwargs["stderr"].write(b"fatal: TLS connection was non-properly terminated; fixture-secret")
                return Mock(wait=Mock(return_value=128))
            with patch("app.gitstore.subprocess.Popen", side_effect=process):
                for operation,kind in (("ls-remote", TransientGitRead), ("fetch", TransientGitRead), ("push", SyncBlocked)):
                    with self.assertRaises(kind) as caught:store.run(operation, "https://github.com/source/repo.git", side="source")
                    self.assertNotIn("fixture-secret", str(caught.exception))
                    if operation == "push":self.assertNotIsInstance(caught.exception, TransientGitRead)
                with self.assertRaises(SyncBlocked) as caught:store.run("fetch", "local.git", local=True)
                self.assertNotIsInstance(caught.exception, TransientGitRead)
        with self.assertRaises(SyncBlocked):store.read_remote("push", side="target")

    def test_dry_run_never_pushes(self):
        store = MemoryStore()
        plan = synchronize(config(), store, lambda: None)
        self.assertEqual(plan["updates"], {MAIN: B})
        self.assertEqual(store.writes, [])
        self.assertEqual(store.archived, {})

    def test_archive_failure_prevents_remote_push(self):
        store = MemoryStore()
        store.preserve = Mock(side_effect=SyncBlocked("archive unavailable"))
        with self.assertRaisesRegex(SyncBlocked, "archive unavailable"):
            synchronize(config(), store, lambda: None, dry_run=False)
        self.assertEqual(store.writes, [])

    def test_gate_is_checked_again_after_archiving(self):
        store = MemoryStore()
        gate = Mock(side_effect=[None, SyncBlocked("paused after archive")])
        with self.assertRaisesRegex(SyncBlocked, "paused after archive"):
            synchronize(config(), store, lambda: None, dry_run=False, before_write=gate)
        self.assertEqual(store.archived[MAIN], B)
        self.assertEqual(store.writes, [])

    def test_equal_and_target_only_refs_never_delete(self):
        store = MemoryStore()
        store.state["source"][MAIN] = A
        store.state["target"]["refs/heads/archive"] = C
        plan = synchronize(config(), store, lambda: None, dry_run=False)
        self.assertEqual(plan["target_only"], ["refs/heads/archive"])
        self.assertEqual(store.writes, [])

    def test_non_fast_forward_blocks_entire_batch(self):
        store = MemoryStore()
        store.state["source"]["refs/heads/aaa-new"] = C
        store.is_ancestor.return_value = False
        with self.assertRaisesRegex(SyncBlocked, "不是快进"):
            synchronize(config(), store, lambda: None, dry_run=False)
        self.assertEqual(store.writes, [])

    def test_missing_primary_or_control_collision(self):
        for refs in ({}, {MAIN: A, "refs/heads/sync-control": A}):
            with self.subTest(refs=refs), self.assertRaises(SyncBlocked):
                make_plan(config(), refs, {}, MemoryStore())

    def test_server_created_policy_has_no_reserved_control_branch_and_validates_baseline(self):
        cfg = config(prune_deleted_branches=True)
        plan = make_plan(cfg, {MAIN: A, "refs/heads/sync-control": A}, {}, MemoryStore())
        self.assertIn("refs/heads/sync-control", plan["updates"])
        with self.assertRaisesRegex(SyncBlocked, "基线"):
            make_plan(cfg, {MAIN: A}, {}, MemoryStore(), managed_refs=[MAIN])

    def test_immutable_tag_and_exact_exception(self):
        ref = "refs/tags/v1"
        source, target = {MAIN: A, ref: B}, {MAIN: A, ref: C}
        with self.assertRaisesRegex(SyncBlocked, "标签冲突"):
            make_plan(config(), source, target, MemoryStore())
        cfg = config(preserved_tags={"v1": [C, B]})
        plan = make_plan(cfg, source, target, MemoryStore())
        self.assertEqual(plan["updates"], {})
        self.assertEqual(plan["decisions"][-1]["action"], "preserved")
        source[ref] = A
        with self.assertRaises(SyncBlocked):
            make_plan(cfg, source, target, MemoryStore())
        del source[ref]
        with self.assertRaises(SyncBlocked):
            make_plan(cfg, source, target, MemoryStore())

    def test_mapping_keeps_old_main(self):
        cfg = config(branch_map={"main": "upstream-main"})
        plan = make_plan(cfg, {MAIN: B}, {MAIN: A}, MemoryStore())
        self.assertEqual(plan["updates"], {"refs/heads/upstream-main": B})
        self.assertEqual(plan["target_only"], [MAIN])

    def test_mapping_collision_and_namespace_conflict(self):
        cases = [(config(branch_map={"main": "upstream-main"}),
                  {MAIN: A, "refs/heads/upstream-main": B}, {}),
                 (config(), {MAIN: A, "refs/heads/x/a": B}, {"refs/heads/x": C}),
                 (config(), {MAIN: A, "refs/tags/v/a": B}, {"refs/tags/v": C})]
        for cfg, source, target in cases:
            with self.subTest(source=source), self.assertRaises(SyncBlocked):
                make_plan(cfg, source, target, MemoryStore())

    def test_large_or_empty_deletion_blocks(self):
        for old, new in [({"a", "b", "c"}, {"a"}), ({"a"}, set()),
                         ({str(i) for i in range(300)}, {str(i) for i in range(150)})]:
            store = MemoryStore()
            store.files.side_effect = lambda sha: old if sha == A else new
            with self.subTest(new=len(new)), self.assertRaises(SyncBlocked):
                synchronize(config(), store, lambda: None, dry_run=False)
            self.assertEqual(store.writes, [])

    def test_source_or_target_changes_before_write(self):
        for side in ("source", "target"):
            store, calls = MemoryStore(), []
            def guard():
                calls.append(1)
                if len(calls) == 3:
                    store.state[side][MAIN] = C
            with self.subTest(side=side), self.assertRaises(SyncBlocked):
                synchronize(config(), store, guard, dry_run=False)
            self.assertEqual(store.writes, [])

    def test_identity_gate_failure_is_zero_write(self):
        store = MemoryStore()
        with self.assertRaises(SyncBlocked):
            synchronize(config(), store, Mock(side_effect=SyncBlocked("Actions enabled")), dry_run=False)
        self.assertEqual(store.writes, [])

    def test_before_write_failure_is_zero_write(self):
        store = MemoryStore()
        with self.assertRaises(SyncBlocked):
            synchronize(config(), store, lambda: None, dry_run=False,
                        before_write=Mock(side_effect=SyncBlocked("paused")))
        self.assertEqual(store.writes, [])

    @patch("app.safefork.time.sleep")
    def test_unconfirmed_push_does_not_retry(self, sleep):
        store = MemoryStore()
        store.push = Mock()
        with self.assertRaisesRegex(SyncBlocked, "未完全确认"):
            synchronize(config(), store, lambda: None, dry_run=False)
        store.push.assert_called_once()

    def test_public_and_private_identity(self):
        for cfg in (config(), config(mode="standalone-private", authorized=True, source_secret="read_source")):
            source, target = metadata(cfg)
            validate_identity(cfg, source, target)
            for side, key, value in [(source, "id", 999), (source, "default_branch", "new-main"),
                                     (source, "private", not source["private"]),
                                     (target, "visibility", "internal"), (target, "archived", True),
                                     (target, "fork", not target["fork"])]:
                changed = copy.deepcopy(side)
                changed[key] = value
                with self.subTest(mode=cfg["mode"], key=key), self.assertRaises(SyncBlocked):
                    validate_identity(cfg, changed if side is source else source,
                                      changed if side is target else target)

    def test_private_authorization_and_parent_identity(self):
        with self.assertRaises(SyncBlocked):
            validate_config(config(mode="standalone-private", source_secret="source"))
        cfg = config()
        source, target = metadata(cfg)
        target["parent"]["id"] = 999
        with self.assertRaises(SyncBlocked):
            validate_identity(cfg, source, target)

    def test_mapping_and_ref_validation(self):
        for mapping in ({"main": "sync-control"}, {"main": "main"}, {"main": "x", "x": "y"},
                        {"main": "x", "other": "x"}, {"main": "x.lock"}):
            with self.subTest(mapping=mapping), self.assertRaises(SyncBlocked):
                validate_config(config(branch_map=mapping))
        for ref in ("refs/heads/x..y", "refs/heads/.x", "refs/heads/x.lock", "refs/heads/x y",
                    "refs/heads/x@{1}", "refs/heads/x?", "refs/heads/x\\y", "refs/heads//x"):
            self.assertFalse(valid_ref(ref), ref)
        for name in ("https://github.com/a/b", "a/b?secret", "a/b/c", "a/..", "-a/b"):
            with self.assertRaises(SyncBlocked):
                repo_name(name)

    def test_push_hook_rejects_changed_or_deleted_remote_ref(self):
        expected = {MAIN: [A, B]}
        self.assertTrue(matches(expected, [f"{B} {B} {MAIN} {A}\n"]))
        for line in (f"{B} {B} {MAIN} {C}", f"{B} {B} {MAIN} {'0'*40}",
                     f"(delete) {'0'*40} {MAIN} {A}", "malformed"):
            self.assertFalse(matches(expected, [line]))

    def test_credentials_only_in_child_environment(self):
        store = GitStore(".", "a/b", "c/d", lambda: "", lambda: "secret-fixture")
        with patch.dict(os.environ, {"GIT_TRACE": "1", "GIT_CONFIG_COUNT": "9", "GIT_SSH_COMMAND": "bad"}):
            env = store.env("source")
            self.assertNotIn("GIT_TRACE", env)
            self.assertNotIn("GIT_CONFIG_COUNT", env)
            env = store.env("target")
            self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
            self.assertNotIn("secret-fixture", str(store.__dict__["target"]))
        with patch("app.gitstore.shutil.disk_usage", return_value=Mock(free=10)):
            with self.assertRaisesRegex(SyncBlocked, "磁盘"):
                store.check_space()

    def test_writer_lock_rejects_second_owner(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "writer.lock"
            with process_lock(path), self.assertRaises(SyncBlocked):
                with process_lock(path):
                    pass


class RealGitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.target = self.root / "target.git"
        self.source.mkdir()
        self.git(self.source, "init", "-b", "main")
        self.git(self.source, "config", "user.name", "Test Fixture")
        self.git(self.source, "config", "user.email", "fixture@example.invalid")
        self.a = self.commit("first")
        self.git(self.root, "init", "--bare", str(self.target))
        self.git(self.source, "push", str(self.target), "main:main")
        paths = {"source": self.source.as_uri(), "target": self.target.as_uri()}
        class LocalStore(GitStore):
            def url(self, side):
                return paths[side]
            def env(self, side=None):
                env = super().env(None)
                env.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_COUNT="1",
                           GIT_CONFIG_KEY_0="protocol.file.allow", GIT_CONFIG_VALUE_0="always")
                return env
        self.Store = LocalStore

    def git(self, cwd, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        result = subprocess.run(["git", "-c", "core.hooksPath=" + str(self.root / "no-hooks"), *args],
                                cwd=cwd, env=env, text=True, encoding="utf-8", capture_output=True, check=True)
        return result.stdout.strip()

    def commit(self, text):
        (self.source / "README.md").write_text(text, encoding="utf-8")
        self.git(self.source, "add", "README.md")
        self.git(self.source, "commit", "-m", text)
        return self.git(self.source, "rev-parse", "HEAD")

    def store(self):
        return self.Store(self.root, "unused/source", "unused/target")

    def test_excluded_real_divergence_preserves_remote_and_archive(self):
        ref = "refs/heads/topic"
        self.git(self.source, "checkout", "-b", "topic")
        old = self.commit("target topic")
        self.git(self.source, "push", str(self.target), "topic:topic")
        self.git(self.source, "checkout", "--detach", self.a)
        new = self.commit("different source topic")
        self.git(self.source, "branch", "-f", "topic", new)
        self.git(self.source, "checkout", "main")
        main = self.commit("safe main update")
        self.git(self.source, "tag", "-a", "v1", "-m", "annotated")
        tag = self.git(self.source, "rev-parse", "refs/tags/v1")
        cfg = config(excluded_branches=["topic"], prune_deleted_branches=True)
        with self.store() as store:
            plan = synchronize(cfg, store, lambda: None, dry_run=False)
            expected = {MAIN: main, ref: old, "refs/tags/v1": tag}
            self.assertEqual(store.refs("target"), expected)
            self.assertEqual(store.archive_refs(cfg), expected)
            self.assertEqual(plan["deletes"], {})
        self.git(self.source, "branch", "-D", "topic")
        with self.store() as store:
            plan = synchronize(cfg, store, lambda: None, dry_run=False, managed_refs=expected)
            self.assertEqual(plan["deletes"], {})
            self.assertEqual(store.refs("target"), expected)
            self.assertEqual(store.archive_refs(cfg), expected)

    def test_conflict_evidence_counts_real_git_without_writing(self):
        from app.gitstore import HistoryConflict
        old = self.commit("saved change")
        self.git(self.source, "push", str(self.target), "main:main")
        self.git(self.source, "checkout", "--detach", self.a)
        new = self.commit("different upstream change")
        self.git(self.source, "branch", "-f", "main", new)
        gate = Mock()
        with self.store() as store:
            with self.assertRaises(HistoryConflict) as caught:
                synchronize(config(), store, lambda: None, dry_run=False, before_write=gate)
            detail = caught.exception.detail
            self.assertEqual((detail["target_only"], detail["source_only"], detail["common_ancestor"]), (1, 1, True))
            self.assertEqual((detail["target_sha"], detail["source_sha"]), (old, new))
            self.assertEqual((detail["primary_target"], detail["primary_source"]), (old, new))
            self.assertTrue(detail["checked_at"].endswith("+00:00"))
            self.assertEqual(store.refs("target"), {MAIN: old})
            self.assertFalse(store.archive_path(config()).exists())
        gate.assert_not_called()
        self.git(self.source, "checkout", "--orphan", "replacement")
        unrelated = self.commit("new root")
        self.git(self.source, "branch", "-f", "main", unrelated)
        with self.store() as store:
            with self.assertRaises(HistoryConflict) as caught:
                synchronize(config(), store, lambda: None, dry_run=True)
            self.assertEqual((caught.exception.detail["target_only"], caught.exception.detail["source_only"], caught.exception.detail["common_ancestor"]), (2, 1, False))

    def _engine_network_recovery(self, applied):
        from app.db import DB, insert_repository
        from app.engine import run_cycle
        from app.gitstore import PushNetworkError
        b = self.commit("recoverable change")
        self.git(self.source, "tag", "-a", "v-recovery", "-m", "annotated")
        tag = self.git(self.source, "rev-parse", "refs/tags/v-recovery")
        attempts = []
        class UncertainStore(self.Store):
            def refs(self, side):
                self.ref_readers = {}  # isolated file remotes, no GitHub API
                return super().refs(side)
            def push(self, updates, expected):
                attempts.append(dict(updates))
                if len(attempts) == 1:
                    if applied: super().push(updates, expected)
                    raise PushNetworkError("injected response loss")
                return super().push(updates, expected)
        db = DB(self.root / "forkiq.db")
        self.addCleanup(db.close)
        cfg = config(); source, target = metadata(cfg)
        key = insert_repository(db, owner="owner", name="project-SafeFork", full_name=cfg["target"], upstream_full_name=cfg["source"])
        db.run("UPDATE repositories SET config_json=?,enabled=1,review_required=0", (json.dumps(cfg),))
        client = Mock();client.get_repo.side_effect=lambda name: source if name==cfg["source"] else target
        client.actions_enabled.return_value=False;client.has_active_runs.return_value=False
        with patch("time.time",return_value=1000): run_cycle(db,client,store_type=UncertainStore)
        self.assertEqual(db.one("SELECT status FROM repositories")["status"],"verifying")
        db.close()
        with patch("time.time",return_value=1060): run_cycle(db,client,store_type=UncertainStore,only_requested=True)
        self.assertEqual(len(attempts),1)  # checking never writes, even when target unchanged
        if not applied:
            with patch("time.time",return_value=1060): run_cycle(db,client,store_type=UncertainStore,only_requested=True)
        self.assertEqual(len(attempts),1 if applied else 2)
        self.assertEqual(db.one("SELECT status FROM repositories")["status"],"synced")
        self.assertEqual(self.git(self.target,"rev-parse","main"),b)
        self.assertEqual(self.git(self.target,"rev-parse","refs/tags/v-recovery"),tag)
        with self.store() as store: self.assertEqual(store.archive_refs(cfg),store.refs("target"))

    def test_real_remote_applied_push_with_lost_response_is_not_repeated(self):
        self._engine_network_recovery(True)

    def test_real_remote_unwritten_push_is_replanned_and_saved(self):
        self._engine_network_recovery(False)

    def test_full_history_branches_raw_annotated_tag_and_archive(self):
        b = self.commit("second")
        self.git(self.source, "branch", "feature", b)
        self.git(self.source, "tag", "-a", "v1", "-m", "annotated")
        tag = self.git(self.source, "rev-parse", "refs/tags/v1")
        self.git(self.target, "update-ref", "refs/heads/archive", self.a)
        with self.store() as store:
            plan = synchronize(config(), store, lambda: None, dry_run=False)
            refs = store.refs("target")
            self.assertEqual(refs[MAIN], b)
            self.assertEqual(refs["refs/heads/feature"], b)
            self.assertEqual(refs["refs/tags/v1"], tag)
            self.assertNotEqual(tag, b)
            self.assertEqual(refs["refs/heads/archive"], self.a)
            self.assertEqual(len(plan["updates"]), 3)
        self.assertEqual(self.git(self.target, "rev-list", "--count", "main"), "2")

    def test_dry_run_with_real_git_leaves_target_exactly_unchanged(self):
        self.commit("second")
        self.git(self.source, "branch", "new")
        with self.store() as store:
            before = store.refs("target")
            synchronize(config(), store, lambda: None)
            self.assertEqual(store.refs("target"), before)

    def test_standalone_public_empty_target_archive_and_rewind_protection(self):
        cfg = config(mode="standalone-public")
        self.git(self.target, "update-ref", "-d", MAIN)
        b = self.commit("independent public backup")
        self.git(self.source, "branch", "feature", b)
        self.git(self.source, "tag", "-a", "v-public", "-m", "original annotated tag")
        tag = self.git(self.source, "rev-parse", "refs/tags/v-public")
        expected = {MAIN: b, "refs/heads/feature": b, "refs/tags/v-public": tag}
        with self.store() as store:
            plan = synchronize(cfg, store, lambda: None, dry_run=True)
            self.assertEqual(plan["updates"], expected)
            self.assertEqual(store.refs("target"), {})
            self.assertFalse(store.archive_path(cfg).exists())
            synchronize(cfg, store, lambda: None, dry_run=False)
            self.assertEqual(store.refs("target"), expected)
            self.assertEqual(store.archive_refs(cfg), expected)
            with self.assertRaisesRegex(SyncBlocked, "身份"):
                store.archive_refs(config())
        self.assertEqual(self.git(self.target, "rev-list", "--count", "main"), "2")
        self.git(self.source, "update-ref", MAIN, self.a)
        with self.store() as store:
            with self.assertRaises(SyncBlocked): synchronize(cfg, store, lambda: None, dry_run=False)
            self.assertEqual(store.refs("target"), expected)
            self.assertEqual(store.archive_refs(cfg), expected)

    def test_workflow_files_preserve_git_objects_without_execution(self):
        workflow = self.source / ".github" / "workflows" / "fixture.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: Harmless fixture\non: [push]\njobs:\n  marker:\n    runs-on: ubuntu-latest\n"
                            "    steps:\n      - run: echo fixture > untrusted-marker\n", encoding="utf-8")
        self.git(self.source, "add", ".github/workflows/fixture.yml")
        self.commit("workflow fixture")
        with self.store() as store:
            synchronize(config(), store, lambda: None, dry_run=False)
        ref = "main:.github/workflows/fixture.yml"
        self.assertEqual(self.git(self.source, "rev-parse", ref), self.git(self.target, "rev-parse", ref))
        self.assertFalse((self.root / "untrusted-marker").exists())
        self.assertFalse((self.source / "untrusted-marker").exists())

    def test_upstream_rollback_never_moves_target(self):
        b = self.commit("second")
        self.git(self.source, "push", str(self.target), "main:main")
        self.git(self.source, "update-ref", MAIN, self.a)
        with self.store() as store:
            with self.assertRaisesRegex(SyncBlocked, "不是快进"):
                synchronize(config(), store, lambda: None, dry_run=False)
            self.assertEqual(store.refs("target")[MAIN], b)

    def test_fetch_snapshot_race_aborts(self):
        with self.store() as store:
            snapshot = store.refs("source")
            self.commit("second")
            with self.assertRaisesRegex(SyncBlocked, "引用变化"):
                store.fetch("source", snapshot)

    def test_remote_fetch_retry_preserves_snapshot_and_never_writes_target(self):
        for change in (False, True):
            with self.store() as store:
                snapshot = store.refs("source");target = store.refs("target")
                original = store.run;attempts = []
                def flaky(*args, **kwargs):
                    if args[0] == "fetch" and kwargs.get("side") == "source":
                        attempts.append(True)
                        if len(attempts) == 1:
                            if change:self.commit("source changed during retry")
                            raise TransientGitRead("read interrupted")
                    return original(*args, **kwargs)
                store.run = flaky
                with patch("app.gitstore.time.sleep"):
                    if change:
                        with self.assertRaisesRegex(SyncBlocked, "引用变化"):store.fetch("source", snapshot)
                    else:store.fetch("source", snapshot)
                self.assertEqual(len(attempts), 2)
                self.assertEqual(store.refs("target"), target)
                self.assertFalse(store.archive_path(config()).exists())

    def test_pre_push_guard_blocks_remote_rewind_even_if_push_would_fast_forward(self):
        b = self.commit("second")
        self.git(self.source, "push", str(self.target), "main:main")
        c = self.commit("third")
        with self.store() as store:
            source, target = store.refs("source"), store.refs("target")
            store.fetch("source", source)
            store.fetch("target", target)
            self.assertEqual(target[MAIN], b)
            self.git(self.target, "update-ref", MAIN, self.a)
            with self.assertRaises(SyncBlocked):
                store.push({MAIN: c, "refs/heads/new": c}, target)
            self.assertEqual(store.refs("target"), {MAIN: self.a})

    def test_atomic_push_rejection_leaves_every_ref_unchanged(self):
        b = self.commit("second")
        self.git(self.target, "config", "receive.denyNonFastForwards", "true")
        hooks = self.target / "hooks"
        reject = hooks / "update"
        reject.write_text('#!/bin/sh\n[ "$1" != "refs/heads/new" ]\n', newline="\n")
        reject.chmod(0o700)
        with self.store() as store:
            source, target = store.refs("source"), store.refs("target")
            store.fetch("source", source)
            store.fetch("target", target)
            with self.assertRaises(SyncBlocked):
                store.push({MAIN: b, "refs/heads/new": b}, target)
            self.assertEqual(store.refs("target"), target)

    def test_mapping_can_follow_rewritten_upstream_without_touching_archive(self):
        old = self.commit("old lineage")
        self.git(self.source, "push", str(self.target), "main:main")
        self.git(self.source, "checkout", "--orphan", "new-history")
        new = self.commit("new lineage")
        self.git(self.source, "update-ref", MAIN, new)
        self.git(self.source, "update-ref", "-d", "refs/heads/new-history")
        with self.store() as store:
            synchronize(config(branch_map={"main": "upstream-main"}), store, lambda: None, dry_run=False)
            refs = store.refs("target")
            self.assertEqual(refs[MAIN], old)
            self.assertEqual(refs["refs/heads/upstream-main"], new)

    def test_archive_survives_context_exit_and_can_be_cloned_offline(self):
        b = self.commit("second")
        self.git(self.source, "tag", "-a", "v1", "-m", "immutable annotated tag")
        self.git(self.target, "update-ref", "refs/heads/target-only", self.a)
        with self.store() as store:
            plan = synchronize(config(), store, lambda: None, dry_run=False)
            expected = store.refs("target")
            self.assertEqual(store.archive_refs(config()), expected)
            archive = store.archive_path(config())
            scratch = store.path
            self.assertTrue(plan["archive"]["saved"])
        self.assertFalse(scratch.exists())
        self.assertTrue(archive.exists())
        clone = self.root / "offline"
        self.git(self.root, "clone", "--no-local", str(archive), str(clone))
        self.assertEqual(self.git(clone, "rev-parse", "HEAD"), b)
        self.assertEqual(self.git(clone, "rev-list", "--count", "HEAD"), "2")
        self.assertEqual(self.git(clone, "rev-parse", "v1"), expected["refs/tags/v1"])

    def test_archive_created_even_when_github_has_no_pending_changes(self):
        with self.store() as store:
            plan = synchronize(config(), store, lambda: None, dry_run=False)
            self.assertEqual(plan["updates"], {})
            self.assertEqual(store.archive_refs(config()), {MAIN: self.a})
            self.assertTrue(plan["archive"]["saved"])

    def test_dry_run_never_creates_or_changes_persistent_archive(self):
        with self.store() as store:
            synchronize(config(), store, lambda: None)
            self.assertFalse((self.root / "repositories").exists())
        with self.store() as store:
            synchronize(config(), store, lambda: None, dry_run=False)
            archive = store.archive_path(config())
        before = {str(p.relative_to(archive)): p.read_bytes() for p in archive.rglob("*") if p.is_file()}
        self.commit("second")
        with self.store() as store:
            synchronize(config(), store, lambda: None)
        after = {str(p.relative_to(archive)): p.read_bytes() for p in archive.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

    def test_archive_ahead_after_failed_push_cannot_be_rewound(self):
        b = self.commit("second")
        with self.store() as store:
            store.push = Mock(side_effect=SyncBlocked("network lost"))
            with self.assertRaisesRegex(SyncBlocked, "network lost"):
                synchronize(config(), store, lambda: None, dry_run=False)
            self.assertEqual(store.archive_refs(config())[MAIN], b)
            self.assertEqual(store.refs("target")[MAIN], self.a)
        self.git(self.source, "update-ref", MAIN, self.a)
        with self.store() as store:
            with self.assertRaisesRegex(SyncBlocked, "服务器已有历史"):
                synchronize(config(), store, lambda: None, dry_run=False)
            self.assertEqual(store.archive_refs(config())[MAIN], b)
            self.assertEqual(store.refs("target")[MAIN], self.a)

    def test_archive_can_resume_after_failed_push_and_keep_local_only_ref(self):
        b = self.commit("second")
        self.git(self.target, "update-ref", "refs/heads/old-only", self.a)
        with self.store() as store:
            store.push = Mock(side_effect=SyncBlocked("network lost"))
            with self.assertRaises(SyncBlocked):
                synchronize(config(), store, lambda: None, dry_run=False)
        # External deletion is simulated only in this disposable fixture.
        self.git(self.target, "update-ref", "-d", "refs/heads/old-only")
        with self.store() as store:
            plan = synchronize(config(), store, lambda: None, dry_run=False)
            self.assertEqual(store.refs("target")[MAIN], b)
            self.assertEqual(store.archive_refs(config())["refs/heads/old-only"], self.a)
            self.assertEqual(plan["archive"]["local_only"], ["refs/heads/old-only"])

    def test_archive_tag_cannot_move_even_if_both_remotes_move(self):
        self.git(self.source, "tag", "v1")
        with self.store() as store:
            synchronize(config(), store, lambda: None, dry_run=False)
        b = self.commit("second")
        self.git(self.source, "update-ref", "refs/tags/v1", b)
        self.git(self.source, "push", str(self.target), "main:main")
        self.git(self.target, "update-ref", "refs/tags/v1", b)
        with self.store() as store:
            with self.assertRaisesRegex(SyncBlocked, "服务器已有历史"):
                synchronize(config(), store, lambda: None, dry_run=False)
            self.assertEqual(store.archive_refs(config())["refs/tags/v1"], self.a)

    def test_seed_is_self_contained_and_incremental_fetch_preserves_archive(self):
        with self.store() as store:
            synchronize(config(), store, lambda: None, dry_run=False)
            archive = store.archive_path(config())
        b = self.commit("second")
        with self.store() as store:
            store.seed_archive(config())
            self.assertEqual(store.run("rev-parse", MAIN)[1].strip(), self.a)
            self.assertFalse((store.path / "objects/info/alternates").exists())
            hidden = archive.with_suffix(".hidden")
            archive.rename(hidden)
            try:
                store.run("fsck", "--full", "--no-dangling")
                store.fetch("source", store.refs("source"))
                self.assertTrue(store.is_ancestor(self.a, b))
            finally:
                hidden.rename(archive)
            self.assertEqual(store.archive_refs(config()), {MAIN: self.a})

    def test_archive_identity_mismatch_and_unowned_directory_fail_closed(self):
        with self.store() as store:
            synchronize(config(), store, lambda: None, dry_run=False)
            with self.assertRaisesRegex(SyncBlocked, "身份"):
                store.archive_refs(config(source_id=99))
            with self.assertRaisesRegex(SyncBlocked, "身份"):
                store.seed_archive(config(source_id=99))
            with self.assertRaises(SyncBlocked):
                store.archive_path(config(target_id="../escape"))
        other = self.root / "repositories/23.git"
        other.mkdir()
        with self.store() as store:
            with self.assertRaisesRegex(SyncBlocked, "不能接管"):
                store.archive_refs(config(target_id=23))

    @unittest.skipIf(os.name == "nt", "Creating symlinks requires Windows developer mode or elevation")
    def test_archive_symlink_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "repositories").symlink_to(outside, target_is_directory=True)
        with self.store() as store:
            with self.assertRaisesRegex(SyncBlocked, "受控目录"):
                synchronize(config(), store, lambda: None, dry_run=False)
        self.assertEqual(list(outside.iterdir()), [])

    def test_archive_race_before_save_stops_github_push(self):
        with self.store() as store:
            synchronize(config(), store, lambda: None, dry_run=False)
        self.commit("second")
        with self.store() as store:
            original = store.preserve
            def concurrent_change(cfg, expected, archive):
                self.git(store.archive_path(cfg), "update-ref", "refs/heads/external", self.a)
                return original(cfg, expected, archive)
            store.preserve = concurrent_change
            store.push = Mock()
            with self.assertRaisesRegex(SyncBlocked, "写入前变化"):
                synchronize(config(), store, lambda: None, dry_run=False)
            store.push.assert_not_called()

    def test_prune_managed_branch_both_copies_and_preserve_unknown_and_tags(self):
        cfg = config(prune_deleted_branches=True)
        old = "refs/heads/obsolete"
        self.git(self.source, "branch", "obsolete")
        self.git(self.source, "tag", "v1")
        with self.store() as store:
            baseline = synchronize(cfg, store, lambda: None, dry_run=False)["source"]
        self.git(self.source, "update-ref", "-d", old)
        self.git(self.source, "update-ref", "-d", "refs/tags/v1")
        self.git(self.target, "update-ref", "refs/heads/manual", self.a)
        b = self.commit("next")
        with self.store() as store:
            preview = synchronize(cfg, store, lambda: None, managed_refs=baseline)
            self.assertEqual(preview["deletes"], {old: self.a})
            self.assertIn(old, store.refs("target"))
            self.assertIn(old, store.archive_refs(cfg))
        with self.store() as store:
            plan = synchronize(cfg, store, lambda: None, dry_run=False, managed_refs=baseline)
            expected = {MAIN: b, "refs/heads/manual": self.a, "refs/tags/v1": self.a}
            self.assertEqual(store.refs("target"), expected)
            self.assertEqual(store.archive_refs(cfg), expected)
            self.assertEqual(plan["archive"]["ref_count"], len(expected))

    def test_prune_changed_branch_blocks_fast_forward_batch(self):
        cfg = config(prune_deleted_branches=True)
        old = "refs/heads/obsolete"
        self.git(self.source, "branch", "obsolete")
        with self.store() as store:
            baseline = synchronize(cfg, store, lambda: None, dry_run=False)["source"]
        self.git(self.source, "update-ref", "-d", old)
        b = self.commit("new")
        self.git(self.source, "push", str(self.target), "main:refs/heads/obsolete")
        with self.store() as store:
            before = store.refs("target")
            with self.assertRaisesRegex(SyncBlocked, "待清理分支"):
                synchronize(cfg, store, lambda: None, dry_run=False, managed_refs=baseline)
            self.assertEqual(store.refs("target"), before)

    def test_prune_concurrent_advertisement_change_rejects_entire_atomic_push(self):
        old = "refs/heads/obsolete"
        self.git(self.target, "update-ref", old, self.a)
        b = self.commit("second")
        with self.store() as store:
            source, target = store.refs("source"), store.refs("target")
            store.fetch("source", source); store.fetch("target", target)
            self.git(self.source, "push", str(self.target), "main:refs/heads/obsolete")
            with self.assertRaises(SyncBlocked):
                store.push({MAIN: b}, target, deletes={old: self.a})
            self.assertEqual(store.refs("target"), {MAIN: self.a, old: b})

    def test_prune_failure_keeps_archive_and_no_baseline_never_deletes(self):
        cfg = config(prune_deleted_branches=True)
        old = "refs/heads/obsolete"
        self.git(self.source, "branch", "obsolete")
        with self.store() as store:
            baseline = synchronize(cfg, store, lambda: None, dry_run=False)["source"]
        self.git(self.source, "update-ref", "-d", old)
        with self.store() as store:
            plan = synchronize(cfg, store, lambda: None)
            self.assertEqual(plan["deletes"], {})
            store.push = Mock(side_effect=SyncBlocked("network"))
            with self.assertRaises(SyncBlocked):
                synchronize(cfg, store, lambda: None, dry_run=False, managed_refs=baseline)
            self.assertIn(old, store.archive_refs(cfg))
            self.assertIn(old, store.refs("target"))

    def test_prune_does_not_bypass_rollback_or_moved_tag(self):
        cfg = config(prune_deleted_branches=True)
        b = self.commit("second")
        self.git(self.source, "branch", "obsolete")
        self.git(self.source, "tag", "v1")
        with self.store() as store:
            baseline = synchronize(cfg, store, lambda: None, dry_run=False)["source"]
        self.git(self.source, "update-ref", "-d", "refs/heads/obsolete")
        for ref in (MAIN, "refs/tags/v1"):
            self.git(self.source, "update-ref", ref, self.a)
            with self.store() as store:
                before = store.refs("target")
                with self.assertRaises(SyncBlocked):
                    synchronize(cfg, store, lambda: None, dry_run=False, managed_refs=baseline)
                self.assertEqual(store.refs("target"), before)
            self.git(self.source, "update-ref", ref, b)


if __name__ == "__main__":
    unittest.main()
