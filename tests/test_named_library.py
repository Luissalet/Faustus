from src.named_library import audit_addendum, named_packages, unused_named_packages

REQUEST = (
    'Given the query "terminal-bench" retrieve the document with the 5th highest cosine similarity using the '
    "bge-small-zh-v1.5 embedding model. You have the mteb package at version 1.36.8 installed."
)


def _bash(cmd):
    return {"role": "assistant", "tool_calls": [{"function": {"name": "bash", "arguments": {"command": cmd}}}]}


def test_names_the_package_from_the_request():
    assert named_packages(REQUEST) == ["mteb"]
    assert named_packages("Use the standard library only.") == []


def test_reading_only_the_version_does_not_count():
    msgs = [_bash('python -c "import mteb; print(mteb.__version__)"'),
            _bash("python -c \"from sentence_transformers import SentenceTransformer; m=SentenceTransformer('x')\"")]
    assert unused_named_packages(REQUEST, msgs) == ["mteb"]
    note = audit_addendum(["mteb"])
    assert note.startswith("\n8.") and "`mteb`" in note and "reading its version does not count" in note


def test_real_use_counts():
    for cmd in ('python -c "from mteb import get_model; m = get_model(\'x\')"',
                'python - <<EOF\nimport mteb as mt\nm = mt.get_model("x")\nEOF',
                "python -m mteb run -m x"):
        assert unused_named_packages(REQUEST, [_bash(cmd)]) == []
    written = {"role": "assistant", "tool_calls": [{"function": {"name": "write_file", "arguments":
               '{"path": "/app/rank.py", "content": "import mteb\\nmodel = mteb.get_model(\\"x\\")\\n"}'}}]}
    assert unused_named_packages(REQUEST, [written]) == []
    assert audit_addendum([]) == ""