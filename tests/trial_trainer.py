"""시험용 학습 함수: RRF · 코사인의 비중을 몇 가지 가운데서 고름. 제품의 모델이 아님."""
from train_model import Trained, judged
from trial_model import FEATURES, NAMES

WEIGHTS = ([1.0, 0.0, 0.0, 0.0], [-1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, -1.0, 0.0, 0.0])


def useful_above(weights, rows) -> float:
    """답이 있던 조각이 답이 없던 조각보다 높은 짝의 비율. 판정하지 않은 줄은 어느 쪽도 아님."""
    rows = judged(rows)
    scores = [sum(w * v for w, v in zip(weights, x)) for x in FEATURES.measure([{k: v for k, v in row.items() if v is not None} for row in rows])]
    yes, no = ([s for s, row in zip(scores, rows) if row["useful"] is side] for side in (True, False))
    return sum(a > b for a in yes for b in no) / max(1, len(yes) * len(no))


def by_weight(learn, choose) -> Trained:
    best = max(WEIGHTS, key=lambda w: useful_above(w, learn + choose))
    return Trained({"features": NAMES, "weights": best}, {"tried": len(WEIGHTS)}, lambda rows: {"useful_above": useful_above(best, rows)})


def careless(learn, choose) -> Trained:
    return Trained({"features": NAMES, "weights": [1.0]}, {}, lambda rows: {})


def talkative(learn, choose) -> Trained:
    return Trained({"features": NAMES, "weights": [1.0, 0, 0, 0]}, {"note": "질문의 글"}, lambda rows: {})


def served(learn, choose) -> Trained:
    return Trained({"name": "pii-reader", "version": "3"}, {}, lambda rows: {"left_amounts": 0})
