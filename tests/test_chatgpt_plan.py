import asyncio
import base64
import hashlib
import json
import os
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import rsa

from gemini_translator.api import chatgpt_oauth as oauth, chatgpt_session as session, config
from gemini_translator.api.errors import (
    ContentFilterError, GracefulShutdownInterrupt, NetworkError, PartialGenerationError, ProviderSessionError,
)
from gemini_translator.api.factory import get_api_handler_class
from gemini_translator.api.handlers.chatgpt_plan import ChatGPTPlanApiHandler
from gemini_translator.core.worker import UniversalWorker


@pytest.fixture(autouse=True)
def local_session(monkeypatch, tmp_path):
    path = tmp_path / "private" / "accounts.json"
    monkeypatch.setattr(session, "_path", lambda: path)
    monkeypatch.setattr(oauth, "request", Mock(side_effect=AssertionError("unexpected network request")))
    return path


def tokens(**overrides):
    return dict({
        "access_token": "private_access", "refresh_token": "private_refresh", "id_token": "private_id",
        "token_type": "Bearer", "scope": oauth.SCOPES, "expires_in": 3600,
    }, **overrides)


def catalog():
    return {"models": [
        {"slug": "one", "visibility": "list", "display_name": "First", "context_window": 32000,
         "service_tiers": [{"id": "priority", "name": "Fast"}, {"id": "ultrafast", "name": "Ultrafast"}],
         "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"},
                                        {"effort": "xhigh"}, {"effort": "max"}, {"effort": "ultra"},
                                        {"effort": "persistent"}],
         "default_reasoning_level": "medium"},
        {"slug": "hidden", "visibility": "hide"},
        {"slug": "two", "visibility": "list", "display_name": "Second", "additional_speed_tiers": ["fast"]},
    ]}


def test_catalog_filters_agent_modes_and_preserves_model_specific_order():
    models = session._catalog(catalog())
    first, second = models.values()
    assert first["thinkingLevel"] == ["low", "medium", "high", "xhigh", "max"]
    assert first["default_reasoning_effort"] == "medium"
    assert first["supports_reasoning_effort"] and first.get("min_thinking_budget") is not False
    assert "thinkingLevel" not in second and second["min_thinking_budget"] is False
    options = session._reasoning_options({
        "supported_reasoning_levels": ["HIGH", {"effort": " minimal "}, {}, "high", None, "none"],
        "default_reasoning_level": "xhigh",
    })
    assert options == {"supports_reasoning_effort": True, "thinkingLevel": ["high", "minimal", "none"]}
    assert session._reasoning_options({"supported_reasoning_levels": []})["min_thinking_budget"] is False


def test_speed_catalog_uses_advertised_tiers_only():
    first, second = session._catalog(catalog()).values()
    assert first["service_tiers"] == ["priority", "ultrafast"]
    assert second["service_tiers"] == ["priority"]
    assert session._service_tiers({"priority": 1}) == []
    assert session._service_tiers({"service_tiers": [], "additional_speed_tiers": ["fast"]}) == []
    assert session._service_tiers({"service_tiers": [
        {"id": "ultrafast"}, "priority", "FAST", None, {}, {"id": "flex"},
    ]}) == ["priority", "ultrafast"]


def register(monkeypatch, client="issued", **overrides):
    monkeypatch.setattr(oauth, "authorize", Mock(return_value=(
        client, {"sub": "subject", "email": "test@example.org"}, tokens(**overrides),
    )))
    return session.sign_in("", None, threading.Event())


def test_registration_and_packaging():
    provider = config.api_providers_view()["chatgpt_plan"]
    assert provider["visible"] and not config.provider_requires_api_key("chatgpt_plan")
    assert config.provider_max_instances("chatgpt_plan") == 1
    assert provider["file_suffix"] in config.all_translated_suffixes()
    assert get_api_handler_class(provider["handler_class"]) is ChatGPTPlanApiHandler
    from pyinstaller_config import LAZY_HANDLER_HIDDEN_IMPORTS
    assert ChatGPTPlanApiHandler.__module__ in LAZY_HANDLER_HIDDEN_IMPORTS


