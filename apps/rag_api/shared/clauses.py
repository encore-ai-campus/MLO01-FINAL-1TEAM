"""조항 이름: 조각의 경로(`section_path`)에서 조만 뽑기. 답변의 근거 이름표와 충돌 쌍의 조항이 같이 씀."""
import re

# 조각(` > `·` & ` 로 나뉨)마다 맨 앞 조만. 괄호 안 제목의 다른 법 조(제2조 (상법 제289조 …))는 잡지 않음
CLAUSE = re.compile(r"(?:^|> |& )(제\s*\d+\s*조(?:의\s*\d+)?)")


def clause_label(title: str, section_path: str) -> str:
    """`[문서명 제1조·제2조]`, 조가 없으면 `[문서명]`(qa 계획 3.4)."""
    clauses = CLAUSE.findall(section_path)
    return f"[{title} {'·'.join(clauses)}]" if clauses else f"[{title}]"


def compact(clause: str) -> str:
    """띄어쓰기만 다른 조를 같게: `제 3 조` → `제3조`."""
    return re.sub(r"\s+", "", clause)


def clauses_in(section_path: str) -> list[str]:
    return [compact(clause) for clause in CLAUSE.findall(section_path)]
