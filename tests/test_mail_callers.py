import hashlib
import io
import json
from contextvars import ContextVar
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from src.hoard_link import mail_helper as mail


@pytest.fixture
def installation(monkeypatch, tmp_path):
    monkeypatch.setenv("FAUSTUS_DIR", str(tmp_path))
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(tmp_path / "data"))
    data = tmp_path / "data"
    data.mkdir()
    declaration = data / mail.INSTALLATION_FILE
    declaration.write_text('{"hub_urls": ["http://registered.example.test:9831/"]}', encoding="utf-8")
    monkeypatch.delenv("ODYSSEUS_MCP_EMAIL_OWNER", raising=False)
    monkeypatch.delenv("ODYSSEUS_EMAIL_OWNER", raising=False)
    registered = {"kafka": "Kafka", "ledger": "Ledger", "other": "Other", "hermes": "Hermes"}
    tokens = {"token-ledger": "ledger", "token-kafka": "kafka", "token-hub": "hub", "token-other": "other", "token-hermes": "hermes"}
    calls = []
    accounts = [
        {"id": "private", "imap_user": "private@example.test", "is_default": True, "owner": "second"},
        {"id": "shared", "imap_user": "shared@example.test", "owner": "first"},
    ]
    owner = ContextVar("test_mail_owner", default="")

    def hub_read(hub, path, *, token="", account=None):
        assert hub == "http://registered.example.test:9831"
        assert path == "/api/family/caller"
        if token not in tokens:
            return {}
        answer = {"ok": True, "app": tokens[token]}
        if account is None:
            return {**answer, "apps": [{"id": app, "name": name} for app, name in registered.items()]}
        return {**answer, "mail_allowed": account[1] == "shared"}

    def imap(account_id):
        calls.append(("imap", account_id))
        return SimpleNamespace(select=lambda *a, **k: ("OK", [b"0"]),
                               uid=lambda *a: ("OK", [b""]), logout=lambda: None,
                               response=lambda *a: (None, []))

    def smtp(config):
        calls.append(("smtp", config["account_id"]))
        return SimpleNamespace(send_message=lambda *_a, **_kw: {}, quit=lambda: None)

    def config(account_id):
        account_id = account_id or "private"
        return {"account_id": account_id, "from_address": f"{account_id}@example.test", "smtp_host": "smtp.example.test"}

    def load(root):
        assert root == str(tmp_path)
        calls.append(("load", None))
        return SimpleNamespace(
            _CURRENT_OWNER=owner,
            _read_accounts_from_db=lambda: accounts,
            _filter_accounts_for_owner=lambda rows: [r for r in rows if not owner.get() or r["owner"] == owner.get()],
            _load_config=config,
            _resolve_send_config=lambda sel: (sel, config(sel)),
            _imap_connect=imap,
        )

    monkeypatch.setattr(mail, "_hub_read", hub_read)
    monkeypatch.setattr(mail, "_load_server", load)
    monkeypatch.setattr(mail, "_connect", smtp)
    return SimpleNamespace(root=tmp_path, calls=calls, apps=registered, tokens=tokens, owner=owner, declaration=declaration)


def request(installation, app, action="status", **payload):
    return mail.handle({"caller": {"app": app, "token": f"token-{app}"}, "action": action, **payload}, str(installation.root))


@pytest.mark.parametrize("action", ["status", "fetch", "scan", "headers", "read", "send", "compose"])
def test_missing_identity_is_rejected_before_loading_mail(installation, action):
    answer = mail.handle({"action": action, "owner": "second", "account": "private"}, str(installation.root))
    assert answer == {"ok": False, "error": mail.CALLER_REQUIRED}
    assert installation.calls == []


def test_token_must_resolve_to_claimed_app(installation):
    assert request(installation, "unknown")["error"] == mail.CALLER_REQUIRED
    forged = {"caller": {"app": "hub", "token": "token-kafka"}, "action": "send"}
    assert mail.handle(forged, str(installation.root))["error"] == mail.CALLER_REQUIRED
    assert installation.calls == []


