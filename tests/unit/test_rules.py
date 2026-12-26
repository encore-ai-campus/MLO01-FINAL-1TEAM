"""메인기획 문구·패턴 파일(rules.yaml) 읽기(rules.md)."""
import pytest
import yaml

from rag_api.rules import values


def rules_file(tmp_path, drop=(), **override):
    """패키지 rules.yaml 을 복사해 `override` 키만 바꾸고 `drop` 키는 뺀 파일."""
    data = yaml.safe_load(values.DEFAULT_PATH.read_text(encoding="utf-8"))
    data = {k: v for k, v in {**data, **override}.items() if k not in drop}
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def test_packaged_rules_load():
    r = values.load()  # 빈 경로 = 패키지 안 rules.yaml
    assert r == values.load(values.DEFAULT_PATH)
    assert [g.guide for g in r.groupware_guides] == ["approval", "corporate_card", "customer_case", "year_end_tax", "payroll", "attendance"]
    assert all(len(r.__dict__[k]) for k in ("personal_lookup_patterns", "case_status_patterns", "procedure_patterns"))


@pytest.mark.parametrize("text", ["", "- a\n", "other: 1\n"])
def test_not_a_mapping_or_missing_keys_fails(tmp_path, text):
    path = tmp_path / "rules.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="없는 키"):
        values.load(path)


@pytest.mark.parametrize("key", ["procedure_patterns", "groupware_guides", "case_status"])
def test_each_key_required(tmp_path, key):
    with pytest.raises(ValueError, match=f"없는 키 \\['{key}'\\]"):
        values.load(rules_file(tmp_path, drop=(key,)))


@pytest.mark.parametrize("override, error", [
    ({"procedure_patterns": []}, "procedure_patterns: 비어 있지 않은 목록"),
    ({"procedure_patterns": "순서"}, "procedure_patterns: 비어 있지 않은 목록"),
    ({"personal_lookup_patterns": ["("]}, r"personal_lookup_patterns\[0\]: 정규식 오류"),
    ({"case_status_patterns": [""]}, r"case_status_patterns\[0\]: 비어 있지 않은 문자열"),
    ({"groupware_guides": [{"words": ["연차"]}]}, r"groupware_guides\[0\]: guide·words 키가 아님"),
    ({"groupware_guides": [{"words": ["연차"], "guide": "payroll", "word": []}]}, r"groupware_guides\[0\]: guide·words 키가 아님"),
    ({"groupware_guides": [{"words": [], "guide": "payroll"}]}, r"groupware_guides\[0\].words: 비어 있지 않은 목록"),
    ({"groupware_guides": [{"words": ["연차", " "], "guide": "payroll"}]}, r"groupware_guides\[0\].words\[1\]: 비어 있지 않은 문자열"),
    *(({"groupware_guides": [{"words": ["연차"], "guide": name}]}, r"groupware_guides\[0\].guide: approval·.*가운데 하나가 아님")
      for name in (1, "vacation", ["payroll"], None)),
    ({"personal_values": [{"words": ["월급"], "then": "("}]}, r"personal_values\[0\].then: 정규식 오류"),
    ({"personal_values": [{"words": ["월급"], "then": 3}]}, r"personal_values\[0\].then: 문자열이 아님"),
    ({"case_status": {"things": ["휴가"]}}, "case_status: acts·asked·done·states·things·unsure_things 키가 아님"),
    ({"sentence_ends": {"verb": "어"}}, "sentence_ends: please·verb 키가 아님")])
def test_bad_values_fail_at_load(tmp_path, override, error):
    with pytest.raises(ValueError, match=error):
        values.load(rules_file(tmp_path, **override))


@pytest.mark.parametrize("old, place", [
    ({"insufficient_message": "회사 문구"}, "insufficient_message → insufficient"), ({"cooperation_request": "x"}, "cooperation_request → cooperation_request"),
    ({"standard_template_header": "x"}, "standard_template_header → standard_template_header"), ({"scheduled_revision_notice": "x"}, "scheduled_revision_notice → scheduled_revision"),
    ({"legal_disclaimer": "x"}, "legal_disclaimer → legal_disclaimer.text"), ({"legal_disclaimer_depts": ["FIN"]}, "legal_disclaimer_depts → legal_disclaimer.depts"),
    ({"groupware_guide_default": "x"}, "groupware_guide_default → personal_guides.default"),
    ({"groupware_guides": [{"words": ["연차"], "text": "x"}]}, r"groupware_guides\[\].text → personal_guides")])
def test_an_old_file_with_texts_stops_and_names_the_new_place(tmp_path, old, place):
    """회사가 고쳐 둔 문구가 말없이 기본값으로 돌아가지 않게."""
    with pytest.raises(ValueError, match=rf"answer_texts.*{place}") as stopped:
        values.load(rules_file(tmp_path, **old))
    assert "회사 문구" not in str(stopped.value)
