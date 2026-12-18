"""The application as a test server runs it: `uvicorn tests.eval.isolated_server:app`.

Same application, with room coordination kept in this process (see
`tests/eval/local_coordination.py`). The replacement is installed before
`app` is imported, so it is in place when the lifespan starts.
"""
from tests.eval.local_coordination import install

install()

from app import app  # noqa: E402,F401
