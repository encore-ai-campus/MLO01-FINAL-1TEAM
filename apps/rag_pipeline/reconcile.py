"""일치 점검(재설계 v0.6 2.4): 원천 버킷의 현재 객체와 PG 적재 큐(`document_ingest_queue`)에 접수된 원본 목록을 양쪽으로 비교.

비교만 순수 함수로 둡니다. 버킷 목록 읽기(페이지 넘기기)와 큐 목록 읽기는 따로 두며, 목록의 출처가 달라도 같은 함수를 씁니다(계획 D).
직접 업로드를 막았으므로 평소에는 둘 다 비어야 하고, 나오면 경고합니다.
"""
from collections.abc import Iterable
from typing import NamedTuple


class RawObject(NamedTuple):
    """원천 버킷의 현재 객체(지운 표시가 아닌 가장 최근 판)."""
    key: str
    version_id: str | None  # 버전 관리를 끈 저장소면 None


class Registered(NamedTuple):
    """적재 큐에 접수된 원본 한 행. 지움 요청도 한 행(`is_deleted`)으로 쌓임."""
    key: str
    version_id: str | None
    is_deleted: bool = False


def diff_sources(objects: Iterable[RawObject], registered: Iterable[Registered]
                 ) -> tuple[list[RawObject], list[str]]:
    """(추가 요청, 지움 요청 키). `registered` 는 등록한 순서대로(키마다 마지막 행이 그 키의 지금 상태).
    - 추가: 버킷의 현재 판이 그 키의 마지막 행의 판과 다르거나 마지막 행이 지움(지운 뒤 다시 나타난 것도).
      예전에 등록했던 판으로 돌아간 경우도 추가: 예전 이력으로 건너뛰지 않고 PG 를 버킷에 다시 맞춤(백엔드 결정 2026-12-02, #66 리뷰.
      더 새 판이 지워졌을 때만 생기는 운영자 직접 조작이고, 16차 3절 #6 이 이런 조작을 대조가 다시 맞추게 정함)
    - 지움: 목록에서는 살아 있는데 버킷에서는 지워짐
    ponytail: 버전 관리를 끈 저장소(판 None)는 같은 키를 고쳐 올려도 찾지 못함. 운영 버킷은 버전 관리를 켬(재설계 v0.6 2.1 표)."""
    last = {row.key: row for row in registered}
    current = {o.key: o for o in objects}
    to_add = [o for key, o in sorted(current.items())
              if key not in last or last[key].is_deleted or last[key].version_id != o.version_id]
    to_retire = sorted(key for key, row in last.items() if not row.is_deleted and key not in current)
    return to_add, to_retire
