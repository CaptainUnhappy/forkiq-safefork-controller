"""Validated, display-only conflict evidence. Never consumed by write authorization."""
from datetime import datetime
import hashlib
import json
from .gitstore import HistoryConflict
from .safefork import valid_ref, valid_sha


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        return value if datetime.fromisoformat(value).tzinfo is not None else None
    except ValueError:
        return None


def encode(error, config_json):
    if not isinstance(error, HistoryConflict):
        return None
    data = dict(error.detail, version=1, config_sha256=hashlib.sha256(config_json.encode()).hexdigest())
    return json.dumps(data, sort_keys=True)


def view(row):
    row = dict(row)
    raw = row.get("diagnostic_json")
    if not isinstance(raw, str) or len(raw) > 16384:
        return None
    try:
        data = json.loads(raw)
        if (data.get("version") != 1 or data.get("kind") not in ("branch", "tag")
                or data.get("config_sha256") != hashlib.sha256((row.get("config_json") or "").encode()).hexdigest()
                or not timestamp(data.get("checked_at"))
                or not all(valid_ref(data.get(k)) for k in ("source_ref", "target_ref"))
                or not all(valid_sha(data.get(k)) for k in ("source_sha", "target_sha"))):
            return None
        for key in ("target_only", "source_only"):
            if type(data.get(key)) is not int or not 0 <= data[key] <= 10**10:
                data[key] = None
        if type(data.get("common_ancestor")) is not bool:
            data["common_ancestor"] = None
        for key in ("primary_source", "primary_target"):
            if not valid_sha(data.get(key)):
                data[key] = None
        return data
    except (ValueError, TypeError, AttributeError):
        return None


def snapshot(row, conflict=None):
    row = dict(row)
    if conflict and conflict.get("primary_source") and conflict.get("primary_target"):
        return {"source": conflict["primary_source"], "target": conflict["primary_target"],
                "at": conflict["checked_at"], "label": "主分支检查快照", "from_conflict": True}
    at = timestamp(row.get("snapshot_at"))
    if not at:
        try:
            plan = json.loads(row.get("plan_json") or "null")
            at = timestamp(plan.get("checked_at")) if isinstance(plan, dict) else None
        except (ValueError, TypeError):
            pass
    return {"source": row.get("upstream_sha"), "target": row.get("fork_sha"), "at": at,
            "label": "上次核对的主分支快照" if at else "历史主分支记录（快照时间未记录）", "from_conflict": False}
