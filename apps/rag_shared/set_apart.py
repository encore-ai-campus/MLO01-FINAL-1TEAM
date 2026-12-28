"""서식의 벌어진 글자(`계 좌 번 호`). 이름표와 금액을 찾는 규칙이 함께 씀."""
import re

APART = re.compile(r"(?<!\S)\S(?:[^\S\n]++\S(?!\S))+")  # 한 글자씩 떨어진 말


def closed_up(line: str) -> str:
    """서식의 벌어진 글자를 붙임: `기 본 급  3 , 4 0 0` → `기본급3,400`. 판정할 때만 씀."""
    return APART.sub(lambda m: "".join(m[0].split()), line)
