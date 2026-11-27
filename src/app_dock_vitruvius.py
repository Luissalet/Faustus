"""The Vitruvius canvas uses its native agent API and its own preview frame."""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
from urllib.parse import quote, urlsplit

import httpx

from src.app_dock import DockError

APP_KEYS = {"vitruvius", "vitruviushoard", "vitruviusshoard"}
TOOLS = frozenset({
    "app_project_list", "app_project_preview", "app_project_canvas_view", "app_project_canvas_act",
    "app_project_canvas_edit", "app_project_canvas_select", "app_project_selection", "app_project_source_count",
    "app_project_edit_source", "app_project_undo", "app_project_comments", "app_project_comment_add",
    "app_project_comment_ack", "app_project_comment_reply", "app_project_comment_resolve",
    "app_project_comment_dismiss", "app_project_comment_undo",
})
ACTOR_TOOLS = frozenset({
    "app_project_canvas_view", "app_project_canvas_act", "app_project_canvas_edit",
    "app_project_canvas_select", "app_project_edit_source", "app_project_comment_add",
})
_PROJECT_ID = re.compile(r"[a-zA-Z0-9_-]{1,80}")


def project_id(value: object) -> str:
    if not isinstance(value, str) or not _PROJECT_ID.fullmatch(value):
        raise DockError("bad_args", "Give a valid Vitruvius project ID.")
    return value


def _base(url: str) -> str:
    try:
        parts = urlsplit(url)
        if (parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password
                and not parts.query and not parts.fragment and (parts.port is None or 0 < parts.port <= 65535)):
            return url.rstrip("/")
    except ValueError:
        pass
    raise DockError("vitruvius_unavailable", "Vitruvius has no usable address.")


@dataclass(frozen=True)
class Canvas:
    app_id: str
    url: str
    token_file: str | None = None

    def page_url(self, project: str | None) -> str:
        return _base(self.url) + "/design/#/canvas" + ("/" + project_id(project) if project is not None else "")

    def _request(self, method: str, direct_path: str, hub_path: str, body: dict | None = None) -> dict:
        if self.token_file is not None:
            from src.connectors import read_token_file

            headers = {}
            if method == "POST":
                token = read_token_file(self.token_file)
                if not token:
                    raise DockError("vitruvius_token", "Vitruvius's connector has no readable agent token.")
                headers["Authorization"] = "Bearer " + token
            try:
                with httpx.Client(timeout=35.0 if method == "POST" else 5.0, trust_env=False) as client:
                    response = client.request(method, _base(self.url) + direct_path, json=body, headers=headers)
                status = response.status_code
                data = response.json()
            except (httpx.RequestError, ValueError):
                raise DockError("vitruvius_unavailable", "Vitruvius did not answer.") from None
        else:
            from src import hoard_hub, hub_link

            route = "/api/apps/" + quote(self.app_id, safe="") + hub_path
            status, data, _ = hoard_hub._call(method, route, body, timeout=40.0 if method == "POST" else 8.0,
                                             where=hub_link.location())
        if status == 401:
            raise DockError("vitruvius_token", "Vitruvius rejected the connector's credentials.")
        if status is None or status in (502, 503, 504):
            raise DockError("vitruvius_unavailable", "Vitruvius did not answer.")
        if not isinstance(data, dict):
            raise DockError("vitruvius_unavailable", "Vitruvius sent an unexpected response.")
        if status >= 400 or data.get("ok") is False or data.get("error"):
            err = data.get("error") or data.get("detail") or f"HTTP {status}"
            message = str(err.get("message") or err) if isinstance(err, dict) else str(err)
            default = "vitruvius_forbidden" if status == 403 else "vitruvius_tool"
            code = str(err.get("code") or default) if isinstance(err, dict) else default
            raise DockError(code, message)
        result = data.get("result", data) if self.token_file is None else data
        if not isinstance(result, dict):
            raise DockError("vitruvius_unavailable", "Vitruvius sent an unexpected response.")
        return result

    def catalog(self) -> list[dict]:
        payload = self._request("GET", "/api/agent/tools", "/tools")
        native_tools = payload.get("tools")
        if not isinstance(native_tools, list):
            raise DockError("vitruvius_canvas_unavailable", "Vitruvius did not provide a canvas tool catalogue.")
        tools = [item for item in native_tools if isinstance(item, dict) and item.get("name") in TOOLS]
        if not any(item["name"] == "app_project_canvas_edit" for item in tools):
            raise DockError("vitruvius_canvas_unavailable", "This version of Vitruvius does not provide the live canvas.")
        return tools

    def check_design(self) -> None:
        data = self.call("software_modules", {})
        modules = data.get("modules")
        if not isinstance(modules, list):
            raise DockError("vitruvius_canvas_unavailable", "Vitruvius did not provide the Design module status.")
        design = next((item for item in modules if isinstance(item, dict) and item.get("module") == "design"), {})
        if design.get("state") != "on":
            raise DockError("vitruvius_design_off", "Vitruvius's Design module is off. Enable it in Vitruvius.")

    def call(self, tool: str, args: dict, actor: dict | None = None) -> dict:
        arguments = dict(args)
        if actor and tool in ACTOR_TOOLS:
            arguments["actor"] = actor
        name_key = "name" if self.token_file is not None else "tool"
        return self._request("POST", "/api/agent/call", "/call", {name_key: tool, "arguments": arguments})


def configured() -> Canvas | None:
    """Use the configured connector or its explicit bridge environment."""
    from src import connector_sidecar

    override = (os.environ.get("FAUSTUS_VITRUVIUS_URL") or "").strip()
    if override:
        token_file = (os.environ.get("VITRUVIUS_TOKEN_FILE") or "").strip()
        if not token_file:
            raise DockError("vitruvius_token", "FAUSTUS_VITRUVIUS_URL needs VITRUVIUS_TOKEN_FILE")
        return Canvas("vitruvius", override, token_file)
    for entry in connector_sidecar.list_connectors():
        if entry.get("preset_id") == "vitruvius":
            values = entry.get("values") or {}
            url = entry.get("app_url") or values.get("APP_URL")
            if url and values.get("TOKEN_FILE"):
                return Canvas("vitruvius", str(url), str(values["TOKEN_FILE"]))
    return None
