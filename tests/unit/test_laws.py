"""법령 판의 이름과 저장한 글을 읽는 규칙(rag_shared.laws)."""
from datetime import date

from rag_shared.laws import article_name, parse_name, source_url, split_articles


def test_version_name_parts():
    assert parse_name("20270610-286771") == (date(2027, 6, 10), 286771, 1)
    assert parse_name("20270610-286771.12") == (date(2027, 6, 10), 286771, 12)


def test_source_page_of_a_version():
    assert source_url("LAW-API-001872", "20261208-285279.2") == "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=285279&efYd=20261208"
    assert source_url("LAW-API-ADM-21828", "20261217-2100000289968") == "https://www.law.go.kr/LSW/admRulLsInfoP.do?admRulSeq=2100000289968"


def test_articles_and_their_names():
    text = "# 법\n\n## 제1장 총칙\n\n### 제1조 (목적)\n첫 줄\n\n둘째 줄\n\n## 제2장 벌칙\n\n### 제3조의2\n글\n"
    assert split_articles(text) == [("제1조 (목적)", "첫 줄\n\n둘째 줄"), ("제3조의2", "글")]
    assert [article_name(h) for h in ("제3조의2 (전자(세금)계산서)", "제3조의2", "Ⅱ (용어의 정의)", "본문")] == [
        ("제3조의2", "전자(세금)계산서"), ("제3조의2", ""), ("Ⅱ", "용어의 정의"), ("본문", "")]
