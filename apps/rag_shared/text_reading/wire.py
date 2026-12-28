"""글자 읽기 서버(PaddleX)와 주고받는 모양. 모델을 바꿔 끼우는 자리이고, 환경 변수 `TEXT_READING_API` 가 `APIS` 의 이름으로 고름.

그림은 늘 본문에 넣어 보냄: 서버는 `file` 에 주소를 적으면 그 주소로 가지러 감. 답에 그림이 들어 있어도 읽지 않음.
"""
import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from rag_shared.text_reading import Block, Cell, Table, Text
from rag_shared.text_reading.html_table import cells_of
from rag_shared.text_reading.pieces import blocks_of

IMAGE = 1  # `fileType`: 그림(0 은 PDF)
TAG = re.compile(r"</?[a-zA-Z][^>]*>")


def _ocr(result: dict[str, Any]) -> list[Block]:
    """PP-OCRv5: 글 조각과 네 귀의 자리가 같은 차례로."""
    [page] = result["ocrResults"]
    found = page["prunedResult"]
    return blocks_of(zip(found["rec_texts"], found["rec_polys"], strict=True))


def _layout(result: dict[str, Any]) -> list[Block]:
    """PaddleOCR-VL: 읽는 차례의 블록마다 종류와 내용."""
    [page] = result["layoutParsingResults"]
    return [block for found in page["prunedResult"]["parsing_res_list"] for block in _parts(found)]


def _parts(found: dict[str, Any]) -> list[Block]:
    label, content, cells = found["block_label"], found["block_content"], ()
    if label == "table":  # 표의 모양을 찾지 못하면 HTML 이 아니라 읽은 글 그대로 옴
        cells, content = cells_of(content), TAG.sub("", content)
    elif label == "chart":  # HTML 이 아니라 `|` 로 나눈 줄
        rows = [line.split("|") for line in content.splitlines() if line.strip()]
        cells = tuple(Cell(row, column, 1, 1, text.strip()) for row, texts in enumerate(rows) for column, text in enumerate(texts))
    if cells:
        return [Table(cells, chart=label == "chart")]
    left, top, right, bottom = map(float, found["block_bbox"])
    return [Text(line, "paragraph", (left, top, right, bottom)) for line in content.splitlines() if line.strip()]


@dataclass(frozen=True)
class Api:
    path: str
    blocks: Callable[[dict[str, Any]], list[Block]]
    options: dict[str, bool] = field(default_factory=dict)


APIS = {
    "ocr": Api("/ocr", _ocr),
    # 그래프와 도장은 켜야 글로 옴. 잘라 낸 그림은 기본으로 돌려주므로 끔
    "layout": Api("/layout-parsing", _layout, {"useChartRecognition": True, "useSealRecognition": True, "returnMarkdownImages": False}),
}


def request(api: Api, image: bytes) -> dict[str, Any]:
    """`httpx` 의 요청 인자."""
    return {"url": api.path, "json": {"file": base64.b64encode(image).decode(), "fileType": IMAGE, "visualize": False, **api.options}}


def blocks(api: Api, answer: bytes) -> list[Block]:
    """약속한 모양이 아니면 예외(글이 들어 있을 수 있어 `client.py` 가 코드로 바꿈)."""
    return api.blocks(json.loads(answer)["result"])
