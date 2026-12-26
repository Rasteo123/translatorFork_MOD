"""
Регресс для находки ui-widgets-a/bugs/1-auto-translate-summary-mixed-l.

_update_translation_profile_summary() сперва строит русский текст лимита пакета
(batch_text), а затем безусловно перезаписывает его английской версией той же
фразы, если batch_tokens > 0 либо унаследован общий лимит задачи. В заметках
при этом добавлялась ещё одна английская строка и бессмысленный мойибэйк-фильтр
"СЃРёРм". Тест проверяет, что после исправления сводка и заметки остаются
полностью на русском языке в обоих сценариях (свой лимит токенов и
унаследованный лимит задачи).
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import unittest

from PyQt6 import QtWidgets

from gemini_translator.ui.widgets.auto_translate_widget import AutoTranslateWidget


class _AutoTranslateSettingsManagerStub:
    def load_glossary_prompts(self):
        return {}

    def get_last_glossary_prompt_text(self):
        return ""

    def get_last_auto_translation_settings(self):
        return {}

    def get_last_auto_translation_preset_name(self):
        return None

    def load_auto_translation_presets(self):
        return {}

    def save_auto_translation_presets(self, presets):
        return True

    def save_last_auto_translation_settings(self, settings):
        return None

    def save_last_auto_translation_preset_name(self, name):
        return None


class TranslationProfileSummaryLanguageTests(unittest.TestCase):
    def setUp(self):
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.widget = AutoTranslateWidget(settings_manager=_AutoTranslateSettingsManagerStub())

    def tearDown(self):
        self.widget.deleteLater()

    def test_plan_auto_profile_uses_target_models_levels_and_default(self):
        from gemini_translator.api import config, chatgpt_session
        from gemini_translator.ui.dialogs.setup import InitialSetupDialog

        self.addCleanup(config.set_chatgpt_plan_models, {})
        config.set_chatgpt_plan_models(chatgpt_session._catalog({"models": [
            {"slug": "one", "visibility": "list", "supported_reasoning_levels": ["medium", "max"]},
            {"slug": "two", "visibility": "list", "service_tiers": [{"id": "priority"}],
             "supported_reasoning_levels": ["low", "high"],
             "default_reasoning_level": "low"},
        ]}))
        settings = {"model": "one (ChatGPT)", "thinking_enabled": True, "thinking_level": "MAX",
                    "chatgpt_plan_service_tiers": {"two": "priority"},
                    "chatgpt_plan_efforts": {"one": "max", "two": "high"}}
        self.widget.set_runtime_context(provider_id="chatgpt_plan", current_model_settings=settings)
        models = self.widget.model_override_combo
        models.setCurrentIndex(models.findData("two (ChatGPT)"))
        self.assertIn("two (ChatGPT) · Fast", self.widget.translation_summary_label.text())
        combo = self.widget.thinking_override_combo
        self.assertEqual([combo.itemData(i) for i in range(combo.count())],
                         ["inherit", "disabled", "level:low", "level:high"])
        self.assertIn("HIGH", combo.itemText(0))
        self.assertIn("По умолчанию (LOW)", combo.itemText(1))
        model = config.all_models_view()["two (ChatGPT)"]
        for mode, expected in (("inherit", "HIGH"), ("level:low", "LOW"), ("disabled", None)):
            result = settings.copy()
            InitialSetupDialog._apply_auto_thinking_override(
                None, result, {"enabled": True, "thinking_mode_override": mode}, model,
            )
            self.assertEqual(result["thinking_level"], expected)
            self.assertEqual(result["thinking_enabled"], bool(expected))

    def test_summary_stays_russian_when_batch_token_limit_set(self):
        # Свой лимит токенов пакета > 0 — раньше вторая ветка безусловно
        # перезаписывала русский batch_text английским "Batch limit: ...".
        self.widget.batch_tokens_spin.setValue(5000)
        self.widget._update_translation_profile_summary()

        summary = self.widget.translation_summary_label.text()
        notes = self.widget.translation_summary_note.text()

        self.assertIn("Лимит пакета", summary)
        self.assertNotIn("Batch limit", summary)
        self.assertNotIn("The token limit is used directly", notes)

    def test_summary_stays_russian_when_task_limit_inherited(self):
        # Общий лимит задачи > 0, свой лимит токенов не задан — раньше вторая
        # ветка (elif) тоже перезаписывала текст английской фразой
        # "Batch limit: inherited from common settings ...".
        self.widget.batch_tokens_spin.setValue(0)
        self.widget._current_task_size_limit = 12000
        self.widget._update_translation_profile_summary()

        summary = self.widget.translation_summary_label.text()

        self.assertIn("Лимит пакета: как в общих настройках", summary)
        self.assertNotIn("inherited from common settings", summary)

    def test_no_mojibake_filter_leftover_in_notes(self):
        # Мусорный фильтр "СЃРёРм" никогда ничего не отфильтровывал и не
        # должен встречаться в исходнике/поведении после исправления.
        self.widget.batch_tokens_spin.setValue(1000)
        self.widget._update_translation_profile_summary()
        notes = self.widget.translation_summary_note.text()
        self.assertNotIn("СЃРёРм", notes)


if __name__ == "__main__":
    unittest.main()
