"""받은 그림이 정말 그 형식인지와 풀었을 때의 크기. 그림을 풀지 않고 머리만 봄."""
import struct

PNG, JPEG = "image/png", "image/jpeg"
MEDIA_TYPES = (PNG, JPEG)
# 작은 파일이 풀면 수 GB 가 되는 그림을 막음. 4K 화면 셋을 이은 것(2,490만)까지. 서버를 지키는 값이라 회사 설정이 아님
PIXELS_MAX = 25_000_000
SEGMENTS_MAX = 1_000  # 크기를 찾으며 살피는 구간의 수(채움 바이트 포함). 채움만 든 그림이 앱 전체를 멈추지 않게
_PNG_HEAD = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
_NOT_SIZE = (0xC4, 0xC8, 0xCC)  # SOF 자리(C0 ~ CF)에 있지만 크기가 아닌 것


class NotAnImage(ValueError):
    """글은 사람에게 보일 고정 문구."""


def _png_size(data: bytes) -> tuple[int, int] | None:
    return struct.unpack_from(">II", data, 16) if data.startswith(_PNG_HEAD) and len(data) >= 33 else None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """처음 나오는 SOF 의 (가로, 세로). 그 앞은 길이가 적힌 구간뿐이고, 아니거나 너무 많으면 None."""
    if not data.startswith(b"\xff\xd8"):
        return None
    at = 2
    for _ in range(SEGMENTS_MAX):
        if at + 9 > len(data) or data[at] != 0xFF:
            return None
        marker = data[at + 1]
        if marker == 0xFF:  # 채움
            at += 1
            continue
        if marker < 0xC0 or 0xD0 <= marker <= 0xDA:  # 크기보다 먼저 올 수 없는 것
            return None
        if 0xC0 <= marker <= 0xCF and marker not in _NOT_SIZE:
            height, width = struct.unpack_from(">HH", data, at + 5)
            return width, height
        at += 2 + max(2, struct.unpack_from(">H", data, at + 2)[0])
    return None


_SIZES = {PNG: _png_size, JPEG: _jpeg_size}


def check_image(data: bytes, media_type: str) -> None:
    size = _SIZES[media_type](data)
    if size is None or 0 in size:
        raise NotAnImage("본문이 Content-Type 에 적은 PNG · JPEG 그림이 아닙니다.")
    if size[0] * size[1] > PIXELS_MAX:
        raise NotAnImage(f"그림의 가로 × 세로가 너무 큽니다(상한 {PIXELS_MAX:,}화소).")