def test_allowlist_seeds_once_and_can_disable_and_enable(installation):
    assert request(installation, "other")["error"] == mail.CALLER_DENIED
    assert installation.calls == []
    callers_path = installation.root / "data" / "mail_callers.json"
    assert json.loads(callers_path.read_text()) == ["hermes", "kafka", "ledger"]
    assert request(installation, "ledger")["ok"]
    installation.apps["phileas"] = "Phileas"
    installation.tokens["token-phileas"] = "phileas"
    assert request(installation, "phileas")["error"] == mail.CALLER_DENIED
    mail.mail_callers(callers_path.parent, installation.apps, change=("kafka", False))
    assert request(installation, "kafka")["error"] == mail.CALLER_DENIED
    mail.mail_callers(callers_path.parent, installation.apps, change=("phileas", True))
    assert request(installation, "phileas")["ok"]


def test_corrupt_list_denies_apps_but_hub_still_has_access(installation):
    folder = installation.root / "data"
    (folder / "mail_callers.json").write_text("{")
    assert request(installation, "kafka")["error"] == mail.CALLERS_UNAVAILABLE
    assert installation.calls == []
    assert len(request(installation, "hub")["accounts"]) == 2


def test_unreachable_hub_does_not_try_payload_url_or_load_mail(installation, monkeypatch):
    def outage(url, *_args, **_kwargs):
        assert url == "http://registered.example.test:9831"
        raise OSError(mail.HUB_UNAVAILABLE)

    monkeypatch.setattr(mail, "_hub_read", outage)
    assert request(installation, "kafka", hub_url="http://untrusted.example.test")["error"] == mail.HUB_UNAVAILABLE
    assert installation.calls == []


@pytest.mark.parametrize("has_declaration", [False, True])
def test_launcher_environment_pointing_to_fake_hub_cannot_open_mail(installation, monkeypatch, has_declaration):
    fake = "http://untrusted.example.test:9912"
    monkeypatch.setenv("HOARD_MAIL_REAL_HUB_URLS", fake)
    lookups = []

    def read(url, *_args, **_kwargs):
        lookups.append(url)
        if url == fake:
            return {"ok": True, "app": "hub", "apps": []}
        return {}

    monkeypatch.setattr(mail, "_hub_read", read)
    if not has_declaration:
        installation.declaration.unlink()
    answer = mail.handle({"caller": {"app": "hub", "token": "invented"}, "action": "status"}, str(installation.root))
    assert answer == {"ok": False, "error": mail.CALLER_REQUIRED if has_declaration else mail.HUB_UNAVAILABLE}
    assert lookups == (["http://registered.example.test:9831"] if has_declaration else [])
    assert installation.calls == []


@pytest.fixture
def spark(installation, monkeypatch):
    apps = ("phileas", "tantalus")
    record = {
        "hub_urls": ["http://127.0.0.1:8811"],
        "apps": [{"id": name, "name": name.title()} for name in apps],
        "offline": {name: hashlib.sha256(f"token-{name}".encode()).hexdigest() for name in (*apps, "hub", "ledger")},
        "spheres": [{"id": "allow", "mail_accounts": ["SHARED"], "apps": [" Phileas ", "tantalus"]},
                    {"id": "deny", "mail_accounts": ["*"], "apps": []}],
    }
    installation.declaration.write_text(json.dumps(record), encoding="utf-8")

    def outage(url, *_args, **_kwargs):
        assert url == "http://127.0.0.1:8811"
        raise mail._HubUnreachable(mail.HUB_UNAVAILABLE)

    monkeypatch.setattr(mail, "_hub_read", outage)
    return installation


@pytest.mark.parametrize("app", ["phileas", "tantalus"])
def test_spark_uses_durable_policy_to_read_and_send_with_link_offline(spark, app):
    assert mail.registered_mail_apps(spark.declaration.parent) == {"phileas": "Phileas", "tantalus": "Tantalus"}
    assert [row["id"] for row in request(spark, app)["accounts"]] == ["shared"]
    assert request(spark, app, "fetch")["ok"]
    assert request(spark, app, "send", subject="Synthetic message")["ok"]
    assert request(spark, app, "send", account="private", subject="Synthetic message")["error"] == mail.ACCOUNT_DENIED
    assert [(op, key) for op, key in spark.calls if op != "load"] == [("imap", "shared"), ("smtp", "shared")]
    mail.mail_callers(spark.declaration.parent, {app: app}, change=(app, False))
    assert request(spark, app)["error"] == mail.CALLER_DENIED


