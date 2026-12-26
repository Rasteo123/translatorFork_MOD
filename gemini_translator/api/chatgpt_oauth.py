"""Sign in with ChatGPT for a locally hosted client, using the system browser."""

import base64
import hashlib
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import requests

from .errors import NetworkError, ProviderSessionError

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
USAGE_URL = "https://chatgpt.com/settings/usage"
REGISTER = "dynamic_agent_client"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
SIGN_IN_AGAIN = "Войдите в ChatGPT заново в настройках модели."
LIMIT = f"Достигнут лимит приложения или подписки ChatGPT. Проверьте расход на {USAGE_URL}."


def request(method, url, proxy=None, **options):
    """Use only the application's proxy, never ambient netrc passwords or redirects."""
    with requests.Session() as session:
        session.trust_env = False
        if proxy and proxy.get("enabled"):
            kind = (proxy.get("type") or "SOCKS5").lower()
            scheme = {"socks5": "socks5h", "socks4": "socks4a"}.get(kind, kind)
            credentials = ""
            if proxy.get("user"):
                credentials = quote(proxy["user"], safe="") + ":" + quote(proxy.get("pass") or "", safe="") + "@"
            session.proxies["https"] = f"{scheme}://{credentials}{proxy.get('host')}:{proxy.get('port')}"
        try:
            response = session.request(method, url, allow_redirects=False, timeout=(8, 20), **options)
        except requests.RequestException:
            raise NetworkError("Нет связи с OpenAI. Проверьте сеть и настройки прокси.") from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        return response.status_code, data if isinstance(data, dict) else {}


def error_code(data):
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) else error or data.get("code")
    return code if isinstance(code, str) else ""


def raise_api_error(status, data):
    """Do not propagate raw response bodies or HTTP headers to debug logs."""
    code = error_code(data)
    if code == "subscription_sharing_usage_limit_exceeded" or status == 429:
        raise ProviderSessionError(LIMIT)
    if status == 401 or code == "subscription_sharing_invalid_user":
        raise ProviderSessionError(SIGN_IN_AGAIN)
    details = data.get("error")
    param = details.get("param") if isinstance(details, dict) else data.get("param")
    if param == "service_tier" and status in (200, 400, 403, 422):
        raise ProviderSessionError("OpenAI отклонил выбранную скорость. Обновите список моделей "
                                   "или выберите обычную скорость для этой модели ChatGPT.")
    if status == 403 or code in (
        "subscription_sharing_user_not_eligible", "chatpass_v2_scope_not_authorized",
        "chatpass_v2_invalid_authorization_context", "subscription_sharing_route_not_supported",
    ):
        raise ProviderSessionError("OpenAI не разрешил доступ. Проверьте разрешения, регион и доступность подписки.")
    if status >= 500 or status == 408 or code in (
        "server_error", "subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
    ):
        raise NetworkError("Сервис ChatGPT временно недоступен. Повторите позже.")
    if status == 404 or code in ("model_not_found", "subscription_sharing_unsupported_capability"):
        raise ProviderSessionError("Модель или параметр недоступны по подписке. Обновите список моделей ChatGPT.")
    if status == 200:
        raise ProviderSessionError("ChatGPT прервал генерацию. Проверьте модель и размер главы.")
    raise ProviderSessionError(f"ChatGPT отклонил запрос (код {status}). Проверьте модель и размер главы.")


