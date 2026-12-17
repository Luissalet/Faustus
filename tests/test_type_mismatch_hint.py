from src.type_mismatch_hint import hint


def test_attribute_error_identifies_the_actual_receiver_and_member():
    for kind, field in [("str", "value"), ("list", "length"), ("NoneType", "address")]:
        trace = f"Traceback (most recent call last):\nAttributeError: '{kind}' object has no attribute '{field}'"
        note = hint(trace)
        assert kind in note and f".{field}" in note


def test_other_errors_get_nothing():
    assert hint("AttributeError: 'Foo' object has no attribute 'bar'\nTraceback") is None
    assert hint("all good") is None
    assert hint(None) is None
