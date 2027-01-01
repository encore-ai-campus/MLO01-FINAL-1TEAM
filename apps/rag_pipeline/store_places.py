"""공간마다 저장소의 자리(주소)를 환경 변수에서 정하는 한 곳. `s3://<버킷>` 또는 `file:///<마운트한 폴더>`.

공간을 더하면 `PLACES` 에 한 줄과 `Config` 에 그 이름의 칸을 더함.
"""
import os
import re
from collections.abc import Mapping
from itertools import combinations
from typing import NamedTuple

S3_URL = re.compile(r"s3://[^/\s]+")
FILE_URL = re.compile(r"file:///[^\s%?#]+")  # 주소로 읽는 쪽(Flink)이 다르게 풀 글자는 받지 않음


class Place(NamedTuple):
    url: str  # 주소를 적는 환경 변수
    bucket: str | None  # 앞서 쓰던 이름. 값은 버킷 이름이고 `s3://<그 버킷>` 과 같은 뜻
    versioned: bool  # 한 이름에 판이 쌓이는 공간


PLACES = {
    "original": Place("ORIGINAL_STORE", "RAW_BUCKET", True),
    "archive": Place("CHUNK_ARCHIVE_STORE", "CHUNK_ARCHIVE_BUCKET", False),
    "law": Place("LAW_RAW_STORE", "LAW_RAW_BUCKET", False),
    "lineage": Place("LINEAGE_LAKE_URL", "LINEAGE_LAKE_BUCKET", False),
    "audit": Place("AUDIT_ARCHIVE_STORE", None, True),
    "training": Place("TRAINING_STORE", None, False),
    "swap": Place("MODEL_SWAP_STORE", None, False),
}


def _url(place: Place, values: Mapping[str, str | None]) -> str | None:
    url, bucket = values.get(place.url), values.get(place.bucket) if place.bucket else None
    if url and bucket:
        raise ValueError(f"{place.url} 와 {place.bucket} 은 하나만 적어야 합니다")
    url = f"s3://{bucket}" if bucket else url
    if url and not (S3_URL.fullmatch(url) or FILE_URL.fullmatch(url)):
        raise ValueError(f"{place.bucket if bucket else place.url}: s3://<버킷> 이나 file:///<폴더> 여야 합니다 ({url!r})")
    return url or None


def folder_of(url: str) -> str | None:
    """`file://` 이면 심볼릭 링크를 푼 폴더."""
    return os.path.realpath(url.removeprefix("file://")) if url.startswith("file://") else None


def _overlap(one: str, other: str) -> bool:
    a, b = folder_of(one), folder_of(other)
    if a is None or b is None:
        return one == other
    return os.path.commonpath((a, b)) in (a, b)


def store_urls(values: Mapping[str, str | None]) -> dict[str, str]:
    """공간 → 주소. 자리가 겹치면(같은 버킷, 한 폴더가 다른 폴더 안) 거절: 한 공간의 지우기나 목록이 다른 공간에 닿음."""
    urls = {space: url for space, place in PLACES.items() if (url := _url(place, values))}
    for (one, a), (other, b) in combinations(urls.items(), 2):
        if _overlap(a, b):
            names = " · ".join(" / ".join(filter(None, PLACES[space][:2])) for space in (one, other))
            raise ValueError(f"{names}: 자리가 겹칩니다. 공간마다 따로 두어야 합니다")
    return urls
