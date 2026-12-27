"""시험용 학습 함수: RRF · 코사인의 비중을 몇 가지 가운데서 고름. 제품의 모델이 아님."""
from collections import defaultdict

from train_model import Trained
from trial_model import FEATURES, NAMES

WEIGHTS = ([1.0, 0.0, 0.0, 0.0], [-1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, -1.0, 0.0, 0.0])


def first_is_useful(weights, rows) -> float:
    """답변마다 맨 앞에 세운 조각이 답이 있던 조각인지의 비율."""
    answers = defaultdict(list)
    for row, x in zip(rows, FEATURES.measure([{k: v for k, v in row.items() if v is not None} for row in rows])):
        answers[row["answer"]].append((sum(w * v for w, v in zip(weights, x)), row["useful"]))
    return sum(max(found)[1] for found in answers.values()) / len(answers)


def by_weight(learn, choose) -> Trained:
    best = max(WEIGHTS, key=lambda w: first_is_useful(w, learn + choose))
    return Trained({"features": NAMES, "weights": best}, {"tried": len(WEIGHTS)}, lambda rows: {"first_is_useful": first_is_useful(best, rows)})


def careless(learn, choose) -> Trained:
    return Trained({"features": NAMES, "weights": [1.0]}, {}, lambda rows: {})


def talkative(learn, choose) -> Trained:
    return Trained({"features": NAMES, "weights": [1.0, 0, 0, 0]}, {"note": "질문의 글"}, lambda rows: {})


def served(learn, choose) -> Trained:
    return Trained({"name": "pii-reader", "version": "3"}, {}, lambda rows: {"left_amounts": 0})
