"""글자 읽기 서버와 주고받는 모양. 읽는 프로그램을 정하면 이 파일만 바꿈.

아직 정하지 않아 어느 프로그램의 모양도 아님: 그림을 본문 그대로 보내고 `{"lines": ["…"]}` 를 받음(시험의 흉내 서버).
답에 그림이 들어 있어도 읽지 않음.
"""
import json

PATH = "/read"


def request(image: bytes, media_type: str) -> dict:
    """`httpx` 의 요청 인자."""
    return {"url": PATH, "content": image, "headers": {"Content-Type": media_type}}


def lines(answer: bytes) -> list[str]:
    """약속한 모양이 아니면 예외(글이 들어 있을 수 있어 `client.py` 가 코드로 바꿈)."""
    found = json.loads(answer)["lines"]
    if not isinstance(found, list) or not all(isinstance(line, str) for line in found):
        raise TypeError("lines")
    return found
