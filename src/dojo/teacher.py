"""Recognise the Hub's Dojo calls without borrowing a Studio session."""
import re
import secrets

from fastapi import HTTPException

from core.middleware import get_application_route_path
from src import hub_link


def uses_hub_bearer(request):
    path = get_application_route_path(request.scope)
    authorization = request.headers.get("Authorization", "")
    return (path == "/api/dojo" or path.startswith("/api/dojo/")) and (
        authorization.startswith("Bearer ") and not authorization.startswith("Bearer ody_")
    )


def authenticate_hub_teacher(request, *, worker_token_file=None):
    token = hub_link.token() if worker_token_file is None else hub_link.token({"token_file": worker_token_file})
    authorization = request.headers.get("Authorization", "")
    if not token or not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(401, "Invalid Hub token")
    agent = request.headers.get("X-Agent-Id", "")
    if not re.fullmatch(r"[a-z][a-z0-9_.-]{1,40}", agent) or agent in {"hub", "ui", "system", "studio"}:
        raise HTTPException(403, "A Hub agent identity is required")
    request.state.dojo_teacher = agent
