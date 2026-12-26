"""Translation-only Responses client for Sign in with ChatGPT."""

import asyncio
import re
import time

from .. import chatgpt_oauth as oauth
from .. import chatgpt_session, token_usage
from ..base import BaseApiHandler
from ..config import CHATGPT_PLAN_SPEEDS, chatgpt_plan_service_tier
from ..errors import ContentFilterError, NetworkError, PartialGenerationError, ProviderSessionError
from ._responses import parse_responses_stream
from ._sse_stream import SSEStreamInterrupted


class ChatGPTPlanApiHandler(BaseApiHandler):
    def _log(self, message):
        post = getattr(self.worker, "_post_event", None)
        if callable(post):
            post("log_message", {"message": f"[ChatGPT] {message}"})

    async def call_api(self, prompt, log_prefix, allow_incomplete=False, use_stream=True, debug=False,
                       max_output_tokens=None):
        context = getattr(self.worker, "get_debug_operation_context", lambda: {})()
        task = context.get("task_type")
        if task not in {"epub", "epub_batch", "epub_chunk", "raw_text_translation"}:
            raise ProviderSessionError("Подписка ChatGPT подключена только для перевода глав и текста.")
        account = getattr(self.worker, "chatgpt_plan_account", None)
        model = self.worker.model_id
        if not account or not model:
            raise ProviderSessionError("Выберите модель и разрешите перевод по подписке ChatGPT.")
        payload = {
            "model": model,
            "input": [{"role": "user", "content": prompt}],
            "stream": True,
            "store": False,
        }
        instructions = self.worker.prompt_builder.system_instruction
        if instructions:
            payload["instructions"] = instructions
        service_tier = chatgpt_plan_service_tier(model, getattr(self.worker, "chatgpt_plan_service_tiers", None))
        if service_tier:
            payload["service_tier"] = service_tier
        effort = None
        if getattr(self.worker, "thinking_enabled", False):
            effort = str(getattr(self.worker, "thinking_level", None) or "").strip().lower() or None
            if effort:
                payload["reasoning"] = {"effort": effort}

        session = await self._get_or_create_session_internal(self.worker.provider_config.get("base_timeout", 1200))
        url = oauth.RESOURCE + "/responses"
        self._debug_record_request({"method": "POST", "url": url, "payload": payload})
        rejected = None
        for attempt in range(2):
            token = await asyncio.to_thread(
                chatgpt_session.access_token, account, self.proxy_settings, rejected=rejected,
                model=model, effort=effort, service_tier=service_tier,
            )
            if not attempt:
                self._log(f"{log_prefix} · запрос {model} · Thinking "
                          f"{effort.upper() if effort else 'по умолчанию'} · скорость "
                          f"{CHATGPT_PLAN_SPEEDS.get(service_tier, 'обычная')}")
            started = time.monotonic()
            async with session.post(
                url, json=payload, headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
                allow_redirects=False, read_bufsize=4 * 1024 * 1024,
            ) as response:
                if response.status == 200:
                    return await self._translation(response, task, log_prefix, started)
                try:
                    error = await response.json(content_type=None)
                except ValueError:
                    error = {}
                if not isinstance(error, dict):
                    error = {}
                if response.status == 401 and not attempt and oauth.error_code(error) != "subscription_sharing_invalid_user":
                    rejected = token
                    continue
                details = error.get("error")
                if effort and response.status == 400 and isinstance(details, dict) and details.get("param") in (
                    "reasoning", "reasoning.effort",
                ):
                    raise ProviderSessionError(
                        f"OpenAI отклонил уровень Thinking {effort.upper()} для {model}. "
                        "Обновите модели или снимите флажок Thinking для выбора по умолчанию."
                    )
                oauth.raise_api_error(response.status, error)

    async def _translation(self, response, task, log_prefix, started):
        # A handler can serve multiple overlapping chapters. Keep timings and settings local.
        metadata = {}
        try:
            content, finish, _ = await parse_responses_stream(
                response, False, self._remember_responses_usage, on_error=lambda event: oauth.raise_api_error(200, event),
                metadata=metadata,
            )
        except SSEStreamInterrupted as exc:
            if isinstance(exc.original_error, ProviderSessionError):
                raise exc.original_error from None
            # A partial raw translation can otherwise be accepted as a completed chapter.
            raise NetworkError("Поток ChatGPT оборвался до подтверждения результата.") from None
        except (ValueError, KeyError, TypeError):
            raise NetworkError("Не удалось прочитать ответ ChatGPT.") from None
        if finish == "content_filter":
            raise ContentFilterError("ChatGPT отклонил запрос на перевод.")
        if finish == "length":
            if task == "raw_text_translation":
                raise ProviderSessionError("Ответ ChatGPT не поместился. Уменьшите объём текста.")
            raise PartialGenerationError("Достигнут лимит ответа ChatGPT.", partial_text=content, reason="LENGTH")
        if not content.strip():
            raise NetworkError("ChatGPT вернул пустой перевод.")
        self._report_translation(log_prefix, started, metadata)
        self._debug_record_response(content, status="completed", extra=metadata)
        return content

    def _report_translation(self, log_prefix, started, metadata):
        # Use only what OpenAI returned. Never substitute a requested value for a missing echo.
        elapsed = time.monotonic() - started
        first = metadata.pop("first_text_at", None)
        metadata["duration_seconds"] = round(elapsed, 2)
        if first is not None:
            metadata["first_text_seconds"] = round(first - started, 2)
        for key in ("model", "reasoning_effort", "service_tier"):
            value = metadata.get(key)
            if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", value):
                metadata[key] = None
        tier = metadata["service_tier"]
        speed = {"default": "обычная", "fast": "Fast", **CHATGPT_PLAN_SPEEDS}.get(tier, tier)
        effort = metadata["reasoning_effort"]
        parts = [
            log_prefix, f"ответ {metadata['model'] or 'OpenAI'}",
            f"Thinking {effort.upper() if effort else 'не указан'}", f"скорость {speed or 'не указана'}",
        ]
        usage = token_usage.reported() or {}
        if "output_tokens" in usage:
            parts.append(f"выход {usage['output_tokens']} ток.")
        if "thinking_tokens" in usage:
            parts.append(f"из них на рассуждение {usage['thinking_tokens']} ток.")
        if first is not None:
            parts.append(f"до первого текста {first - started:.1f} с")
        parts.append(f"всего {elapsed:.1f} с")
        self._log(" · ".join(parts))
