"""변환이 돌려주는 것: 글과 경고, 또는 실패 코드. 상한도 여기 둠."""
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

from rag_shared.salary import SALARY_NOTICES
from rag_shared.upload_formats import CONVERTED as FORMATS  # noqa: F401

MAX_XML_BYTES = 50 << 20  # 읽는 XML 의 합. 회사 정책이 아니라 서버를 지키는 값
OUT_OF_MEMORY = 77  # 변환 프로세스가 메모리가 모자라 끝날 때의 끝 코드
MAX_MARKDOWN_CHARS = 5_000_000  # 합친 칸을 되풀이해 글이 불어나는 것까지 막음

FAILURES = frozenset(f"DATA:CONVERT_{name}" for name in (
    "FORMAT_MISMATCH",  # 고른 형식의 파일이 아님(확장자만 바꿈 · 옛 .doc/.hwp)
    "ENCRYPTED",  # 암호나 문서 보안(DRM)이 걸림
    "BROKEN",  # 깨졌거나 약속한 모양이 아님
    "UNSAFE_XML",  # XML 에 DOCTYPE 이 있음
    "TOO_LARGE",  # 푼 XML · 파일 수 · 메모리 · 바뀐 글이 상한을 넘음
    "TOO_MANY_PAGES",
    "TIMEOUT",
    "TEXT_LOST",  # 설명 안 된 빠짐
    "COPY_FORBIDDEN",  # PDF 의 복사 제한 설정이나 머리글 · 바닥글의 `복사 금지`
    "TRACKED_CHANGES",  # 정리되지 않은 변경 내용
    "SCANNED",  # 글자가 없는 PDF
    "SCAN_TOO_MANY_PAGES",  # 스캔한 쪽의 수가 회사 설정 `scan.max_pages` 를 넘음
    "SCAN_TIMEOUT",  # 그림을 읽는 시간이 `scan.timeout_seconds` 를 넘음
    "UNREADABLE_FONT",  # 글자를 알 수 없는 글꼴
    "EMPTY",  # 바꾸고 보니 글이 없음
    "FAILED",  # 위에 없는 까닭(변환기의 결함)
))

NOTICES = frozenset((
    "BULLET",  # PDF 줄 맨 앞의 알 수 없는 글자를 `-` 로 바꿈
    "CHART_READ",  # 그래프에서 읽은 값
    "CHART", "EMBEDDED", "IMAGE", "SMARTART",  # 글로 바꾸지 못해 [그림] 만 남김. EMBEDDED 는 끼운 파일 · 하위 문서 · 동영상
    "COMMENT", "HEADER_FOOTER", "HIDDEN", "PLACEHOLDER", "UNUSED_NOTE",  # 뺀 글: 메모, 머리글 · 바닥글, 숨긴 글, 빈 양식 칸의 안내, 본문이 가리키지 않는 각주
    "FILLED_FIELD",  # PDF 의 양식 칸 · 메모 상자에 쓴 글이 있음. 본문에 없음
    "FORMULA", "RUBY", "WORD_ART", "SYMBOL", "NUMBER_SHAPE", "OVERLAP",  # 모양이 달라짐: 수식, 윗주, 꾸민 글, 기호 글꼴, 모르는 번호 모양, 겹쳐 쓴 글자
    "HEADING_IN_TABLE",  # 표 칸의 조문을 나누지 않음
    "MARGIN_LINE",  # PDF 에서 되풀이되는 머리글 · 쪽 번호를 뺌
    "MAYBE_TABLE",  # 그림에서 떨어진 조각으로 읽은 줄, 또는 그 자리로 세운 표. 칸이 틀릴 수 있음
    "OCR_LAYER",  # 스캔한 그림 위에 글자를 입힌 쪽. 글자가 틀릴 수 있음
    "PII_ACCOUNT_NUMBER", "PII_CARD_NUMBER", "PII_DRIVER_LICENSE_NUMBER",  # 걸린 번호(document_pii.py). 쪽이 있으면 그림에서 잘못 읽어 찾지 못한 것(scans.py)
    "PII_PASSPORT_NUMBER", "PII_PHONE_NUMBER", "PII_RESIDENT_REGISTRATION_NUMBER",
    "ROTATED",  # 옆으로 돌린 글자를 뺌
    "SCANNED_PAGE",  # 그림에서 글자를 읽은 쪽. 글자가 틀릴 수 있음
    "STAMP",  # 그림에서 읽은 쪽에 붉은 도장이 있음. 겹친 글이 빠졌을 수 있음
    "TEXT_BESIDE_TABLE",  # 표의 높이에 있지만 표에 들지 못한 글
    "TOC",  # 차례로 보고 뺀 줄
    "TWO_COLUMNS",  # 두 단으로 보임. 줄이 섞였을 수 있음
    "UNREADABLE",  # 무슨 글자인지 알 수 없는 글자
    "UNREAD_PAGE",  # 글자를 읽지 못한 쪽
    "UNUSED_HEADING",  # 조문 제목으로 시작하지만 제목으로 쓰지 못한 줄
))
DEPT_OWNER_DIFF, CHANGED_SINCE_IMPORT = "WARN:DEPT_OWNER_DIFF", "WARN:CHANGED_SINCE_IMPORT"
IMPORT_NOTICES = (DEPT_OWNER_DIFF, CHANGED_SINCE_IMPORT)  # 이관한 문서의 새 판이 검수로 간 까닭: 다시 분류한 부서가 다름, 사람이 부서 · 등급을 바꿨거나 판을 되돌림
NOTICE = re.compile(rf"WARN:(?:CONVERT_(?:{'|'.join(sorted(NOTICES))}):[1-9][0-9]*(?::p[0-9]+(?:-[0-9]+)?(?:,p[0-9]+(?:-[0-9]+)?)*)?|(?:{'|'.join(SALARY_NOTICES)}):[1-9][0-9]*)|{'|'.join(IMPORT_NOTICES)}")  # 판에 남기는 경고 하나의 꼴. DB CHECK(20261231_09)와 같음
_FROM_PICTURE = {"WARN:CONVERT_SCANNED_PAGE", "WARN:CONVERT_OCR_LAYER"}


