"""빠짐 검사: 표시하지 않은 조각, 썼다고 하고 버린 조각, 차례가 바뀐 조각."""
from xml.etree.ElementTree import fromstring

import pytest

from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.ledger import Ledger


def opened(*texts):
    unit = fromstring("<p>" + "".join(f"<t>{text}</t>" for text in texts) + "</p>")
    notices = Notices()
    ledger = Ledger(lambda el: ((t, t.text) for t in el.iter("t")), notices)
    ledger.open(unit)
    return ledger, list(unit), unit, notices


def lost(call, *args):
    with pytest.raises(ConvertError) as e:
        call(*args)
    return e.value.code == "DATA:CONVERT_TEXT_LOST"


def test_a_piece_without_a_mark_is_lost():
    ledger, (first, _), _, _ = opened("12만원", "9만원")
    ledger.use(first)
    assert lost(ledger.close)


def test_a_piece_dropped_with_a_reason_is_told():
    ledger, (first, second), unit, notices = opened("12만원", "메모")
    ledger.use(first)
    assert ledger.drop(second, "COMMENT") and not ledger.drop(unit, "COMMENT")
    ledger.close()
    ledger.check("12만원")
    assert notices.codes() == ("WARN:CONVERT_COMMENT:1",)


def test_used_pieces_must_be_written_in_order():
    ledger, pieces, _, _ = opened("서울", "12만원", "부산", "9만원")
    for piece in pieces:
        ledger.use(piece)
    ledger.check("제1조(여비) 서울 12만원, 부산 9만원")  # 만들어 넣은 글은 괜찮음
    ledger.check("| 서울 | 12만원 |\n| 부산 | 부산 | 9만원 |")
    assert lost(ledger.check, "서울 9만원 부산 12만원")
    assert lost(ledger.check, "서울 12만원, 부산")


def test_numbers_that_appear_elsewhere_do_not_hide_a_lost_one():
    ledger, pieces, _, _ = opened("3", "12")
    for piece in pieces:
        ledger.use(piece)
    assert lost(ledger.check, "제12조 3")
