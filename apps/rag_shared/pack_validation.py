"""Shared file checks for development seed and add-only pack installation."""
from collections import defaultdict
from operator import itemgetter

from rag_shared.embedding import embed_text


def law_header(lc: dict, title: str) -> tuple[str, str]:
    """법령 조각 파일 `embed_text` 의 머리 `[제목 | 장 아이디 장 이름 | 경로]` 에서 장(정제 스크립트가 정한 값)을 꺼냄.
    제목·경로는 알므로 그 사이만 잘라 읽음(제목·경로에 ` | ` 가 있어도 됨)."""
    head = f"[{title} | "
    tail = f" | {lc['section_path']}]\n{lc['content']}"
    text = lc["embed_text"]
    if not (text.startswith(head) and text.endswith(tail)):
        raise ValueError(f"{lc['law_chunk_id']}: embed_text 머리가 [제목 | 장 | 경로] 모양이 아님")
    chapter_id, _, chapter_name = text[len(head):len(text) - len(tail)].partition(" ")
    return chapter_id, chapter_name


def unique_index(rows, key, label: str) -> dict:
    index = {}
    for row in rows:
        value = key(row)
        if value in index:
            raise ValueError(f"중복 {label}: {value}")
        index[value] = row
    return index


def check_chunk_positions(rows: list[dict], label: str) -> None:
    positions = {int(str(row["chunk_index"])) for row in rows}
    if positions != set(range(1, len(rows) + 1)):
        raise ValueError(f"{label}: chunk_index 중복 또는 누락")


def group_chunks(rows, versions, *, id_key: str, version_key: str, owner_key: str, version_label: str) -> dict[str, list[dict]]:
    unique_index(rows, itemgetter(id_key), id_key)
    groups = defaultdict(list)
    for chunk in rows:
        vid = chunk[version_key]
        v = versions.get(vid)
        if v is None:
            raise ValueError(f"{chunk[id_key]}: 없는 판 참조 {vid}")
        if chunk[owner_key] != v[owner_key] or chunk.get(version_label, v[version_label]) != v[version_label]:
            raise ValueError(f"{chunk[id_key]}: 판과 문서 식별자가 다름")
        groups[vid].append(chunk)
    for vid, group in groups.items():
        check_chunk_positions(group, vid)
    return groups


def check_stored_body(content, label: str) -> None:
    if not isinstance(content, str):
        raise ValueError(f"{label}: 본문 문자열이 필요합니다")
    if "\x00" in content:
        raise ValueError(f"{label}: 본문에 NUL 문자가 있습니다")


def checked_embed_text(chunk: dict, title: str, chapter_id: str | None, chapter_name: str | None, key: str) -> str:
    section, content = chunk["section_path"], chunk["content"]
    check_stored_body(content, f"{chunk[key]} content")
    if not (isinstance(title, str) and isinstance(section, str) and content.strip()):
        raise ValueError(f"{chunk[key]}: 청크 제목·절 경로는 문자열이고 본문 문자열은 비어 있으면 안 됩니다")
    text = embed_text(title, chapter_id, chapter_name, section, content)
    if text != chunk["embed_text"] or text.endswith("\n"):
        raise ValueError(f"{chunk[key]}: 만든 입력이 파일 embed_text 와 다름 또는 끝 줄바꿈이 남음")
    return text