def _authorize_in_browser(params, open_browser, cancelled):
    """One loopback listener per attempt. Never log the callback URI or its query."""
    result = {}

    class Callback(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *args):
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            values = parse_qs(query, keep_blank_values=True)
            if (self.headers.get("Host") != address or path != "/auth/callback"
                    or values.get("state") != [params["state"]]
                    or values.get("iss", [ISSUER]) != [ISSUER]
                    or any(len(v) != 1 for v in values.values())):
                self.send_error(400)
                return
            result.update({k: v[0] for k, v in values.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write("Вернитесь в TranslatorFork. Это окно можно закрыть.".encode())

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 0.25
        address = f"127.0.0.1:{server.server_port}"
        params["redirect_uri"] = f"http://{address}/auth/callback"
        open_browser(f"{ISSUER}/api/accounts/authorize?{urlencode(params)}")
        deadline = time.monotonic() + 600
        while not result:
            if cancelled.is_set():
                raise ProviderSessionError("Вход в ChatGPT отменён.")
            if time.monotonic() >= deadline:
                raise ProviderSessionError("Истекло время ожидания входа в ChatGPT. Попробуйте ещё раз.")
            server.handle_request()
    if "error" in result or not result.get("code"):
        raise ProviderSessionError("Вход в ChatGPT отменён или разрешение не выдано.")
    return result


def _identity(id_token, client_id, nonce, proxy):
    import jwt

    status, jwks = request("GET", ISSUER + "/.well-known/jwks.json", proxy)
    if status != 200:
        raise NetworkError("Не удалось получить ключи проверки подписи OpenAI.")
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError
        key = jwt.PyJWKSet.from_dict(jwks)[header["kid"]]
        claims = jwt.decode(
            id_token, key.key, algorithms=["RS256"], issuer=ISSUER, audience=client_id,
            options={"require": ["iss", "aud", "exp", "sub", "nonce"]},
        )
        if (claims["nonce"] != nonce or not claims["sub"]
                or claims.get("azp", client_id) != client_id):
            raise ValueError
        return claims
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise ProviderSessionError("Не удалось подтвердить личность при входе в ChatGPT.") from None


def token_request(client_id, proxy, **fields):
    return request("POST", ISSUER + "/api/accounts/oauth/token", proxy, data={
        "client_id": client_id, "resource": RESOURCE, **fields,
    })


def authorize(host_id, previous, open_browser, cancelled, proxy):
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {
        "response_type": "code", "client_id": previous.get("client_id", REGISTER),
        "ext_agent_host_id": host_id, "resource": RESOURCE, "scope": SCOPES,
        "state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
        "code_challenge_method": "S256", "code_challenge": challenge,
    }
    if not previous:
        params["agent_name_hint"] = "TranslatorFork MOD"
    elif previous.get("id_token"):
        params["id_token_hint"] = previous["id_token"]
    if previous.get("needs_consent"):
        params["prompt"] = "consent"
    result = _authorize_in_browser(params, open_browser, cancelled)
    client_id = result.get("client_id", previous.get("client_id"))
    if (not client_id or client_id == REGISTER or cancelled.is_set()
            or (previous and client_id != previous["client_id"])):
        raise ProviderSessionError("Регистрацию TranslatorFork в ChatGPT подтвердить не удалось.")
    status, data = token_request(
        client_id, proxy, grant_type="authorization_code", code=result["code"],
        code_verifier=verifier, redirect_uri=params["redirect_uri"],
    )
    if status != 200:
        raise ProviderSessionError("OpenAI не принял код входа. Повторите вход в ChatGPT.")
    claims = _identity(data.get("id_token", ""), client_id, params["nonce"], proxy)
    if previous and claims["sub"] != previous["subject"]:
        raise ProviderSessionError("Выбран другой аккаунт ChatGPT. Добавьте его отдельно.")
    return client_id, claims, data


def revoke(client_id, refresh_token, proxy):
    for delay in (0, 1):
        try:
            if delay:
                time.sleep(delay)
            status, config = request("GET", ISSUER + "/.well-known/openid-configuration", proxy)
            endpoint = config.get("revocation_endpoint", "")
            if status >= 500:
                continue
            if (status != 200 or config.get("issuer") != ISSUER or not isinstance(endpoint, str)
                    or urlsplit(endpoint)[:2] != ("https", "auth.openai.com")):
                return False
            status, _ = request("POST", endpoint, proxy, data={
                "token": refresh_token, "token_type_hint": "refresh_token", "client_id": client_id,
            })
            if status < 500:
                return status == 200
        except NetworkError:
            continue
    return False
