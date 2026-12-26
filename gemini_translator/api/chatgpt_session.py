"""Local ChatGPT plan registrations. Never put this data in a translation project."""

import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from PyQt6.QtCore import QLockFile

from . import chatgpt_oauth as oauth
from .config import CHATGPT_PLAN_SPEEDS
from .errors import NetworkError, ProviderSessionError

_INVALID_REFRESH = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}
_NO_GRANT = "Разрешите TranslatorFork использовать подписку ChatGPT при входе."
# The plan catalog also lists agent modes like ultra and persistent. They aren't
# fixed reasoning.effort values for a text-only Responses request.
_RESPONSE_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


def _path():
    root = Path.home() / ".gemini_translator"
    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        root = Path(os.environ["LOCALAPPDATA"]) / "GeminiTranslator"
    return root / "chatgpt_plan" / "accounts.json"


def _read():
    try:
        state = json.loads(_path().read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("accounts"), dict) or not state.get("host"):
            raise ValueError
        if not isinstance(state.get("active"), str):
            raise ValueError
        for account in state["accounts"].values():
            if not isinstance(account, dict) or not account.get("client_id") or not account.get("subject"):
                raise ValueError
            models = account.get("models", {})
            if not isinstance(models, dict) or not all(isinstance(m, dict) and m.get("id") for m in models.values()):
                raise ValueError
            if account.get("access_token") and not (
                account.get("refresh_token") and isinstance(account.get("scopes"), list)
                and isinstance(account.get("expires"), (int, float))
                and isinstance(account.get("earliest"), (int, float))
            ):
                raise ValueError
        return state
    except FileNotFoundError:
        return {"host": uuid.uuid4().urn, "accounts": {}, "active": ""}
    except (OSError, ValueError):
        raise ProviderSessionError("Не удалось прочитать локальные настройки входа в ChatGPT.") from None


def _write(state):
    path = _path()
    # mkstemp uses an exclusive 0600 file on Unix. Replace the whole token set at once.
    fd, filename = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


@contextmanager
def _locked():
    """Reload inside the process-wide lock to avoid refreshing a rotated token twice."""
    path = _path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = QLockFile(str(path) + ".lock")
        lock.setStaleLockTime(0)
        if not lock.tryLock(30000):
            raise ProviderSessionError("Сессия ChatGPT занята. Повторите через минуту.")
        try:
            yield _read()
        finally:
            lock.unlock()
    except OSError:
        raise ProviderSessionError("Не удалось сохранить сессию ChatGPT. Проверьте права на папку настроек.") from None


def _clear_tokens(account):
    for key in ("access_token", "refresh_token", "id_token", "expires", "scopes", "models", "earliest"):
        account.pop(key, None)


def _save_tokens(account, data):
    scopes = data["scope"].split() if isinstance(data.get("scope"), str) else account.get("scopes", [])
    if not {oauth.PLAN_SCOPE, "resource.invoke"}.issubset(scopes):
        _clear_tokens(account)
        account["needs_consent"] = True
        return
    if (str(data.get("token_type", "")).lower() != "bearer"
            or not all(isinstance(data.get(k), str) and data[k] for k in ("access_token", "refresh_token"))
            or not isinstance(data.get("expires_in"), (int, float)) or data["expires_in"] <= 0):
        raise ProviderSessionError("OpenAI вернул неполные данные сессии. " + oauth.SIGN_IN_AGAIN)
    earliest = data.get("earliest_refresh_at")
    account.update(
        access_token=data["access_token"], refresh_token=data["refresh_token"],
        expires=time.time() + data["expires_in"], scopes=scopes, needs_consent=False,
        earliest=earliest if isinstance(earliest, (float, int)) else 0,
    )


def snapshot():
    """Return display data and opaque local account references only."""
    state = _read()
    selected = state.get("active", "")
    accounts = state["accounts"]
    current = accounts.get(selected, {})
    labels = {
        ref: f"{account.get('email') or 'ChatGPT'} · {ref[:6]}"
        for ref, account in accounts.items()
    }
    return selected, labels, bool(current.get("access_token")), current.get("models", {})


def sign_in(ref, open_browser, cancelled, proxy=None):
    with _locked() as state:
        previous = state["accounts"].get(ref, {})
        if ref and not previous:
            raise ProviderSessionError(oauth.SIGN_IN_AGAIN)
        _write(state)  # The host ID must survive cancelled and failed attempts.
    client_id, claims, data = oauth.authorize(state["host"], previous, open_browser, cancelled, proxy)
    with _locked() as state:
        if cancelled.is_set():
            raise ProviderSessionError("Вход в ChatGPT отменён.")
        accounts = state["accounts"]
        ref = ref or next((k for k, v in accounts.items() if v["client_id"] == client_id), uuid.uuid4().hex)
        if ref in accounts and accounts[ref]["subject"] != claims["sub"]:
            raise ProviderSessionError("Регистрация ChatGPT принадлежит другому аккаунту.")
        account = {
            "client_id": client_id, "subject": claims["sub"],
            "email": claims.get("email", ""), "id_token": data["id_token"],
        }
        _save_tokens(account, data)
        accounts[ref] = account
        state["active"] = ref
        _write(state)
        if account["needs_consent"]:
            raise ProviderSessionError(_NO_GRANT)
    return ref


def select(ref):
    with _locked() as state:
        if ref not in state["accounts"]:
            raise ProviderSessionError(oauth.SIGN_IN_AGAIN)
        state["active"] = ref
        _write(state)