def is_from_picture(warnings: Iterable[str]) -> bool:
    """그림에서 읽은 글자가 든 판인지(우리가 읽었거나, 스캔한 프로그램이 입힘). 금액이 틀릴 수 있어 늘 사람이 본 뒤에 게시하고, 회사가 끌 수 없음."""
    return not _FROM_PICTURE.isdisjoint(":".join(warning.split(":")[:2]) for warning in warnings)


class ConvertError(Exception):
    """`code` 말고는 아무것도 담지 않음. 문서의 글이 예외를 타고 나가지 않게."""

    def __init__(self, name: str):
        self.code = f"DATA:CONVERT_{name}"
        super().__init__(self.code)


@dataclass(frozen=True)
class Limits:
    max_pages: int
    timeout_seconds: int
    max_xml_bytes: int = MAX_XML_BYTES
    memory_bytes: int | None = None  # Linux 에서만 들음
    copy_ban: Sequence[str] | None = None  # 복사를 막아 둔 문서면 멈춤. 머리글 · 바닥글에서 찾는 말이고, 비면 PDF 의 설정만 봄. None 은 이미 받은 원본을 다시 읽을 때


@dataclass(frozen=True)
class Converted:
    markdown: str
    warnings: tuple[str, ...]
    left_out: str = ""  # 뺀 글(머리글 · 바닥글 · 메모 · 숨긴 글). 저장하지 않고, 이관이 비밀 표시를 찾을 때만 봄
    is_unread: bool = False  # 머리글 · 바닥글이나 쪽이 그림이라 무슨 글인지 모름


@dataclass
class Notices:
    """경고 모음. `WARN:CONVERT_<이름>:<개수>`, 쪽을 알면 뒤에 `:p3,p5-7`."""
    counts: dict[str, int] = field(default_factory=dict)
    pages: dict[str, set[int]] = field(default_factory=dict)
    left_out: list[str] = field(default_factory=list)
    margins: list[str] = field(default_factory=list)  # 그 가운데 머리글 · 바닥글
    is_unread: bool = False

    def leave_out(self, name: str, texts: Sequence[str]) -> None:
        """뺀 글 한 덩어리. 글이 빈 조각은 그림."""
        self.add(name)
        self.left_out.append("".join(texts))
        if name == "HEADER_FOOTER":
            self.margins.append("".join(texts))
            self.is_unread |= not all(texts)

    def add(self, name: str, count: int = 1, page: int | None = None) -> None:
        if count:
            self.counts[name] = self.counts.get(name, 0) + count
        if count and page is not None:
            self.pages.setdefault(name, set()).add(page)

    def codes(self) -> tuple[str, ...]:
        shown = {name: ":" + ",".join(_ranges(pages)) for name, pages in self.pages.items()}
        return tuple(f"WARN:CONVERT_{name}:{self.counts[name]}{shown.get(name, '')}" for name in sorted(self.counts))


def _ranges(pages: Iterable[int]) -> Iterator[str]:
    """이어진 쪽은 하나로: 1, 2, 3, 7 → `p1-3`, `p7`."""
    left = set(pages)
    for start in sorted(page for page in left if page - 1 not in left):
        end = start
        while end + 1 in left:
            end += 1
        yield f"p{start}" if end == start else f"p{start}-{end}"
