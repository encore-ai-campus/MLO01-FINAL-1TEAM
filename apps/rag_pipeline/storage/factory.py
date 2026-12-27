"""환경 변수(`Config`)로 공간마다 저장소를 골라 만드는 한 곳."""
from rag_pipeline.config import S3_ATTEMPTS, Config
from rag_pipeline.storage.archive import ArchiveStore
from rag_pipeline.storage.audit_archive import AuditArchive
from rag_pipeline.storage.law_raw import LawRawStore
from rag_pipeline.storage.lineage_lake import LineageLake
from rag_pipeline.storage.original import OriginalStore
from rag_pipeline.storage.ports import Storage, can_delete_own
from rag_pipeline.storage.s3 import open_bucket
from rag_pipeline.storage.training import TrainingStore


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


def build_training_store(cfg: Config) -> TrainingStore:
    if not cfg.training_store:
        raise ValueError("학습 자료를 둘 자리 TRAINING_STORE 가 없습니다")
    return TrainingStore(open_storage(cfg, cfg.training_store))


def build_audit_archive(cfg: Config) -> AuditArchive:
    """3년 동안 고치거나 지울 수 없는 저장소만 받음: 누구도 풀 수 없는 잠금이 켜진 버킷, 아니면 이 계정이 쓴 것을 지우지 못하는 곳."""
    if not cfg.audit_archive_store:
        raise ValueError("옮길 분기가 있는데 AUDIT_ARCHIVE_STORE 가 없습니다")
    storage = open_storage(cfg, cfg.audit_archive_store)
    try:
        storage.check()
        if not storage.supports("versions"):  # 판이 없으면 같은 이름으로 덮어써 앞의 것을 잃음
            raise ValueError("AUDIT_ARCHIVE_STORE 는 지난 판을 남기는 저장소여야 합니다")
        locks = storage.supports("lock")
        if not locks and can_delete_own(storage):
            raise ValueError("AUDIT_ARCHIVE_STORE 에 쓴 것을 지울 수 있습니다. Object Lock 을 켜거나 이 계정의 지우기 권한을 빼야 합니다")
    except BaseException:
        storage.close()
        raise
    return AuditArchive(storage, locks=locks)
