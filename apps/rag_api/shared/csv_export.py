"""CSV export shared by the admin audit-log and golden-candidate exports.

Rows are written to an unnamed temporary file while the DB transaction is open, so the caller can roll back
when the row limit is exceeded and only start the response after commit. The file is closed on every path:
a write failure, the end of the transfer, a failed transfer and a client disconnect.
"""
import csv
import io
import tempfile
from collections.abc import AsyncIterable, Sequence
from typing import BinaryIO

from fastapi.responses import StreamingResponse

MEDIA_TYPE = "text/csv; charset=utf-8"
CHUNK_BYTES = 64 * 1024
# Spreadsheets evaluate cells starting with these characters as formulas (OWASP CSV injection).
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class RowLimitExceeded(Exception):
    """More data rows than the configured limit; the caller rolls back and answers 422."""


def cell(value):
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return "" if value is None else value


async def _limited(rows: AsyncIterable[Sequence], max_rows: int):
    count = 0
    async for row in rows:
        count += 1
        if count > max_rows:
            raise RowLimitExceeded(max_rows)
        yield row


async def write_csv(header: Sequence[str], rows: AsyncIterable[Sequence], max_rows: int) -> BinaryIO:
    """Write a BOM-prefixed CSV and return it rewound; stop at the first row beyond ``max_rows``."""
    text = io.TextIOWrapper(tempfile.TemporaryFile(), encoding="utf-8-sig", newline="")
    try:
        writer = csv.writer(text)
        writer.writerow(header)
        async for row in _limited(rows, max_rows):
            writer.writerow([cell(value) for value in row])
        text.flush()
        file = text.detach()
    except BaseException:
        text.close()
        raise
    file.seek(0)
    return file


class CsvResponse(StreamingResponse):
    """Stream a file from ``write_csv`` and close it however the transfer ends."""

    def __init__(self, file: BinaryIO, filename: str):
        # filename is ASCII by construction (fixed words and dates).
        super().__init__(iter(lambda: file.read(CHUNK_BYTES), b""), media_type=MEDIA_TYPE,
                         headers={"Content-Disposition": f'attachment; filename="{filename}"'})
        self.file = file

    async def __call__(self, scope, receive, send) -> None:
        # A failed first send skips both the body iterator and background tasks, so close here.
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()
