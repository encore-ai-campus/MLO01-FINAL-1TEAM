"""환경 변수(`Config`)로 공간마다 저장소를 골라 만드는 한 곳."""
from rag_pipeline.config import S3_ATTEMPTS, Config
from rag_pipeline.storage.archive import ArchiveStore
from rag_pipeline.storage.law_raw import LawRawStore
from rag_pipeline.storage.lineage_lake import LineageLake
from rag_pipeline.storage.original import OriginalStore
from rag_pipeline.storage.ports import Storage
from rag_pipeline.storage.s3 import open_bucket


def open_storage(cfg: Config, url: str, *, max_attempts: int = S3_ATTEMPTS) -> Storage:
    """`s3://<버킷>`. 저장소 종류를 더하면 주소의 앞자리 하나를 여기에 더함."""
    scheme, _, place = url.partition("://")
    if scheme == "s3" and place and "/" not in place:
        return open_bucket(cfg, place, max_attempts=max_attempts)
    raise ValueError(f"저장소 주소가 아님: {url!r}. s3://<버킷> 이어야 합니다")


def build_original_store(cfg: Config, *, max_attempts: int = S3_ATTEMPTS) -> OriginalStore:
    return OriginalStore(open_storage(cfg, f"s3://{cfg.raw_bucket}", max_attempts=max_attempts))


def build_archive_store(cfg: Config) -> ArchiveStore | None:
    if not cfg.chunk_archive_bucket:
        return None
    return ArchiveStore(open_storage(cfg, f"s3://{cfg.chunk_archive_bucket}", max_attempts=1))


def build_law_raw_store(cfg: Config, bucket: str) -> LawRawStore:
    return LawRawStore(open_storage(cfg, f"s3://{bucket}"))


def build_lineage_lake(cfg: Config, bucket: str) -> LineageLake:
    return LineageLake(open_storage(cfg, f"s3://{bucket}"))
