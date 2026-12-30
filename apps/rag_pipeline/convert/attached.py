"""`[별표 1] 여비 지급표` · `<별지 제2호 서식>` 처럼 별표와 별지가 시작하는 줄. 본문 속의 "별표 1에 따른"은 제목이 아님.

나누지 않으면 별표의 글이 바로 앞 조문(대개 부칙의 마지막 조)의 것으로 인용됩니다.
"""
import re

MAX_NAME = 60
MAX_PLAIN_LINE = 40  # 괄호 없이 쓴 꼴은 짧을 때만
_NUMBER = r"(?:제\s*)?\d+(?:\s*-\s*\d+)?(?:\s*의\s*\d+)?(?:\s*호(?:\s*의\s*\d+)?)?"
_START = re.compile(rf"(?P<open>[\[<【〔〈(＜]\s*)?(?P<name>별\s*[표지](?:\s*서\s*식)?(?:\s*(?P<number>{_NUMBER}))?(?:\s*서\s*식)?)\s*(?P<close>[\]>】〕〉)＞])?")
# 닫는 괄호 바로 뒤가 이 꼴이면 별표를 가리키는 문장
_CITED = re.compile(r"(?:의|에|을|를|은|는|이|가|과|와|로|으로|및|또는|내지|부터|까지|참조|중)(?=[\s\[<]|$)|[과와]\s*같|에\s*(?:의|따)|[,，·ㆍ、~]")
_NOTES = re.compile(r"(?:\s*(?:[<＜〈][^>＞〉]*[>＞〉]|[(\[]\s*(?:개정|신설|삭제|전문개정)[^)\]]*[)\]]))*")
_SENTENCE = re.compile(r".*다$|.+[.。]$")
_PLAIN = re.compile(r"$|[.(<]|\s+(?!.*(?:을|를|은|는|에|에게|에서)$)")  # 괄호가 없으면 이름과 띄어 썼고 문장이 끊긴 것이 아니어야


def find_attached(line: str) -> tuple[str, str] | None:
    """(제목, 본문으로 내릴 글). `<개정 …>` 은 본문으로, `(제6조 관련)` 과 이름은 제목에. 괄호와 빈칸 말고는 버리지 않음."""
    line = " ".join(line.split())
    found = _START.match(line)
    if not found or bool(found["open"]) != bool(found["close"]):
        return None
    rest = line[found.end():]
    if not found["open"] and not _stands_alone(found, line):
        return None
    if _CITED.match(rest.strip()):
        return None
    note = _NOTES.match(rest)[0]
    name = rest[len(note):].strip()
    if len(name) > MAX_NAME or _SENTENCE.match(name):
        return None
    if note.strip() and name:  # 글의 차례를 지키려고 이름도 본문에
        return found["name"], f"{note.strip()} {name}"
    return found["name"] + ("" if name in ("", ".") else " ") + name, note.strip()


def names_only(line: str) -> bool:
    """`[별지 제1호 서식] <개정 2018. 1. 18.>` 처럼 이름과 번호와 고친 날뿐인 줄."""
    line = " ".join(line.split())
    found = _START.match(line)
    return bool(found and _NOTES.fullmatch(line, found.end()))


def _stands_alone(found: re.Match, line: str) -> bool:
    """괄호가 없는 꼴: 번호나 `(제6조 관련)` 이 있고 짧은 줄."""
    named = found["number"] or re.match(r"\(.*관\s*련.*\)", line[found.end():].strip())
    short = len(line) <= MAX_PLAIN_LINE and _PLAIN.match(line[len(found["name"]):])
    return bool(named and short)
