import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from gemini_translator.api import config as api_config
from gemini_translator.api.factory import get_api_handler_class


class A6ApiProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        providers = api_config.api_providers_view()
        self.assertIn("a6api", list(providers))
        self.provider = providers["a6api"]

    def test_translation_models_are_visible_and_resolve_to_a6api(self):
        self.assertTrue(self.provider["visible"])
        self.assertTrue(api_config.provider_requires_api_key("a6api"))
        models = self.provider["models"]
        ids = {model["id"] for model in models.values()}
        self.assertEqual(len(ids), len(models))
        self.assertLessEqual({
            "deepseek-v4.1-flash", "DeepSeek-V4-Flash-0731", "gpt-6.3-astra",
            "claude-fable-5-2", "gemini-4-hydrogen", "glm-5.4", "qwen4-max",
            "kimi-k3.1-pro", "minimax-m4", "grok-4.7", "LongCat-2.0",
        }, ids)
        self.assertFalse(ids & {"gpt-image-2", "sora-2", "text-embedding-3-small"})

        registry = api_config.all_models_view()
        for name, model in models.items():
            with self.subTest(name=name):
                self.assertEqual(registry[name]["provider"], "a6api")
                self.assertEqual(registry[name]["id"], model["id"])

    async def test_translation_uses_a6api_endpoint_key_and_selected_model(self):
        worker = SimpleNamespace(
            provider_config=self.provider,
            model_config=self.provider["models"]["DeepSeek V4.1 Flash (A6API)"],
            prompt_builder=SimpleNamespace(system_instruction="Переведи на русский."),
        )
        handler = get_api_handler_class(self.provider["handler_class"])(worker)
        handler.setup_client(SimpleNamespace(api_key="test-key"))
        session = MagicMock()
        response = session.post.return_value.__aenter__.return_value
        response.status = 200
        response.json.return_value = {
            "choices": [{"message": {"content": "Привет"}, "finish_reason": "stop"}],
        }
        with patch.object(handler, "_get_or_create_session_internal", return_value=session):
            result = await handler.call_api("Hello", "test", use_stream=False)

        self.assertEqual(result, "Привет")
        request = session.post.call_args
        self.assertEqual(request.args[0], "https://api.a6api.vip/v1/chat/completions")
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(request.kwargs["json"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(request.kwargs["json"]["messages"], [
            {"role": "system", "content": "Переведи на русский."},
            {"role": "user", "content": "Hello"},
        ])
