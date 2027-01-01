"""활성 팩과 부서 표시 이름(settings.md §4, 약속서 00 5절)."""
import json
from typing import NamedTuple

from rag_shared.packs import active_pack  # noqa: F401  다시 내보냄(서버 코드는 이 경로로 씀)


class QADepartments(NamedTuple):
    name_parts: dict[str, tuple[str, ...]]  # 부서 코드 → 이름 조각(질의가 지목한 부서 찾기, qa 계획 3.2)
    ojt_questions: dict[str, list[str]]     # 부서 코드 → OJT 추천 질문(근거 부족 응답)

    def suggests(self, dept_code: str | None, asked: str) -> bool:
        """그 부서 직원에게 보이는 추천 질문인지. `asked` 는 이어진 공백을 하나로 줄인 질문. 공백만 무시하고 글자 그대로 견줌."""
        return any(" ".join(shown.split()) == asked for shown in self.ojt_questions.get(dept_code or "", []))


def sanitize_questions(raw: object) -> tuple[str, ...]:
    """JSONB 질문 목록 읽기 방어 정제(OJT 보기 · QA suggested_questions · 공개 OJT 공용).

    문자열 목록만 수락하며 손상된 객체·혼합 배열은 빈 튜플로 처리합니다.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return ()
    if isinstance(raw, (list, tuple)) and all(isinstance(item, str) for item in raw):
        return tuple(raw)
    return ()


def _parse_labels(raw: object) -> dict[str, object]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def pack_label(raw_labels: object, pack: str) -> str | None:
    """활성 팩에서 보이는 이름표(`pack_labels_json[pack]`). 없거나 빈 글이면 None 이고 `default_name` 이 보임."""
    label = _parse_labels(raw_labels).get(pack)
    return label if isinstance(label, str) and label.strip() else None


async def load(conn, pack: str) -> tuple[dict[str, str], QADepartments]:
    """한 쿼리로 (부서 코드 → 표시 이름, qa 부서 정보). 표시 이름은 활성 팩 라벨(pack_labels_json[pack]), 없으면
    default_name(폐지 부서도 넣음). 이름 조각은 활성 팩 라벨과 default_name 을 `·` 로 나눈 것."""
    rows = await conn.fetch("SELECT dept_code, default_name, pack_labels_json::text AS labels, ojt_questions_json::text AS ojt"
                            " FROM department")
    names, parts, ojt = {}, {}, {}
    for r in rows:
        code = r["dept_code"]
        label = pack_label(r["labels"], pack)
        names[code] = label or r["default_name"]
        parts[code] = tuple(dict.fromkeys(p.strip() for name in (label, r["default_name"]) if name
                                          for p in name.split("·") if p.strip()))
        ojt[code] = list(sanitize_questions(r["ojt"]))
    return names, QADepartments(parts, ojt)


async def listing(pool, names: dict[str, str], active_only: bool) -> list[dict]:
    """부서 목록(03C 2절). 요청마다 읽음(10행). 표시 이름은 `names`(시작 때 읽은 활성 팩 라벨), 없으면 default_name.
    `active_only=false` 는 폐지된 부서도(관리 화면이 기존 계정의 폐지 부서 이름을 보일 때)."""
    rows = await pool.fetch("SELECT dept_code, default_name, layer_group, is_active FROM department"
                            " WHERE is_active OR NOT $1 ORDER BY dept_code", active_only)
    return [{"dept_code": r["dept_code"], "dept_name": names.get(r["dept_code"], r["default_name"]),
             "layer_group": r["layer_group"], "is_active": r["is_active"]} for r in rows]


async def active_codes(conn, codes: list[str]) -> set[str]:
    """`codes` 중 있고 폐지되지 않은 부서(가입·배정에 고를 수 있는 부서, 03C 2절)."""
    return {r["dept_code"] for r in await conn.fetch(
        "SELECT dept_code FROM department WHERE is_active AND dept_code = ANY($1::text[])", codes)}
