"""법령 판의 이름과 저장한 글을 읽는 규칙(APP · PIPE 공용). DB 도 바깥 호출도 없음.

`law_reference.doc_code` 는 `LAW-API-<번호>`: 번호는 개정돼도 바뀌지 않고, 법령은 `001872`, 행정규칙은 `ADM-21828`.
판 이름은 `<시행일>-<일련번호>`(글이 바뀐 앞날 판은 `.2`). 처음 배포한 팩의 옛 줄은 `LAW-API-<일련번호>-P01` 꼴이라 번호를 알 수 없음.
"""
import re
from datetime import date

DOC_CODE = "LAW-API-"
RULE = "ADM-"
LAW_ID = r"(?:[0-9]{6}|ADM-[1-9][0-9]{0,19})"  # DB CHECK(증분 20261225_03)와 같음
NUMBERED_SQL = f"^{DOC_CODE}{LAW_ID}$"  # 번호가 있는 줄의 `doc_code`(PostgreSQL · Python 같은 뜻)
OLD_PART = "-P[0-9]+$"  # 옛 줄의 끝: 법 하나를 여러 줄로 나눈 것이라 이 앞까지가 같은 법(PostgreSQL · Python 같은 뜻)
SOURCE = "법제처 국가법령정보센터"
REFERENCES = "references"  # 관계 종류: 사내 내규가 외부 법령의 조항을 참조(14차 회신 67줄)
_NAME = re.compile(r"([0-9]{8})-([0-9]+)(?:\.([0-9]+))?")
_HEADING = re.compile(r"(\S+)(?: \((.*)\))?", re.S)


def parse_name(name: str) -> tuple[date, int, int]:
    """판 이름 → (시행일, 일련번호, 몇 번째 글)."""
    day, serial, revision = _NAME.fullmatch(name).groups()
    return date.fromisoformat(day), int(serial), int(revision or 1)


def source_url(doc_code: str, law_version: str) -> str:
    """법제처의 그 판 화면. 일련번호 하나에 시행일이 여럿이라 법령은 시행일도 함께."""
    day, serial, _ = parse_name(law_version)
    if doc_code.startswith(DOC_CODE + RULE):
        return f"https://www.law.go.kr/admRulLsInfoP.do?admRulSeq={serial}"
    return f"https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq={serial}&efYd={day:%Y%m%d}"


def split_articles(markdown: str) -> list[tuple[str, str]]:
    """저장한 글 → (`### ` 뒤의 조문 이름, 조문 글). 장 제목은 뺌."""
    parts = re.split(r"^### ", re.sub(r"^## .*\n?", "", markdown, flags=re.M), flags=re.M)[1:]
    return [(head.strip(), text.strip()) for head, _, text in (part.partition("\n") for part in parts)]


def article_name(heading: str) -> tuple[str, str]:
    """조문 이름 → (번호, 제목): `제60조 (연차 유급휴가)` · `Ⅱ (정의)` · `본문`. 제목이 없으면 빈 글."""
    number, title = _HEADING.fullmatch(heading).groups()
    return number, title or ""
