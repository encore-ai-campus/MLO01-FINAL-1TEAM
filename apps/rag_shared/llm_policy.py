"""Explicit transfer approval for remote generation."""
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlsplit

from rag_shared.env_config import origin
from rag_shared.llm_options import OFFICIAL_URLS

GRADES = frozenset({"A", "B", "C", "D"})
BASE_FIELDS = frozenset({"question", "evidence", "titles", "departments"})
REWRITE_FIELDS = frozenset({"question", "history"})
EXTRACTION_FIELDS = frozenset({"evidence", "titles", "terms"})  # 문서의 글 · 제목 · 그 문서를 보는 사람이 볼 수 있는 용어
DRAFT_FIELDS = frozenset({"instructions", "draft", "evidence", "titles"})  # 사규 빌더: 요청 사항 · 쓰던 글 · 근거 · 제목
FIELDS = BASE_FIELDS | {"conflicts", "history", "terms", "instructions", "draft"}
Purpose = Literal["qa", "evaluation", "embedding", "qa_rewrite", "candidate_extraction", "builder_draft"]
REQUIRED_FIELDS: dict[str, frozenset[str]] = {"qa_rewrite": REWRITE_FIELDS, "candidate_extraction": EXTRACTION_FIELDS, "builder_draft": DRAFT_FIELDS}  # 그 밖의 쓰임새는 `BASE_FIELDS`
PURPOSES = frozenset(get_args(Purpose))
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class InputScope:
    purpose: Purpose
    trace_id: str
    pack: str
    grades: tuple[str | None, ...]
    fields: frozenset[str]
    before_send: Callable[[], Awaitable[None]] | None = field(default=None, repr=False, compare=False)  # LLM 자리를 얻은 뒤, 보내기 바로 앞에서 부름. 예외가 나면 보내지 않음


@dataclass(frozen=True)
class Transfer:
    origin: tuple[str, str, int]
    provider: str
    model: str
    scope: InputScope
    messages: tuple[tuple[str, str], ...] = field(repr=False)


ApproveTransfer = Callable[[Transfer], bool]


@dataclass(frozen=True)
class Rule:
    provider: str
    origin: tuple[str, str, int]
    purposes: frozenset[str]
    packs: frozenset[str]
    grades: frozenset[str]
    fields: frozenset[str]

    def matches(self, transfer: Transfer) -> bool:
        scope = transfer.scope
        return (transfer.provider == self.provider and transfer.origin == self.origin
                and scope.purpose in self.purposes and scope.pack in self.packs
                and self.grades.issuperset(scope.grades) and scope.fields <= self.fields)


@dataclass(frozen=True)
class TransferPolicy:
    status: Literal["unconfigured", "invalid", "loaded"]
    sha256: str | None = None
    rules: tuple[Rule, ...] = ()

    def approval(self, additional: ApproveTransfer | None = None) -> ApproveTransfer | None:
        if self.status == "unconfigured":
            return additional
        if additional is None:
            return self.allows
        return lambda transfer: self.allows(transfer) and additional(transfer) is True

    def allows(self, transfer: Transfer) -> bool:
        return any(rule.matches(transfer) for rule in self.rules)


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate policy key")
    return obj


def _strings(values, allowed=None) -> frozenset[str]:
    if (not isinstance(values, list) or not values
            or any(not isinstance(v, str) or not v or v.strip() != v or "*" in v for v in values)):
        raise ValueError("expected explicit policy values")
    result = frozenset(values)
    if len(result) != len(values) or (allowed is not None and not result <= allowed):
        raise ValueError("invalid policy values")
    return result


def _rule(obj) -> Rule:
    if not isinstance(obj, dict) or obj.keys() != {"provider", "origin", "purposes", "packs", "grades", "fields"}:
        raise ValueError("invalid transfer rule")
    provider, url = obj["provider"], obj["origin"]
    if provider not in ("compatible", *OFFICIAL_URLS) or not isinstance(url, str):
        raise ValueError("invalid transfer provider or origin")
    destination = origin(url)
    if urlsplit(url).path not in ("", "/") or "?" in url or "#" in url:
        raise ValueError("expected an origin without a path, query or fragment")
    if provider in OFFICIAL_URLS and destination != origin(OFFICIAL_URLS[provider]):
        raise ValueError("invalid official provider origin")
    return Rule(provider, destination, _strings(obj["purposes"], PURPOSES),
                _strings(obj["packs"]), _strings(obj["grades"], GRADES), _strings(obj["fields"], FIELDS))


def load_transfer_policy(path: str) -> TransferPolicy:
    if not path:
        return TransferPolicy("unconfigured")
    digest = None
    try:
        raw = Path(path).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        obj = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(obj, dict) or obj.keys() != {"rules"} or not isinstance(obj["rules"], list):
            raise ValueError("invalid transfer policy")
        return TransferPolicy("loaded", digest, tuple(_rule(rule) for rule in obj["rules"]))
    except (OSError, ValueError, RecursionError):
        log.warning("Invalid LLM transfer policy", extra={"event": "qa.transfer_policy_invalid"})
        return TransferPolicy("invalid", digest)
