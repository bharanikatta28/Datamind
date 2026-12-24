from analytics_tools import quality_rules as q


def cols(**types):
    return [{"name": n, "type": t} for n, t in types.items()]


def test_email_phone_and_text_columns_are_recognised():
    found = q.rules_for(cols(id="INTEGER", email="VARCHAR(120)", customer_email="TEXT",
                             mobile_no="VARCHAR(20)", phone="VARCHAR", city="VARCHAR(40)", amount="NUMERIC"))
    assert ("email", "email") in found and ("customer_email", "email") in found
    assert ("mobile_no", "phone") in found and ("phone", "phone") in found
    assert ("city", "whitespace") in found and ("city", "case") in found
    assert not any(name in ("id", "amount") for name, _ in found)


def test_primary_keys_and_non_text_email_columns_are_skipped():
    found = q.rules_for(cols(code="VARCHAR(10)", email="INTEGER"), primary_keys=["code"])
    assert found == []


def test_plain_text_column_only_gets_whitespace_check():
    assert q.rules_for(cols(notes="TEXT")) == [("notes", "whitespace")]


def test_every_rule_has_wording():
    for rule in ("email", "phone", "whitespace", "case"):
        assert q.PROBLEMS[rule] and q.SUGGESTIONS[rule]
