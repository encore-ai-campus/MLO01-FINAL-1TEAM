"""문서 하나의 지금 상태(`doc_lineage_index` 의 한 줄)를 그 문서의 줄들에서 냄. Flink 를 모르는 순수 함수.

늦은 일이 아니라 상태에서 정함: 줄이 어떤 순서로 오든, 두 번 오든 결과가 같음. 감사는 보지 않아 누가 문서를 열어도 바뀌지 않음.
"""
from datetime import datetime, timezone

PACK = "seed_or_pack"  # 접수 없이 들어온 문서
NO_JOB = "none"  # 처리한 작업이 없음(팩)


def _iso(ms: int) -> str:
    """Debezium 이 시각을 적는 꼴과 같게 하여 글자로 견줌."""
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _norm(ts: str) -> str:
    """Debezium 정각 초(`...Z`)와 소수점 시각(`....000000Z`)을 같은 6자리 UTC 꼴로 맞춰 글자 비교 역전을 막음."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _changed_at(op: str, committed_ms: int, row: dict, before: dict | None) -> str:
    """판의 상태가 바뀐 때(표에 없음). 상태가 그대로면(폐기 · 보관 고정 · 다시 읽은 스냅샷) 앞의 때, 스냅샷에서 달라졌으면 끊긴 사이에 바뀐 것이라 스냅샷을 읽은 때(history.sql 과 같음)."""
    if before and before["status"] == row["version_status"]:
        return before["changed_at"]
    return _norm(row["created_at"]) if before is None and op != "u" else _iso(committed_ms)


def add(held: dict, table: str, op: str, lsn: int, committed_ms: int, row: dict) -> dict:
    """줄 하나를 더한 상태."""
    if table == "document_version":
        versions = held.setdefault("versions", {})
        before = versions.get(row["version_id"])  # 한 판의 줄은 한 토픽에 차례로 있음. 두 번 온 앞의 줄만 거름
        if before is None or lsn > before["lsn"]:
            versions[row["version_id"]] = {
                "lsn": lsn, "status": row["version_status"], "created_at": _norm(row["created_at"]), "from_intake": row["source_intake_id"] is not None,
                "pinned": row["chunk_archive_sha256"] is not None, "changed_at": _changed_at(op, committed_ms, row, before)}
    elif table == "document_intake" and row["kind"] == "ingest":
        found = {"id": row["intake_id"], "via": row["via"], "at": _norm(row["created_at"]), "trace_id": row["trace_id"]}
        held["first"] = min(held.get("first", found), found, key=lambda i: (i["at"], i["id"]))
        held["last"] = max(held.get("last", found), found, key=lambda i: (i["at"], i["id"]))
    elif table == "pipeline_job_result":
        found = {"id": row["job_id"], "outcome": row["outcome"], "code": row["result_code"], "at": _norm(row["finished_at"]), "trace_id": row["trace_id"]}
        held["job"] = max(held.get("job", found), found, key=lambda j: (j["at"], j["id"]))
    return held


def _stage(versions: list[dict], last: dict | None, job: dict | None) -> str:
    states = {version["status"] for version in versions}
    for status, stage in (("pending_review", "pending_review"), ("active", "published"), ("archived", "retired"), ("rejected", "rejected")):
        if status in states:
            return stage
    return "finished" if job and job["at"] >= last["at"] else "received"


def _origin(versions: list[dict], first: dict | None) -> str:
    packed = min((version["created_at"] for version in versions if not version["from_intake"]), default=None)
    return first["via"] if first and (packed is None or first["at"] <= packed) else PACK


def row(held: dict) -> dict | None:
    """색인의 한 줄. 판도 접수도 없으면 없음: 버려진 예약의 결과만 있는 번호는 문서가 아님."""
    versions, last, job = held.get("versions", {}), held.get("last"), held.get("job")
    if not versions and last is None:
        return None
    known = list(versions.values())
    latest = max((item for item in (last, job) if item), key=lambda item: item["at"], default={})
    return {
        "current_version_id": next((key for key, version in versions.items() if version["status"] == "active"), None),
        "latest_intake_id": last["id"] if last else None,
        "latest_job_id": job["id"] if job else None,
        "origin_type": _origin(known, held.get("first")),
        "latest_stage": _stage(known, last, job),
        "latest_outcome": job["outcome"] if job else NO_JOB,
        "latest_code": job["code"] if job else None,
        "archive_pinned": any(version["pinned"] for version in known),
        "last_trace_id": latest.get("trace_id"),
        "updated_at": max([version["changed_at"] for version in known] + ([latest["at"]] if latest else [])),
    }
