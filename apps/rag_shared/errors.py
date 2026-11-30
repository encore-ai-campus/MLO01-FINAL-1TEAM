"""공통 오류 모양(약속서 00 4절). 서버와 파이프라인 앱이 같은 `{"error": {...}}` 본문을 냄."""


class ApiError(Exception):
    """기능이 내는 4xx. 앱의 처리기가 `{"error": {...}}` 본문으로 바꿈. `extra` 는 `error` 에 더할 필드(원문 403 의 소관 부서 안내, 약속서 00 4.2)."""

    def __init__(self, http_status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(code)
        self.http_status, self.code, self.message, self.extra = http_status, code, message, extra or {}
