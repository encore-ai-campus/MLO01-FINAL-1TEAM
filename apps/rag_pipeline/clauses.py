"""편 · 장 · 절 · 조의 꼴과 겹친 제목을 쌓는 규칙. 법령 변환(`law/convert.py`)과 올린 문서의 변환(`convert/`)이 함께 씀."""
import re



def nested(opening: str, closing: str) -> str:
    """괄호 안의 글. 괄호가 한 겹 더 있는 것까지: 제3조(전자(세금)계산서)."""
    opened, closed = re.escape(opening), re.escape(closing)
    return rf"(?:[^{opened}{closed}]|[{opened}][^{opened}{closed}]*[{closed}])*"


LEVELS = "편장절관속항"
TITLE = nested("(", ")")
NUMBER = r"\d+(?:-\d+)?"
LEVEL = re.compile(rf"제{NUMBER}([편장절관])(?:의\d+)?(?=\s|<|$)")


def stacked(levels: dict[int, str], level: int, heading: str) -> dict[int, str]:
    """새 제목을 쌓은 것. 같은 수준과 그 아래의 제목은 끝남."""
    return {k: v for k, v in levels.items() if k < level} | {level: heading}


def path_of(levels: dict[int, str]) -> str:
    return " · ".join(levels.values())


def push_hash(text: str) -> str:
    """줄 첫머리의 `#` 이 제목으로 읽히지 않게 한 칸 밀어 둠."""
    return re.sub(r"^#", " #", text, flags=re.M)
