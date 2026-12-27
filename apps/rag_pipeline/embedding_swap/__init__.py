"""임베딩 모델 교체와 되돌리기(경계 계약 3.5). 사람이 점검 시간에 부름: `python -m rag_pipeline.embedding_swap <명령>`"""


class SwapRefused(Exception):
    """지금은 할 수 없음. 다시 불러도 같으므로 까닭을 고쳐야 함(종료 코드 2)."""


class SwapInterrupted(Exception):
    """하다가 멈춤. 까닭이 풀리면 같은 명령이 이어서 함(종료 코드 1)."""
