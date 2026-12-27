"""환경 변수(`Config`)로 공간마다 저장소를 골라 만드는 한 곳."""
import logging
from pathlib import Path

from rag_pipeline.config import S3_ATTEMPTS, Config
from rag_pipeline.storage.archive import ArchiveStore
from rag_pipeline.storage.audit_archive import AuditArchive
from rag_pipeline.storage.folder import FolderStorage
from rag_pipeline.storage.law_raw import LawRawStore
from rag_pipeline.storage.lineage_lake import LineageLake
from rag_pipeline.storage.original import OriginalStore
from rag_pipeline.storage.ports import Storage
from rag_pipeline.storage.s3 import open_bucket
from rag_pipeline.storage.training import TrainingStore
from rag_pipeline.store_places import PLACES, folder_of

log = logging.getLogger(__name__)


def open_storage(cfg: Config, space: str, *, max_attempts: int = S3_ATTEMPTS) -> Storage | None:
    """그 공간의 저장소. 자리를 정하지 않았으면 None. 저장소 종류를 더하면 주소의 앞자리 하나를 여기에 더함."""
    if (url := cfg.store_urls.get(space)) is None:
        return None
    if (folder := folder_of(url)) is None:
        return open_bucket(cfg, url.removeprefix("s3://"), max_attempts=max_attempts)
    if cfg.kms_key_id:
        log.warning("KMS_KEY_ID 는 폴더에 쓰이지 않음. 이 공간의 암호화는 파일 서버가 함", extra={"event": "storage.no_kms", "key": space})
    return FolderStorage(Path(folder), space, versioned=PLACES[space].versioned, put_limit_s=cfg.longest_put_s)


def build_original_store(cfg: Config, *, max_attempts: int = S3_ATTEMPTS) -> OriginalStore:
    return OriginalStore(open_storage(cfg, "original", max_attempts=max_attempts))


def build_archive_store(cfg: Config) -> ArchiveStore | None:
    return ArchiveStore(storage) if (storage := open_storage(cfg, "archive", max_attempts=1)) else None


def build_law_raw_store(cfg: Config) -> LawRawStore | None:
    return LawRawStore(storage) if (storage := open_storage(cfg, "law")) else None


def build_lineage_lake(cfg: Config) -> LineageLake | None:
    return LineageLake(storage) if (storage := open_storage(cfg, "lineage")) else None


def build_audit_archive(cfg: Config) -> AuditArchive | None:
    return AuditArchive(storage) if (storage := open_storage(cfg, "audit")) else None


def build_training_store(cfg: Config) -> TrainingStore | None:
    return TrainingStore(storage) if (storage := open_storage(cfg, "training")) else None
