"""Validate the internal v2.3 queue payload and its document preconditions."""
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

from rag_pipeline.document_archive import predecessor
from rag_shared.policy import ACCESS_KEYS
from rag_shared.source_check import SECURITY_LEVELS


def _date(value):
    if value is None:
        return None
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Expected an ISO calendar date")
    return parsed


@dataclass(frozen=True)
class RestoreRequest:
    kind: str
    current_id: UUID | None
    security_level: str
    allowed_depts: list[str]
    is_discoverable: bool
    current_end: date | None
    end: date | None
    dept_owner: str | None = None
    requested_by: UUID | None = None
    version_id: UUID | None = None  # 올릴 판
    after: dict[str, Any] = field(default_factory=dict)  # 요청 때 알린 바뀔 열람 값

    @classmethod
    def parse(cls, job):
        try:
            item = json.loads(job.restore_payload)
            kind, doc_id, target = item["kind"], item["doc_id"], UUID(item["version_id"])
            current = item["current_version_id"]
            before = item.get("before", item)  # 요청 때 열람 값. 없는 작업(승인 · 옛 APP)은 바뀌지 않는 작업이라 열람 값 칸이 곧 그 값
            level, depts, discoverable = (before[key] for key in ACCESS_KEYS)
            dept_owner = item.get("dept_owner")
            requested_by_raw = item.get("requested_by")
            if (kind not in ("approve", "rollback", "reactivate") or doc_id != job.doc_id or doc_id != job.lineage
                    or target != job.target_version_id or level not in SECURITY_LEVELS
                    or not isinstance(depts, list) or not all(isinstance(dep, str) for dep in depts)
                    or type(discoverable) is not bool):
                raise ValueError("Invalid restore payload")
            if kind == "approve":
                if not isinstance(dept_owner, str) or not dept_owner.strip():
                    raise ValueError("Invalid restore payload")
            elif dept_owner is not None and (not isinstance(dept_owner, str) or not dept_owner.strip()):
                raise ValueError("Invalid restore payload")
            if requested_by_raw is not None and not isinstance(requested_by_raw, str):
                raise ValueError("Invalid restore payload")
            requested_by = UUID(requested_by_raw) if requested_by_raw is not None else None
            return cls(kind, UUID(current) if current is not None else None, level, depts, discoverable,
                       _date(item["current_effective_to"]), _date(item["effective_to"]) if kind == "reactivate" else None,
                       dept_owner=dept_owner, requested_by=requested_by, version_id=target,
                       after={key: item[key] for key in ACCESS_KEYS})
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise ValueError("Invalid restore payload") from exc

    def allows(self, doc, versions, target, today):
        current = next((row for row in versions if row["version_id"] == doc["current_version_id"]), None)
        if doc["current_version_id"] is not None and current is None:
            return False
        if (doc["current_version_id"], doc["security_level"], sorted(doc["allowed_depts"]), doc["is_discoverable"],
                current["effective_to"] if current else None) != (
                self.current_id, self.security_level, sorted(self.allowed_depts), self.is_discoverable, self.current_end):
            return False
        if self.dept_owner is not None and doc["dept_owner"] != self.dept_owner:
            return False
        if self.kind == "approve":
            if not target or target["version_status"] != "pending_review":
                return False
            return current is None or current["version_status"] == "active"
        if not target or target["version_status"] != "archived":
            return False
        if self.kind == "reactivate":
            return (self.end is None or self.end >= today) and all(row["version_status"] != "active" for row in versions)
        if current is None or current["version_status"] != "active" or (self.current_end is not None and self.current_end < today):
            return False
        previous = predecessor(current, versions)
        return previous is not None and previous["version_id"] == target["version_id"]