def test_sign_in_with_signed_identity_and_loopback(local_session, monkeypatch):
    """Use a real browser callback listener and signed ID token, with no external requests."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = "test-key"
    params = {}
    loopback = []

    def open_browser(url):
        assert url.startswith(oauth.ISSUER + "/api/accounts/authorize?")
        params.update({k: v[0] for k, v in parse_qs(urlsplit(url).query).items()})
        assert params["client_id"] == oauth.REGISTER and params["ext_agent_host_id"].startswith("urn:uuid:")
        assert params["code_challenge_method"] == "S256"
        assert oauth.PLAN_SCOPE in params["scope"]
        assert params["resource"] == oauth.RESOURCE and params["agent_name_hint"] == "TranslatorFork MOD"

        def callback():
            with requests.Session() as client:
                client.trust_env = False
                for state in ("wrong", params["state"]):
                    query = urlencode({"code": "authorization", "state": state, "client_id": "issued"})
                    loopback.append(client.get(params["redirect_uri"] + "?" + query, timeout=4).status_code)
        browser = threading.Thread(target=callback)
        browser.start()
        params["browser"] = browser

    def request(method, url, proxy, **options):
        if method == "POST":
            assert url == oauth.ISSUER + "/api/accounts/oauth/token"
            fields = options["data"]
            assert fields["client_id"] == "issued" and fields["code"] == "authorization"
            assert fields["redirect_uri"] == params["redirect_uri"] and fields["resource"] == oauth.RESOURCE
            verifier_hash = hashlib.sha256(fields["code_verifier"].encode()).digest()
            assert base64.urlsafe_b64encode(verifier_hash).decode().rstrip("=") == params["code_challenge"]
            signed = jwt.encode({
                "sub": "test", "aud": "issued", "iss": oauth.ISSUER, "exp": int(time.time()) + 600,
                "nonce": params["nonce"], "email": "test@example.org",
            }, key, algorithm="RS256", headers={"kid": "test-key"})
            return 200, tokens(id_token=signed)
        assert url == oauth.ISSUER + "/.well-known/jwks.json"
        return 200, {"keys": [jwk]}

    monkeypatch.setattr(oauth, "request", request)
    ref = session.sign_in("", open_browser, threading.Event())
    params["browser"].join(timeout=5)
    assert loopback == [400, 200]
    assert session.access_token(ref) == "private_access"
    if os.name == "posix":
        assert local_session.stat().st_mode & 0o777 == 0o600
    stored = session._read()
    assert stored["host"] == params["ext_agent_host_id"]
    assert stored["accounts"][ref]["client_id"] == "issued"
    assert "private_" not in repr(session.snapshot())
    with pytest.raises(ProviderSessionError):
        oauth._identity(stored["accounts"][ref]["id_token"], "issued", "wrong", None)


def test_returning_login_rejects_mismatched_client_and_subject(monkeypatch):
    previous = {"client_id": "known", "subject": "first", "id_token": "hint"}

    def callback(params, *args):
        assert params["client_id"] == "known" and params["id_token_hint"] == "hint"
        assert "agent_name_hint" not in params
        return {"code": "secret", "client_id": "different"}

    monkeypatch.setattr(oauth, "_authorize_in_browser", callback)
    with pytest.raises(ProviderSessionError):
        oauth.authorize("host", previous, None, threading.Event(), None)
    oauth.request.assert_not_called()

    def returning(params, *args):
        params["redirect_uri"] = "http://127.0.0.1:1234/auth/callback"
        return {"code": "secret"}

    monkeypatch.setattr(oauth, "_authorize_in_browser", returning)
    monkeypatch.setattr(oauth, "_identity", lambda *args: {"sub": "another"})
    monkeypatch.setattr(oauth, "request", Mock(return_value=(200, tokens())))
    with pytest.raises(ProviderSessionError, match="другой аккаунт"):
        oauth.authorize("host", previous, None, threading.Event(), None)


def test_only_identity_is_not_permission(monkeypatch):
    with pytest.raises(ProviderSessionError, match="Разрешите"):
        register(monkeypatch, scope="openid email profile")
    ref, labels, connected, models = session.snapshot()
    assert ref in labels and not connected and not models
    assert "private_" not in session._path().read_text()
    with pytest.raises(ProviderSessionError):
        session.access_token(ref)


def test_corrupt_storage_is_not_replaced(local_session):
    local_session.parent.mkdir()
    broken = '{"host":"host", "accounts":{"saved":null}, "active":"saved"}'
    local_session.write_text(broken)
    with pytest.raises(ProviderSessionError):
        session.snapshot()
    with pytest.raises(ProviderSessionError):
        session.sign_in("", None, threading.Event())
    assert local_session.read_text() == broken


def test_failed_revocation_clears_tokens_and_keeps_registration(monkeypatch):
    ref = register(monkeypatch)
    monkeypatch.setattr(oauth, "revoke", Mock(return_value=False))
    with pytest.raises(ProviderSessionError, match="не подтверждён"):
        session.sign_out(ref)
    assert "private_" not in session._path().read_text()
    assert session._read()["accounts"][ref]["client_id"] == "issued"


def test_missing_plan_grant_on_refresh_removes_cached_models(monkeypatch):
    ref = register(monkeypatch)
    monkeypatch.setattr(oauth, "request", Mock(side_effect=[
        (200, catalog()), (200, tokens(scope="openid email profile")),
    ]))
    session.refresh_models(ref)
    with pytest.raises(ProviderSessionError):
        session.access_token(ref, rejected="private_access")
    assert session.snapshot()[2:] == (False, {})
    assert "private_" not in session._path().read_text()


def test_two_workers_refresh_once_and_preserve_scope(monkeypatch):
    ref = register(monkeypatch, expires_in=1)
    renewed = tokens(access_token="replacement", refresh_token="rotated")
    renewed.pop("scope")
    request = Mock(return_value=(200, renewed))
    monkeypatch.setattr(oauth, "request", request)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(session.access_token, [ref, ref])) == ["replacement", "replacement"]
    request.assert_called_once()
    assert request.call_args.kwargs["data"] == {
        "client_id": "issued", "refresh_token": "private_refresh", "grant_type": "refresh_token",
        "resource": oauth.RESOURCE,
    }
    assert session._read()["accounts"][ref]["refresh_token"] == "rotated"
    assert session.access_token(ref, rejected="private_access") == "replacement"


def test_recoverable_and_invalid_refresh(monkeypatch):
    ref = register(monkeypatch, expires_in=1)
    monkeypatch.setattr(oauth, "request", Mock(side_effect=[(503, {}), (400, {"error": "invalid_grant"})]))
    with pytest.raises(NetworkError):
        session.access_token(ref)
    assert session.snapshot()[2]
    with pytest.raises(ProviderSessionError, match="заново"):
        session.access_token(ref)
    assert not session.snapshot()[2]
    assert "private_" not in session._path().read_text()
    assert session._read()["accounts"][ref]["client_id"] == "issued"


def test_scoped_model_catalog_and_logout(monkeypatch):
    ref = register(monkeypatch)
    request = Mock(return_value=(200, catalog()))
    monkeypatch.setattr(oauth, "request", request)
    session.refresh_models(ref)
    assert request.call_args.args[:2] == ("GET", "https://api.openai.com/v1/models")
    assert request.call_args.kwargs["headers"]["Authorization"] == "Bearer private_access"
    models = session.snapshot()[3]
    assert list(models) == ["First (ChatGPT)", "Second (ChatGPT)"]
    assert models["First (ChatGPT)"]["context_length"] == 32000
    with pytest.raises(ProviderSessionError):
        session.access_token(ref, model="hidden")
    other = register(monkeypatch, "second")
    assert not session.snapshot()[3]
    with pytest.raises(ProviderSessionError):
        session.access_token(ref, model="one")
    session.select(ref)
    assert session.snapshot()[3] == models
    request.side_effect = [(200, {"issuer": oauth.ISSUER, "revocation_endpoint": oauth.ISSUER + "/revoke"}), (200, {})]
    session.sign_out(ref)
    assert request.call_args.args[:2] == ("POST", oauth.ISSUER + "/revoke")
    assert request.call_args.kwargs["data"]["token"] == "private_refresh"
    assert not session.snapshot()[2] and not session.snapshot()[3]
    assert session._read()["accounts"][other]["refresh_token"] == "private_refresh"


class _Response:
    def __init__(self, status, events=(), error=None):
        self.status = status
        self.error = error

        async def stream():
            for event in events:
                yield b"data: " + json.dumps(event).encode() + b"\n"
        self.content = stream()

    async def json(self, **kwargs):
        return self.error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


def handler(monkeypatch, *responses, task="epub"):
    ref = register(monkeypatch)
    monkeypatch.setattr(oauth, "request", Mock(return_value=(200, catalog())))
    session.refresh_models(ref)
    worker = SimpleNamespace(
        model_id="one", chatgpt_plan_account=ref, provider_config={"is_async": True},
        prompt_builder=SimpleNamespace(system_instruction="Правила"), temperature=0.2,
        get_debug_operation_context=lambda: {"task_type": task},
    )
    client = ChatGPTPlanApiHandler(worker)
    client._get_or_create_session_internal = AsyncMock(return_value=SimpleNamespace(post=Mock(side_effect=responses)))
    client._debug_record_request = Mock()
    client._debug_record_response = Mock()
    client._remember_token_usage = Mock()
    return client


def completed():
    return _Response(200, [
        {"type": "response.output_text.delta", "delta": "черновик"},
        {"type": "response.completed", "response": {
            "status": "completed", "usage": {"input_tokens": 25, "output_tokens": 15, "total_tokens": 40},
            "output": [
                {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "скрыто"}]},
                {"type": "message", "content": [{"type": "output_text", "text": "перевод"}]},
            ],
        }},
    ])


@pytest.mark.parametrize("task", ["epub", "epub_batch", "epub_chunk", "raw_text_translation"])
def test_translation_only_stream(monkeypatch, task):
    client = handler(monkeypatch, completed(), task=task)
    result = asyncio.run(client.call_api("глава", "", use_stream=False, max_output_tokens=5, debug=True))
    assert result == "перевод"
    post = client._get_or_create_session_internal.return_value.post
    assert post.call_args.args == ("https://api.openai.com/v1/responses",)
    assert post.call_args.kwargs["json"] == {
        "input": [{"role": "user", "content": "глава"}], "instructions": "Правила",
        "model": "one", "stream": True, "store": False,
    }
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer private_access"
    assert post.call_args.kwargs["allow_redirects"] is False
    assert "private_" not in repr(client._debug_record_request.call_args)
    client._remember_token_usage.assert_called_once_with(25, 15, 40, None, None)


def test_no_glossary_or_unapproved_requests(monkeypatch):
    client = handler(monkeypatch, task="glossary_batch_task")
    with pytest.raises(ProviderSessionError):
        asyncio.run(client.call_api("глава", ""))
    client.worker.get_debug_operation_context = lambda: {"task_type": "epub"}
    client.worker.chatgpt_plan_account = None
    with pytest.raises(ProviderSessionError):
        asyncio.run(client.call_api("глава", ""))
    client._get_or_create_session_internal.assert_not_called()


@pytest.mark.parametrize("level", ["LOW", "MEDIUM", "high", " XHIGH ", "MAX"])
def test_thinking_sends_only_selected_responses_effort(monkeypatch, level):
    client = handler(monkeypatch, completed())
    client.worker.thinking_enabled = True
    client.worker.thinking_level = level
    client.worker.thinking_budget = 4096
    asyncio.run(client.call_api("глава", ""))
    sent = client._get_or_create_session_internal.return_value.post.call_args.kwargs["json"]
    assert sent["reasoning"] == {"effort": level.strip().lower()}
    assert "reasoning_effort" not in sent and "thinking_budget" not in sent


@pytest.mark.parametrize("tier", ["priority", "ultrafast"])
def test_speed_and_low_are_independent_on_batch_requests(monkeypatch, tier):
    client = handler(monkeypatch, completed(), task="epub_batch")
    client.worker.thinking_enabled = True
    client.worker.thinking_level = "LOW"
    client.worker.chatgpt_plan_service_tiers = {"one": tier, "two": "priority"}
    asyncio.run(client.call_api("глава", "пакет"))
    sent = client._get_or_create_session_internal.return_value.post.call_args.kwargs["json"]
    assert sent["service_tier"] == tier
    assert sent["reasoning"] == {"effort": "low"}


def test_speed_follows_actual_model_and_not_another_models_setting(monkeypatch):
    client = handler(monkeypatch, completed())
    client.worker.chatgpt_plan_service_tiers = {"two": "priority"}
    asyncio.run(client.call_api("глава", "пакет"))
    sent = client._get_or_create_session_internal.return_value.post.call_args.kwargs["json"]
    assert "service_tier" not in sent


def test_missing_speed_stops_before_charging(monkeypatch):
    client = handler(monkeypatch, completed())
    client.worker.model_id = "two"
    client.worker.chatgpt_plan_service_tiers = {"two": "ultrafast"}
    with pytest.raises(ProviderSessionError, match="скорость недоступна"):
        asyncio.run(client.call_api("глава", "пакет"))
    client._get_or_create_session_internal.return_value.post.assert_not_called()


@pytest.mark.parametrize("streaming", [True, False])
def test_unavailable_speed_fails_once_even_inside_stream(monkeypatch, streaming):
    error = {"error": {"code": "subscription_sharing_unsupported_capability", "param": "service_tier"}}
    response = _Response(200, [{"type": "response.failed", "response": error}]) if streaming else _Response(400, error=error)
    client = handler(monkeypatch, response)
    client.worker.chatgpt_plan_service_tiers = {"one": "ultrafast"}
    with pytest.raises(ProviderSessionError, match="скорость"):
        asyncio.run(client.call_api("глава", "пакет"))
    assert client._get_or_create_session_internal.return_value.post.call_count == 1


def test_log_distinguishes_requested_and_reported_values(monkeypatch):
    stream = _Response(200, [
        {"type": "response.output_text.delta", "delta": "перевод"},
        {"type": "response.completed", "response": {
            "status": "completed", "model": "one", "reasoning": {"effort": "medium"}, "service_tier": "default",
        }},
    ])
    client = handler(monkeypatch, stream, task="epub_batch")
    client.worker._post_event = Mock()
    client.worker.chatgpt_plan_service_tiers = {"one": "priority"}
    client.worker.thinking_enabled = True
    client.worker.thinking_level = "LOW"
    assert asyncio.run(client.call_api("текст книги", "пакет")) == "перевод"
    requested, received = [call.args[1]["message"] for call in client.worker._post_event.call_args_list]
    assert "Thinking LOW" in requested and "скорость Fast" in requested
    assert "Thinking MEDIUM" in received and "скорость обычная" in received
    assert "до первого текста" in received
    assert not any(secret in requested + received for secret in ("текст книги", "перевод", "private_access"))


def test_missing_server_fields_do_not_echo_the_request(monkeypatch):
    client = handler(monkeypatch, completed())
    client.worker._post_event = Mock()
    client.worker.thinking_enabled = True
    client.worker.thinking_level = "LOW"
    client.worker.chatgpt_plan_service_tiers = {"one": "ultrafast"}
    asyncio.run(client.call_api("глава", "пакет"))
    line = client.worker._post_event.call_args.args[1]["message"]
    assert "Thinking не указан" in line and "скорость не указана" in line


@pytest.mark.parametrize(("enabled", "level"), [(False, "HIGH"), (True, None), (True, "")])
def test_thinking_default_leaves_effort_to_model(monkeypatch, enabled, level):
    client = handler(monkeypatch, completed())
    client.worker.thinking_enabled = enabled
    client.worker.thinking_level = level
    asyncio.run(client.call_api("глава", ""))
    sent = client._get_or_create_session_internal.return_value.post.call_args.kwargs["json"]
    assert "reasoning" not in sent


@pytest.mark.parametrize(("model", "level"), [("one", "persistent"), ("one", "ultra"), ("two", "high")])
def test_incompatible_effort_stops_before_generation(monkeypatch, model, level):
    client = handler(monkeypatch, completed())
    client.worker.model_id = model
    client.worker.thinking_enabled = True
    client.worker.thinking_level = level
    with pytest.raises(ProviderSessionError, match="Thinking"):
        asyncio.run(client.call_api("глава", ""))
    client._get_or_create_session_internal.return_value.post.assert_not_called()


def test_server_effort_rejection_does_not_retry_or_downgrade(monkeypatch):
    client = handler(monkeypatch, _Response(400, error={"error": {"param": "reasoning.effort"}}))
    client.worker.thinking_enabled = True
    client.worker.thinking_level = "MAX"
    with pytest.raises(ProviderSessionError, match="Thinking MAX"):
        asyncio.run(client.call_api("глава", ""))
    assert client._get_or_create_session_internal.return_value.post.call_count == 1


def test_single_renewal_on_401(monkeypatch):
    client = handler(monkeypatch, _Response(401), completed())
    oauth.request.return_value = (200, tokens(access_token="renewed"))
    assert asyncio.run(client.call_api("глава", "")) == "перевод"
    post = client._get_or_create_session_internal.return_value.post
    assert post.call_count == 2 and post.call_args.kwargs["headers"]["Authorization"] == "Bearer renewed"


@pytest.mark.parametrize("status", [403, 429, 503])
def test_failure_never_exposes_server_response(monkeypatch, status):
    client = handler(monkeypatch, _Response(status, error={"detail": "private_access"}))
    with pytest.raises(NetworkError if status == 503 else ProviderSessionError) as caught:
        asyncio.run(client.call_api("глава", ""))
    assert "private_access" not in str(caught.value)
    assert client._get_or_create_session_internal.return_value.post.call_count == 1


@pytest.mark.parametrize(("events", "exc"), [
    ([], NetworkError),
    ([{"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
    }}], PartialGenerationError),
    ([{"type": "response.completed", "response": {
        "status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}],
    }}], ContentFilterError),
])
def test_incomplete_stream_not_returned_as_translation(monkeypatch, events, exc):
    client = handler(monkeypatch, _Response(200, [{"type": "response.output_text.delta", "delta": "часть"}, *events]))
    with pytest.raises(exc):
        asyncio.run(client.call_api("глава", ""))


def test_limit_mid_stream_requeues_and_stops(monkeypatch):
    client = handler(monkeypatch, _Response(200, [
        {"type": "response.output_text.delta", "delta": "часть"},
        {"type": "response.failed", "response": {"status": "failed", "error": {
            "code": "subscription_sharing_usage_limit_exceeded",
        }}},
    ]))

    async def translate(_task):
        return await client.call_api("глава", "")

    worker = SimpleNamespace(worker_id="worker", task_manager=Mock(), _post_event=Mock(), _execute_task=translate)
    task = (1, ("epub", "book.epub", "chapter.xhtml"))
    with pytest.raises(GracefulShutdownInterrupt):
        asyncio.run(UniversalWorker._process_single_task_with_retries(worker, task))
    assert worker.is_shutting_down
    worker.task_manager.task_requeued.assert_called_once_with("worker", task)
    worker.task_manager.task_failed_permanently.assert_not_called()
    worker._post_event.assert_any_call("soft_stop_requested", {"reason": oauth.LIMIT})
    assert oauth.USAGE_URL in str(worker._post_event.call_args_list)

    from gemini_translator.core.translation_engine import TranslationEngine
    engine = SimpleNamespace(
        session_id="session", is_session_finishing=False, is_soft_stopping=False, task_manager=Mock(),
        api_key_manager=Mock(), keys_map={"worker": "session_key"}, active_workers_map={"worker": worker},
        pending_launches=0, _check_if_session_finished=Mock(), bus=Mock(), _post_event=Mock(),
        _stop_timer=Mock(), _end_session=Mock(),
    )
    TranslationEngine._on_event_impl(engine, {
        "event": "soft_stop_requested", "source": "worker_worker", "session_id": "session",
        "data": {"reason": oauth.LIMIT},
    })
    assert engine.is_soft_stopping
    TranslationEngine._check_if_session_finished(engine)
    engine._end_session.assert_not_called()
    engine.active_workers_map.clear()
    TranslationEngine._check_if_session_finished(engine)
    engine._end_session.assert_called_once_with(oauth.LIMIT)


def test_real_epub_processor_saves_only_completed_translation(monkeypatch, tmp_path):
    """Local HTTP/SSE round trip through the worker's normal chapter and file pipeline."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from gemini_translator.core.worker_helpers.response_parser import ResponseParser
    from gemini_translator.core.worker_helpers.taskers.epub_single_file_processor import EpubSingleFileProcessor

    ref = register(monkeypatch)
    monkeypatch.setattr(oauth, "request", Mock(return_value=(200, catalog())))
    session.refresh_models(ref)
    book = tmp_path / "book.epub"
    with zipfile.ZipFile(book, "w") as archive:
        archive.writestr("ch.xhtml", "<html><body><p>The ship sailed into the harbour.</p></body></html>")
    requests_seen = []

    async def responses(request):
        requests_seen.append((request.headers.get("Authorization"), await request.json()))
        translation = "<body><p>Корабль вошёл в гавань.</p></body>"
        event = {"type": "response.completed", "response": {
            "model": "one", "reasoning": {"effort": "low"}, "service_tier": "ultrafast",
            "usage": {"input_tokens": 25, "output_tokens": 15, "output_tokens_details": {"reasoning_tokens": 0}},
            "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": translation}]}
            ],
        }}
        return web.Response(text="data: " + json.dumps(event) + "\n\n", content_type="text/event-stream")

    class Worker:
        debug_operation_context = UniversalWorker.debug_operation_context
        get_debug_operation_context = UniversalWorker.get_debug_operation_context
        chatgpt_plan_account = ref
        provider_config = config.api_providers_view()["chatgpt_plan"]
        api_provider_name = "chatgpt_plan"
        api_key = provider_config["placeholder_api_key"]
        model_id = "one"
        thinking_enabled = True
        thinking_level = "LOW"
        chatgpt_plan_service_tiers = {"one": "ultrafast"}
        is_cancelled = False
        output_folder = str(tmp_path / "translation")
        settings_manager = Mock()
        system_instruction = "Переведи на русский."
        context_manager = SimpleNamespace(prepare_html_for_translation=lambda text: text)
        prompt_builder = SimpleNamespace(
            system_instruction=system_instruction,
            _replace_media_with_placeholders=lambda text, return_maps=False: ({}, {}) if return_maps else text,
            prepare_for_api=lambda text, *args, **kwargs: (text, None, None),
        )
        _post_event = Mock()

    async def run():
        app = web.Application()
        app.router.add_post("/v1/responses", responses)
        async with TestServer(app) as server:
            monkeypatch.setattr(oauth, "RESOURCE", str(server.make_url("/v1")))
            worker = Worker()
            worker.response_parser = ResponseParser(worker, Mock(), prompt_builder=worker.prompt_builder)
            worker.api_handler_instance = ChatGPTPlanApiHandler(worker)
            try:
                task = (1, ("epub", str(book), "ch.xhtml"))
                return await EpubSingleFileProcessor(worker).execute(task, use_stream=False)
            finally:
                await worker.api_handler_instance._close_thread_session_internal()

    assert asyncio.run(run())[1:3] == (True, "SUCCESS")
    assert len(requests_seen) == 1
    auth, payload = requests_seen[0]
    assert auth == "Bearer private_access" and payload["instructions"] == Worker.system_instruction
    assert payload["reasoning"] == {"effort": "low"}
    assert payload["service_tier"] == "ultrafast"
    messages = [c.args[1]["message"] for c in Worker._post_event.call_args_list if c.args[0] == "log_message"]
    assert any("Thinking LOW" in line and "скорость Ultrafast" in line
               and "из них на рассуждение 0 ток." in line for line in messages)
    assert "The ship" in payload["input"][0]["content"]
    [translated] = (tmp_path / "translation").rglob("*_translated_chatgpt_plan.html")
    assert "Корабль вошёл в гавань." in translated.read_text(encoding="utf-8")
    assert "private_access" not in repr(Worker._post_event.call_args_list)
