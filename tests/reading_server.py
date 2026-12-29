"""흉내 글자 읽기 서버(PaddleX 의 모양, `rag_shared/text_reading/wire.py`)와 지어낸 그림. 실제 프로그램은 없음."""
import base64
import json
import os
import shutil
import ssl
import struct
import subprocess
import threading
import time
import zlib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def png(width: int = 4, height: int = 4, body: bytes = b"") -> bytes:
    """`body` 는 압축하지 않은 셈으로 넣는 그림 내용(크기만 채움)."""
    def part(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + part(b"IDAT", body) + part(b"IEND", b"")


def jpeg(width: int = 4, height: int = 4, sof: int = 0xC0, before: bytes = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00") -> bytes:
    return b"\xff\xd8" + before + struct.pack(">BBHBHHB", 0xFF, sof, 11, 8, height, width, 1) + b"\x01\x11\x00\xff\xda\x00\x02\xff\xd9"


class ReadingServer:
    def __init__(self, url: str) -> None:
        self.url = url
        self.received: list[tuple[str, dict]] = []  # (경로, 본문)
        self.status, self.headers, self.drip_s = 200, {}, 0.0  # `drip_s`: 답을 한 글자씩 보내는 사이
        self.arrived, self.go = threading.Event(), threading.Event()
        self.go.set()
        self.fails_on = lambda picture: False  # 이 그림에는 500
        self.says()

    @property
    def pictures(self) -> list[bytes]:
        return [base64.b64decode(body["file"]) for _, body in self.received]

    def says(self, *lines: str, top: int = 10) -> None:
        """한 줄에 조각 하나. `top` 은 첫 줄의 위(화소)."""
        corners = [[[10, at], [200, at], [200, at + 20], [10, at + 20]] for at in range(top, 40 * len(lines) + top, 40)]
        self.finds(lines, corners)

    def finds(self, texts, corners) -> None:
        page = {"rec_texts": texts, "rec_scores": [0.9] * len(texts), "rec_polys": corners}
        self.answer = json.dumps({"errorCode": 0, "result": {"ocrResults": [{"prunedResult": page}]}}, ensure_ascii=False).encode()


def _handler(server: ReadingServer):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            """상태 주소(`/health`). 모델에 간 요청이 아니라 `received` 에 적지 않음."""
            self.send_response(200 if server.go.is_set() else 503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            server.received.append((self.path, json.loads(body)))
            server.arrived.set()
            server.go.wait(20)
            self.send_response(500 if server.fails_on(server.pictures[-1]) else server.status)
            for name, value in {**server.headers, "Content-Length": str(len(server.answer))}.items():
                self.send_header(name, value)
            self.end_headers()
            for part in ([server.answer] if not server.drip_s else [server.answer[i:i + 1] for i in range(len(server.answer))]):
                self.wfile.write(part)
                time.sleep(server.drip_s)

        def log_message(self, *args):
            pass
    return Handler


@contextmanager
def reading_server(cert=None):
    """`cert` 는 (인증서, 열쇠) 파일. 없으면 http."""
    http = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*cert)
        http.socket = context.wrap_socket(http.socket, server_side=True)
    http.handle_error = lambda *args: None  # 상대가 먼저 끊은 연결
    server = ReadingServer(f"{'https' if cert else 'http'}://{'localhost' if cert else '127.0.0.1'}:{http.server_port}")
    http.RequestHandlerClass = _handler(server)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.go.set()
        http.shutdown()
        http.server_close()


def needs(command: str) -> None:
    """그 명령이 없으면 까닭을 대고 건너뜀. CI 에서는 조용히 빠지지 않게 실패."""
    if shutil.which(command):
        return
    if os.environ.get("CI", "").strip().lower() in ("1", "true", "yes"):
        pytest.fail(f"CI 인데 {command} 명령이 없음")
    pytest.skip(f"{command} 명령이 없음")


def certificate(folder, name: str, host: str = "localhost") -> tuple[str, str]:
    """스스로 서명한 `host` 의 인증서(제 CA 이기도 함)."""
    needs("openssl")
    cert, key = str(folder / f"{name}.pem"), str(folder / f"{name}.key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={host}",
                    "-addext", f"subjectAltName=DNS:{host}", "-keyout", key, "-out", cert], check=True, capture_output=True)
    return cert, key
