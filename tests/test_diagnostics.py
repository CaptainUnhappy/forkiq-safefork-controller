import json
from pathlib import Path
import tempfile
import unittest
from app.db import DB, insert_repository
from app.diagnostics import encode, view, snapshot
from app.gitstore import HistoryConflict
from test_safefork import A, B, MAIN, config


def evidence(**changes):
    detail = dict(kind="branch", source_ref="refs/heads/topic", target_ref="refs/heads/topic",
                  source_sha=B, target_sha=A, target_only=1, source_only=1, common_ancestor=True,
                  checked_at="2026-01-02T03:04:05+00:00", primary_source=A, primary_target=A)
    detail.update(changes)
    cfg = json.dumps(config(), sort_keys=True)
    return dict(config_json=cfg, diagnostic_json=encode(HistoryConflict("不是快进", detail), cfg))


class DiagnosticTests(unittest.TestCase):
    def test_snapshot_uses_inspected_primary_even_when_other_branch_conflicts(self):
        row = evidence()
        row.update(fork_sha=B, upstream_sha=B, snapshot_at="2026-01-01T00:00:00+00:00")
        conflict = view(row)
        self.assertEqual(snapshot(row, conflict), dict(source=A, target=A, at="2026-01-02T03:04:05+00:00", label="主分支检查快照", from_conflict=True))
        self.assertEqual(conflict["target_ref"], "refs/heads/topic")

    def test_missing_or_invalid_counts_are_unknown_not_zero(self):
        for value in (None, True, -1, "100", 10**11):
            self.assertIsNone(view(evidence(target_only=value))["target_only"])
        self.assertEqual(view(evidence(target_only=0))["target_only"], 0)

    def test_untrusted_or_stale_details_are_not_rendered(self):
        for change in (dict(source_sha="<script>"), dict(target_ref="refs/heads/bad name"), dict(checked_at="invalid")):
            self.assertIsNone(view(evidence(**change)))
        row = evidence(); row["config_json"] = json.dumps(config(source="other/repo"))
        self.assertIsNone(view(row))
        self.assertIsNone(view(dict(diagnostic_json="[]")))

    def test_old_failure_time_is_not_claimed_as_snapshot_time(self):
        row = dict(fork_sha=A, upstream_sha=A, last_check_at="2026-02-01T00:00:00+00:00", last_success_at="2026-01-01T00:00:00+00:00")
        self.assertIsNone(snapshot(row)["at"])
        self.assertIn("未记录", snapshot(row)["label"])

    def test_additive_migration_does_not_enable_or_clear_protection(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.db"
            db = DB(path)
            key = insert_repository(db, owner="owner", name="repo", full_name="owner/repo", upstream_full_name="source/repo")
            db.run("UPDATE repositories SET status='needs_attention',last_error='不是快进',review_required=1 WHERE id=?", (key,))
            before = dict(db.one("SELECT * FROM repositories"))
            db.run("ALTER TABLE repositories DROP COLUMN diagnostic_json")
            db.run("ALTER TABLE repositories DROP COLUMN snapshot_at")
            db.close()
            db = DB(path)
            try:
                self.assertEqual(dict(db.one("SELECT * FROM repositories")), before)
            finally:
                db.close()