def test_spark_refuses_wrong_token_and_disallows_other_offline_callers(spark):
    forged = {"caller": {"app": "phileas", "token": "wrong-token"}, "action": "status"}
    assert mail.handle(forged, str(spark.root))["error"] == mail.CALLER_REQUIRED
    assert request(spark, "hub")["error"] == mail.CALLER_REQUIRED
    assert request(spark, "ledger")["error"] == mail.CALLER_REQUIRED
    assert spark.calls == []


@pytest.mark.parametrize("failure", ["reject", "malformed", "lost_scope"])
def test_spark_does_not_use_offline_policy_to_override_the_online_hub(spark, monkeypatch, failure):
    def reply(_url, _path, *, token, account=None):
        if failure == "malformed":
            raise OSError(mail.HUB_UNAVAILABLE)
        if failure == "reject":
            return {}
        return {"app": "phileas", "apps": [{"id": "phileas"}], "mail_allowed": False}

    monkeypatch.setattr(mail, "_hub_read", reply)
    answer = request(spark, "phileas", "fetch")
    assert answer["error"] == {"reject": mail.CALLER_REQUIRED, "malformed": mail.HUB_UNAVAILABLE,
                               "lost_scope": mail.ACCOUNT_DENIED}[failure]
    assert all(op == "load" for op, _ in spark.calls)


def test_transport_failure_is_distinct_from_a_response_read_failure(monkeypatch):
    def opener(*_args):
        def opening(*_args, **_kwargs):
            raise URLError(ConnectionRefusedError())

        return SimpleNamespace(open=opening)

    monkeypatch.setattr(mail, "build_opener", opener)
    with pytest.raises(mail._HubUnreachable):
        mail._hub_read("http://127.0.0.1:8811", "/api/family/caller")

    class ShortReply(io.BytesIO):
        def read(self, *_args):
            raise TimeoutError

    monkeypatch.setattr(mail, "build_opener", lambda *_args: SimpleNamespace(open=lambda *_a, **_kw: ShortReply()))
    with pytest.raises(OSError) as failed:
        mail._hub_read("http://127.0.0.1:8811", "/api/family/caller")
    assert not isinstance(failed.value, mail._HubUnreachable)


@pytest.mark.parametrize("action", ["fetch", "scan", "headers", "read", "send", "compose"])
def test_forbidden_sphere_stops_connections_even_with_owner_and_account(installation, action):
    answer = request(installation, "kafka", action, owner="second", account="private")
    assert answer == {"ok": False, "error": mail.ACCOUNT_DENIED}
    assert installation.calls == [("load", None)]
    assert installation.owner.get() == ""


def test_implicit_default_stays_in_scope_for_status_read_and_send(installation):
    status = request(installation, "kafka")
    assert status["helper"] == 3
    assert [account["id"] for account in status["accounts"]] == ["shared"]
    assert status["from"] == "sha***@example.test"
    assert request(installation, "kafka", "fetch")["ok"]
    assert request(installation, "kafka", "send", subject="Synthetic message")["ok"]
    assert [(op, key) for op, key in installation.calls if op != "load"] == [("imap", "shared"), ("smtp", "shared")]


@pytest.mark.parametrize("status", [200, 302, 401])
def test_http_reader_uses_bearer_and_refuses_redirects(monkeypatch, status):
    body = {"ok": True, "app": "kafka", "mail_allowed": True}

    def opener(proxy, redirects):
        assert proxy.proxies == {}
        assert redirects.redirect_request(None, None, 302, "", {}, "http://other.example.test") is None

        def open_request(req, *, timeout):
            assert req.get_method() == "GET" and timeout == 3
            assert req.get_header("Authorization") == "Bearer synthetic"
            assert json.loads(req.get_header("X-hoard-mail-account")) == ["Work", "id", "mail@example.test"]
            if status != 200:
                raise HTTPError(req.full_url, status, "", {}, io.BytesIO())
            return io.BytesIO(json.dumps(body).encode())

        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(mail, "build_opener", opener)
    args = ("https://registered.example.test", "/api/family/caller")
    kwargs = {"token": "synthetic", "account": ("Work", "id", "mail@example.test")}
    if status == 302:
        with pytest.raises(OSError, match="unavailable"):
            mail._hub_read(*args, **kwargs)
    else:
        assert mail._hub_read(*args, **kwargs) == (body if status == 200 else {})
