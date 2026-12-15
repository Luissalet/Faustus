from src.type_mismatch_hint import hint

TB = """Traceback (most recent call last):
  File "/app/run.py", line 12, in <module>
    emb = model.encode(queries, prompt_type="query")
  File "/usr/lib/python3/site-packages/lib/models.py", line 88, in encode
    if prompt_type.value == "query":
AttributeError: 'str' object has no attribute 'value'
"""


def test_a_plain_value_where_a_richer_type_was_expected_gets_a_hint():
    note = hint(TB)
    assert note and "plain str" in note and "`.value`" in note and "signature" in note


def test_other_errors_get_nothing():
    assert hint("AttributeError: 'Foo' object has no attribute 'bar'\nTraceback") is None
    assert hint("all good") is None
    assert hint(None) is None
