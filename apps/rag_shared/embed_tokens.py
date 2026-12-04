"""임베딩 입력 토큰 수 세기 (경계 계약 3.4).

임베딩 모델과 같은 토크나이저(`tokenizer.json`)로 셉니다. 추정값으로 대신하지 않습니다(환경마다 조각이 달라짐).
파일은 모델 파일이라 저장소에 두지 않고 `EMBED_TOKENIZER_PATH` 에서 읽습니다. 문서 조각을 임베딩하는 쪽(파이프라인·시드)만 씁니다.
"""
import hashlib
from pathlib import Path

from tokenizers import Encoding, Tokenizer

# KURE-v3 revision 5b0494e801cd5cc21234012df1b83cfdb42b2065 의 tokenizer.json 의 SHA-256(경계 계약 3.4). 모델을 바꿀 때(3.5) 설정 `EMBED_TOKENIZER_SHA256` 과 함께 바꿈
KURE_V3_TOKENIZER_SHA256 = "bed0c218bf2a85500014ecadb69d0f83c94b30526235f4bf2cac6d5c40bb5ced"
EMBED_MAX_TOKENS = 1024  # 실제 passage 입력의 기본 상한(3.4)
PASSAGE_PREFIX = "passage: "  # 임베딩 함수가 문서 조각에 붙이는 접두어(3.2). 셀 때도 같이 셈


def load_tokenizer(path: str | Path) -> Tokenizer:
    """경로가 비었거나 파일이 없으면 FileNotFoundError. 자르기·채우기는 끔(잘라서 세면 넘는 조각을 못 찾음)."""
    if not path or not Path(path).is_file():
        raise FileNotFoundError(f"EMBED_TOKENIZER_PATH: 토크나이저 파일이 없습니다 ({path!r})")
    tok = Tokenizer.from_file(str(path))
    tok.no_truncation()
    tok.no_padding()
    return tok


def load_verified_tokenizer(path: str | Path, expected_sha256: str) -> Tokenizer:
    """파일 바이트의 SHA-256 을 먼저 기대값과 견주고, 맞을 때만 토크나이저로 해석함(계약 3.4: 다른 모델의 토크나이저로 세면 상한과 확인이 함께 틀림).
    두 앱이 시작할 때 같은 이 함수를 씀. 멈추는 경우와 오류(모두 설정 이름이 글에 들어감):
    없는 파일·빈 경로 `FileNotFoundError`(EMBED_TOKENIZER_PATH), 읽을 수 없음·빈 파일·해석 실패 `ValueError`(EMBED_TOKENIZER_PATH),
    해시 다름 `ValueError`(EMBED_TOKENIZER_SHA256). 오류 글에는 경로·파일 내용·해석기 메시지를 넣지 않고 해시는 앞 8자만."""
    if not path or not Path(path).is_file():
        raise FileNotFoundError("EMBED_TOKENIZER_PATH: 토크나이저 파일이 없습니다")
    # 오류는 except 블록 밖에서 던짐: 블록 안에서 던지면 `from None` 으로 출력은 가려도 `__context__` 에 원인 예외(경로 포함)가 남음
    data, read_error = None, ""
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        read_error = type(e).__name__
    if data is None:
        raise ValueError(f"EMBED_TOKENIZER_PATH: 토크나이저 파일을 읽을 수 없습니다 ({read_error})")
    if not data:
        raise ValueError("EMBED_TOKENIZER_PATH: 토크나이저 파일이 비어 있습니다")
    expected = expected_sha256.strip().lower()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise ValueError(f"EMBED_TOKENIZER_SHA256: 토크나이저 파일의 SHA-256 이 기대값과 다릅니다 (기대 {expected[:8]}…, 실제 {actual[:8]}…)")
    tok = None
    try:
        tok = Tokenizer.from_buffer(data)
    except Exception:  # 해석기 메시지에 파일 내용이 들 수 있어 넣지 않음(여기서 던지지 않음, 위 주석)
        pass
    if tok is None:
        raise ValueError("EMBED_TOKENIZER_PATH: 토크나이저 파일을 해석할 수 없습니다")
    tok.no_truncation()
    tok.no_padding()
    return tok


def encode_passage(tok: Tokenizer, embed_text: str) -> Encoding:
    return tok.encode(PASSAGE_PREFIX + embed_text.rstrip("\n"))


def count_embed_tokens(tok: Tokenizer, embed_text: str) -> int:
    """`passage: ` + 글을 토크나이저 기본값으로 센 수(규격과 같은 셈). 특수 토큰은 토크나이저 후처리가 붙이는 만큼만 들어가는데
    KURE-v3 tokenizer.json 은 붙이지 않음. 실행기가 붙일 수 있는 시작·끝 토큰은 쪼개기 예산의 여유 2 토큰이 덮음(5.3).
    끝 줄바꿈은 서버 입력에 없으므로 뗌."""
    return len(encode_passage(tok, embed_text).ids)


def count_body_tokens(tok: Tokenizer, text: str) -> int:
    """글만의 토큰 수(특수 토큰 없음). 쪼개기의 본문 예산 판정(5.3)."""
    return len(tok.encode(text, add_special_tokens=False).ids)
