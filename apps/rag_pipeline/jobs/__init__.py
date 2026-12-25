"""정해진 시각 작업(pipeline.md §8). 실행: `python -m rag_pipeline.jobs <이름>`"""
from dataclasses import dataclass


class JobConfigError(Exception):
    """다시 해도 같은 설정 잘못(종료 코드 2). 글에 비밀번호 · 문서 ID 를 넣지 않음."""


@dataclass
class Tally:
    """작업이 도는 동안 채움: 시간 상한에 걸려도 그때까지 한 일이 결과 줄에 남음."""
    done: int = 0
    failed: int = 0