def sign_out(ref, proxy=None):
    with _locked() as state:
        account = state["accounts"].get(ref)
        if not account:
            return
        refresh_token = account.get("refresh_token")
        _clear_tokens(account)
        _write(state)
    if refresh_token and not oauth.revoke(account["client_id"], refresh_token, proxy):
        raise ProviderSessionError("Локальный выход выполнен. Отзыв сессии не подтверждён. "
                                   "Отключите приложение в настройках ChatGPT.")


def _active(state, ref):
    if not ref or ref != state.get("active"):
        raise ProviderSessionError("Подтвердите выбранный аккаунт ChatGPT и запустите перевод заново.")
    account = state["accounts"].get(ref, {})
    if not account.get("access_token"):
        raise ProviderSessionError(oauth.SIGN_IN_AGAIN)
    if not {oauth.PLAN_SCOPE, "resource.invoke"}.issubset(account.get("scopes", [])):
        raise ProviderSessionError(_NO_GRANT)
    return account


def access_token(ref, proxy=None, *, rejected=None, model=None, effort=None, service_tier=None):
    """Call off the event loop. A concurrent caller may already have renewed access."""
    with _locked() as state:
        account = _active(state, ref)
        if model is not None:
            selected = next((m for m in account.get("models", {}).values() if m["id"] == model), None)
            if selected is None:
                raise ProviderSessionError("Обновите список моделей и выберите доступную модель ChatGPT.")
            if effort and (effort not in _RESPONSE_EFFORTS or effort not in selected.get("thinkingLevel", [])):
                raise ProviderSessionError("Уровень Thinking недоступен для этой модели ChatGPT. "
                                           "Обновите модели и выберите уровень заново.")
            if service_tier and (
                service_tier not in CHATGPT_PLAN_SPEEDS or service_tier not in selected.get("service_tiers", [])
            ):
                raise ProviderSessionError("Выбранная скорость недоступна для этой модели ChatGPT. "
                                           "Обновите модели и выберите скорость заново.")
        now = time.time()
        if (account["access_token"] != rejected and now < account["expires"]
                and (now < account["expires"] - 90 or now < account["earliest"])):
            return account["access_token"]
        status, data = oauth.token_request(
            account["client_id"], proxy, grant_type="refresh_token", refresh_token=account["refresh_token"],
        )
        if status != 200:
            if oauth.error_code(data) in _INVALID_REFRESH:
                _clear_tokens(account)
                _write(state)
                raise ProviderSessionError(oauth.SIGN_IN_AGAIN)
            if status >= 500 or status == 429:
                raise NetworkError("OpenAI временно не может обновить сессию ChatGPT.")
            raise ProviderSessionError("Не удалось обновить сессию ChatGPT. " + oauth.SIGN_IN_AGAIN)
        _save_tokens(account, data)
        _write(state)
        return _active(state, ref)["access_token"]


def _reasoning_options(entry):
    levels = []
    presets = entry.get("supported_reasoning_levels")
    if isinstance(presets, list):
        for preset in presets:
            value = preset.get("effort") if isinstance(preset, dict) else preset
            effort = value.strip().lower() if isinstance(value, str) else ""
            if effort in _RESPONSE_EFFORTS and effort not in levels:
                levels.append(effort)
    if not levels:
        return {"supports_reasoning_effort": False, "min_thinking_budget": False}
    options = {"supports_reasoning_effort": True, "thinkingLevel": levels}
    default = str(entry.get("default_reasoning_level") or "").strip().lower()
    if default in levels:
        options["default_reasoning_effort"] = default
    return options


def _service_tiers(entry):
    # The catalog describes Fast as service tier "priority" or speed alias "fast".
    # An explicit service_tiers list (even empty) takes precedence over legacy aliases.
    tiers = entry.get("service_tiers")
    if not isinstance(tiers, list):
        tiers = entry.get("additional_speed_tiers")
    available = set()
    if isinstance(tiers, list):
        for item in tiers:
            value = item.get("id") if isinstance(item, dict) else item
            if isinstance(value, str):
                tier = value.strip().lower()
                available.add("priority" if tier == "fast" else tier)
    return [tier for tier in CHATGPT_PLAN_SPEEDS if tier in available]


def _catalog(data):
    models = {}
    for entry in data.get("models") or []:
        if not isinstance(entry, dict) or entry.get("visibility") != "list":
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            continue
        label = f"{entry.get('display_name') or slug} (ChatGPT)"
        if label in models:
            label = f"{label} · {slug}"
        context = entry.get("context_window")
        models[label] = {
            "id": slug, "rpm": 6, "rpd": 0, "max_concurrent_requests": 1,
            "context_length": context if isinstance(context, int) and context > 0 else 128000,
            # Local chapter sizing hints only. These aren't supported request fields.
            "max_output_tokens": 16384, "needs_chunking": True,
            "service_tiers": _service_tiers(entry),
            **_reasoning_options(entry),
        }
    return models


def refresh_models(ref, proxy=None):
    token = access_token(ref, proxy)
    for attempt in range(2):
        status, data = oauth.request("GET", oauth.RESOURCE + "/models", proxy,
                                     headers={"Authorization": f"Bearer {token}"})
        if status == 401 and not attempt:
            token = access_token(ref, proxy, rejected=token)
            continue
        if status != 200:
            oauth.raise_api_error(status, data)
        break
    models = _catalog(data)
    with _locked() as state:
        account = _active(state, ref)
        account["models"] = models
        _write(state)
    if not models:
        raise ProviderSessionError("OpenAI не вернул доступных моделей. Проверьте доступ к подписке ChatGPT.")
