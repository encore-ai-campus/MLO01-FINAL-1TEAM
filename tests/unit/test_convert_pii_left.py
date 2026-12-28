"""판의 경고가 말하는 번호의 종류."""
from rag_pipeline.convert.errors import Notices
from rag_pipeline.convert.pii_left import KINDS, kinds_left


def test_each_kind_is_read_back_from_its_own_warning():
    """남은 번호의 종류를 회사 설정의 이름(`cleanse.LABELS`)으로 돌려줌. 번호와 상관없는 경고와 접수 경고는 세지 않음."""
    for kind in KINDS:
        notices = Notices()
        notices.add(f"PII_{kind.upper()}", 2)
        notices.add("IMAGE", 1, page=3)
        assert kinds_left((*notices.codes(), "WARN:PII_IN_REASON:phone_number")) == {kind}
    assert kinds_left(()) == set()
