"""REST 라우터 조합 파사드(`/api/v1/*` · `/admin/v1/*`, 총 54라우트 / OpenAPI 51경로).

원본 등록 순서(`admin_settings` → `admin_documents` → `admin_audit` → `admin_ontology`, `public` · `laws`)를 유지해 OpenAPI JSON 바이트 동일성을 보존하고,
기존 테스트 패치용 모듈 참조(`review` · `feedback` · `documents`)를 재수출합니다.
"""
from fastapi import APIRouter

from rag_api.accounts import router as accounts_router
from rag_api.adapters.rest import (admin_audit, admin_documents, admin_ontology, admin_ontology_candidates, admin_policies,
                                   admin_review_tasks, admin_settings, laws, public, version_markdown)
from rag_api.capture.routes import router as capture_router
from rag_api.documents import service as documents  # noqa: F401
from rag_api.feedback import review, service as feedback  # noqa: F401
from rag_api.knowledge.department_routes import router as departments_router
from rag_api.knowledge.routes import router as knowledge_router
from rag_api.knowledge.task_routes import router as tasks_router
from rag_api.ontology_requests import router as ontology_requests_router

router = APIRouter(prefix="/api/v1")
router.include_router(public.router)
router.include_router(laws.router)  # 1.0 밖 법령 조회 2경로
router.include_router(capture_router)  # 1.0 밖 캡처로 묻기 1경로

admin_router = APIRouter(prefix="/admin/v1")
admin_router.include_router(admin_settings.router)
admin_router.include_router(admin_documents.router)
admin_router.include_router(admin_audit.router)
admin_router.include_router(admin_ontology.router)
admin_router.include_router(admin_policies.router)  # 1.0 밖 정책 설정 2경로(뒤에 붙여 1.0 경로 순서 그대로)
admin_router.include_router(version_markdown.router)  # 1.0 밖 글로 바꾼 판 받기 1경로
admin_router.include_router(admin_ontology_candidates.router)  # 1.0 밖 사전 후보 검수 4경로(정책 설정화 계획 2.1)
admin_router.include_router(ontology_requests_router)  # 1.0 밖 부서 관리자 사전 변경 요청 3경로(계획 2.2, 빼기 쉽게 이 두 줄)
admin_router.include_router(knowledge_router)  # 1.0 밖 지식 관계와 규정 충돌 쌍
admin_router.include_router(departments_router)  # 1.0 밖 부서 관리
admin_router.include_router(tasks_router)  # 1.0 밖 할 일의 답
admin_router.include_router(accounts_router)  # 1.0 밖 계정 찾기와 바꾸기 8경로(빼기 쉽게 이 두 줄)
admin_router.include_router(admin_review_tasks.router)  # 1.0 밖 할 일 목록 1경로
