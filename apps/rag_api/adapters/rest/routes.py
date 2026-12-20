"""REST 라우터 조합 파사드(`/api/v1/*` · `/admin/v1/*`, 총 38라우트 / OpenAPI 36경로).

원본 등록 순서(`admin_settings` → `admin_documents` → `admin_ontology`, `public`)를 유지해 OpenAPI JSON 바이트 동일성을 보존하고,
기존 테스트 패치용 모듈 참조(`review` · `feedback` · `documents`)를 재수출합니다.
"""
from fastapi import APIRouter

from rag_api.adapters.rest import (admin_documents, admin_ontology, admin_ontology_candidates, admin_policies, admin_settings,
                                   public)
from rag_api.documents import service as documents  # noqa: F401
from rag_api.feedback import review, service as feedback  # noqa: F401

router = APIRouter(prefix="/api/v1")
router.include_router(public.router)

admin_router = APIRouter(prefix="/admin/v1")
admin_router.include_router(admin_settings.router)
admin_router.include_router(admin_documents.router)
admin_router.include_router(admin_ontology.router)
admin_router.include_router(admin_policies.router)  # 1.0 밖 정책 설정 2경로(뒤에 붙여 1.0 경로 순서 그대로)
admin_router.include_router(admin_ontology_candidates.router)  # 1.0 밖 사전 후보 검수 4경로(정책 설정화 계획 2.1)
