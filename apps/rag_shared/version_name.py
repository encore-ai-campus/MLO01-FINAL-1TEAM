"""답변 기록과 평가 결과에 적는 판의 꼴: `<이름>@<지문>`. 이름은 사람이 알아보는 것이고, 내용이 바뀌었는지는 지문이 말함."""
NAME_MAX = 200  # 판 이름의 길이 상한. 답변 기록의 DB CHECK 와 같음


def with_fingerprint(name: str, fingerprint: str) -> str:
    """상한을 넘으면 이름 쪽을 자름: 지문이 잘리면 다른 내용이 같은 판으로 보임."""
    return f"{name[:NAME_MAX - len(fingerprint) - 1]}@{fingerprint}"
