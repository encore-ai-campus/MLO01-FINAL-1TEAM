"""변환이 돌려주는 것: 글과 경고, 또는 실패 코드. 상한도 여기 둠."""
from dataclasses import dataclass, field

FORMATS = ("docx", "hwpx", "pdf")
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
    "TRACKED_CHANGES",  # 정리되지 않은 변경 내용
    "SCANNED",  # 글자가 없는 PDF
    "UNREADABLE_FONT",  # 글자를 알 수 없는 글꼴
    "EMPTY",  # 바꾸고 보니 글이 없음
    "FAILED",  # 위에 없는 까닭(변환기의 결함)
))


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


@dataclass(frozen=True)
class Converted:
    markdown: str
    warnings: tuple[str, ...]


@dataclass
class Notices:
    """경고 모음. `WARN:CONVERT_<이름>:<개수>`, 쪽을 알면 뒤에 `:p3,p7`."""
    counts: dict[str, int] = field(default_factory=dict)
    pages: dict[str, set[int]] = field(default_factory=dict)

    def add(self, name: str, count: int = 1, page: int | None = None) -> None:
        if count:
            self.counts[name] = self.counts.get(name, 0) + count
        if count and page is not None:
            self.pages.setdefault(name, set()).add(page)

    def codes(self) -> tuple[str, ...]:
        shown = {name: ",".join(f"p{n}" for n in sorted(self.pages.get(name, ()))) for name in self.counts}
        return tuple(f"WARN:CONVERT_{name}:{self.counts[name]}" + (f":{shown[name]}" if shown[name] else "") for name in sorted(self.counts))
