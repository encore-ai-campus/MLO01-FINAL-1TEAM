"""스트리밍 이미지 안에서 돎: 레이크의 Parquet 을 읽어 한 줄씩 JSON 으로."""
import json
import os

import pyarrow.dataset as ds
from pyarrow.fs import FileSelector, LocalFileSystem, S3FileSystem

kind, _, place = os.environ["LINEAGE_LAKE_URL"].partition("://")
lake = f"{place}/events"
store = LocalFileSystem() if kind == "file" else S3FileSystem(
    access_key=os.environ["LINEAGE_S3_ACCESS_KEY"], secret_key=os.environ["LINEAGE_S3_SECRET_KEY"],
    endpoint_override=os.environ["S3_ENDPOINT_URL"], region="us-east-1", allow_bucket_creation=False)
# 점 · 밑줄로 시작하는 것은 아직 다 쓰지 않은 파일
files = [f.path for f in store.get_file_info(FileSelector(lake, recursive=True, allow_not_found=True))
         if f.is_file and not f.base_name.startswith((".", "_"))]
if files:
    parts = ds.partitioning(flavor="hive", schema=None)
    for row in ds.dataset(files, filesystem=store, format="parquet", partitioning=parts, partition_base_dir=lake).to_table().to_pylist():
        print(json.dumps(row, default=str, ensure_ascii=False))
