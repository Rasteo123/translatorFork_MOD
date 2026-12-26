# -*- coding: utf-8 -*-

import asyncio
import json
import logging
import importlib.util
from copy import deepcopy
from pathlib import Path
import sys
import shutil
import os # <-- Добавляем импорт os
import threading
import time
from urllib.parse import quote, urlparse, urlunparse

from .model_config_schema import sanitize_model_config

# Предупреждения о конфигурации адресованы человеку: канал доводит их до окна
# лога, см. gemini_translator/utils/user_log.py.
_logger = logging.getLogger(__name__)


# requests нужен только для discovery локальных LM Studio/Ollama-совместимых
# моделей (редкий, не всегда включённый сценарий) — импортируем лениво при
# первом реальном обращении, а не на каждом старте приложения.
requests = None
_requests_import_attempted = False


def _ensure_requests_module():
    """Возвращает модуль requests, импортируя его не раньше первого вызова.

    Если атрибут requests уже установлен (например, тестом через
    patch.object(api_config, "requests", ...)), лениво-импорт не выполняется —
    подмена уважается как есть. Важно: подмена значением None НЕ означает
    «requests не установлен» — загрузчик всё равно попробует реальный импорт
    заново (requests is None ничем не отличается от исходного состояния).
    Чтобы смоделировать отсутствие модуля, выставляйте
    _requests_import_attempted = True вместе с requests = None."""
    global requests, _requests_import_attempted
    if requests is not None:
        return requests
    if _requests_import_attempted:
        return requests
    _requests_import_attempted = True
    try:
        import requests as _requests_module
    except Exception:
        _requests_module = None
    requests = _requests_module
    return requests


# [ARCH] URI для общей базы данных в оперативной памяти.
# mode=memory: данные живут только в RAM.
# cache=shared: позволяет разным потокам видеть одну и ту же базу данных.
SESSION_ID = os.path.basename(os.getcwd()).replace(" ", "_").replace(".", "_")
SHARED_DB_URI = f'file:{SESSION_ID}_vfm_session?mode=memory&cache=shared'

# --- ЭТАП 1: УНИВЕРСАЛЬНЫЕ ФУНКЦИИ ДЛЯ РАБОТЫ С ПУТЯМИ ---

def get_executable_dir() -> Path | None:
    """Возвращает путь к папке с .exe файлом, если приложение скомпилировано."""
    if getattr(sys, 'frozen', False):
        return Path(os.path.dirname(sys.executable))
    return None

def get_internal_resource_dir() -> Path | None:
    """Возвращает путь к временной папке _MEIPASS, если это one-file сборка."""
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        return Path(sys._MEIPASS)
    return None

def get_dev_project_root() -> Path:
    """Возвращает корень проекта в режиме разработки."""
    return Path(__file__).resolve().parents[2]

def get_resource_path(relative_path: str) -> Path:
    """
    Универсальная функция поиска ресурсов с приоритетом для гибридной сборки.
    1. Ищет ресурс рядом с .exe.
    2. Если не находит, ищет внутри .exe (во временной папке).
    3. Если это режим разработки, ищет относительно корня проекта.
    """
    # Сценарий 1: Приложение скомпилировано
    if getattr(sys, 'frozen', False):
        executable_dir = get_executable_dir()
        
        # Приоритет №1: Внешний файл (для гибридного режима)
        external_path = executable_dir / relative_path
        if external_path.exists():
            return external_path
            
        # Приоритет №2: Внутренний файл (для портативного режима)
        internal_dir = get_internal_resource_dir()
        if internal_dir:
            internal_path = internal_dir / relative_path
            if internal_path.exists():
                return internal_path
        
        # Если ничего не найдено, все равно возвращаем путь к внешнему файлу.
        # Вызывающий код должен будет обработать ошибку FileNotFoundError.
        return external_path

    # Сценарий 2: Режим разработки
    else:
        project_root = get_dev_project_root()
        return project_root / relative_path

_PROVIDERS_FILE = get_resource_path("config/api_providers.json")
_PROMPT_FILE = get_resource_path("config/default_prompt.txt")
_HYBRID_TRANSLATION_PROMPT_FILE = get_resource_path("config/default_prompt.hybrid.txt")
_BASIC_TRANSLATION_PROMPT_FILE = get_resource_path("config/default_basic_translation_prompt.txt")
_SHORT_BASIC_TRANSLATION_PROMPT_FILE = get_resource_path("config/default_basic_translation_prompt_short.txt")
_SEQUENTIAL_PROMPT_FILE = get_resource_path("config/default_sequential_prompt.txt")
_SYSTEM_TEXT_RULES_FILE = get_resource_path("config/system_text_rules.txt")
_GLOSSARY_PROMPT_FILE = get_resource_path("config/default_glossary_prompt.txt")
_GENRE_GLOSSARY_PROMPT_FILE = get_resource_path("config/default_genre_promt.txt")
_CORRECTION_PROMPT_FILE = get_resource_path("config/default_correction_prompt.txt")
_UNTRANSLATED_PROMPT_FILE = get_resource_path("config/default_untranslated_prompt.txt")
_MANUAL_TRANSLATION_PROMPT_FILE = get_resource_path("config/default_manual_translation_prompt.txt")
_WORD_EXCEPTIONS_FILE = get_resource_path("config/default_word_exceptions.txt")
_INTERNAL_PROMPTS_FILE = get_resource_path("config/internal_prompts.json")

_BASE_GLOSSARY_FILES = {
    "naruto": "config/base_glossaries/naruto.json",
    "warhammer": "config/base_glossaries/warhammer.json",
    "worm": "config/base_glossaries/worm.json",
    "xianxia": "config/base_glossaries/xianxia.json",
}
_BASE_GLOSSARY_DISPLAY_NAMES = {
    "naruto": "Фэндом: Наруто / Naruto",
    "warhammer": "Фандом: Вархаммер / Warhammer",
    "worm": "Фандом: Червь / Worm",
    "xianxia": "Базовый глоссарий сянься",
}

# Резервные встроенные конфиги на случай, если файлы не найдены
_DEFAULT_MODEL_NAME = "Gemini 3.5 Flash-Lite"
_DEFAULT_API_PROVIDERS_CONFIG = {
    "gemini": {
        "display_name": "Google Gemini (default)",
        "handler_class": "GeminiApiHandler",
        "is_async": False,
        "needs_warmup": False,
        "file_suffix": "_translated.html",
        "reset_policy": {"type": "daily", "timezone": "America/Los_Angeles", "reset_hour": 0, "reset_minute": 1},
        "models": {
            _DEFAULT_MODEL_NAME: {
                "id": "gemini-3.5-flash-lite",
                "rpm": 15,
                "tpm": 250000,
                "rpd": 500,
                "context_length": 230000,
                "needs_chunking": True,
                "max_concurrent_requests": 15,
                "max_output_tokens": 65536,
                "thinkingLevel": ["high", "medium", "low", "minimal"],
                "min_thinking_budget": "minimal",
            }
        },
    }
}
_DEFAULT_PROMPT_TEXT = """**I. РОЛЬ И ГЛАВНАЯ ЦЕЛЬ** (встроенный промпт) …"""
_DEFAULT_BASIC_TRANSLATION_PROMPT_TEXT = """Локализуй следующий Source Fragment на русский язык. Строго сохраняй HTML-теги, HTML-комментарии, атрибуты, числа и плейсхолдеры. Используй глоссарий для имён, титулов и терминов. Верни только финальный русский HTML-код.

<glossary>
{glossary}
</glossary>

<source_text>
{text}
</source_text>"""
_DEFAULT_SEQUENTIAL_PROMPT_TEXT = """# SYSTEM PROTOCOL: SEQUENTIAL RUSSIAN LITERARY ADAPTATION

You are a professional literary translator into Russian.

Sequential mode is enabled. A previous translated chapter may be provided below as a locked reference for continuity. Use it only to preserve terminology, pronouns, names, tone, typography, dialogue rhythm, and narrative style. Do not summarize it, do not translate it again, and do not copy any unrelated content from it into the output.

<glossary>
{glossary}
</glossary>

<previous_chapter_reference>
{previous_chapter_reference}
</previous_chapter_reference>

<formatting_examples>
{format_examples}
</formatting_examples>

Translate only the current source fragment into literary Russian. Preserve HTML structure, comments, attributes, and media placeholders exactly. Return only raw HTML for the current fragment, with no markdown fences and no explanations.

<source_text>
{text}
</source_text>
"""
_DEFAULT_GLOSSARY_PROMPT_TEXT = """Проанализируй весь предоставленный текст …"""
_DEFAULT_WORD_EXCEPTIONS_TEXT = "# Пустой список исключений по умолчанию"
_DEFAULT_CORRECTION_PROMPT_TEXT = """Проанализируй представленный глоссарий…"""
_DISABLED_PROVIDER_IDS_ENV = "GT_DISABLED_PROVIDER_IDS"
_DEFAULT_MANUAL_TRANSLATION_PROMPT_TEXT = (
    "Переведи следующий текст на русский язык.\n"
    "Верни только чистый готовый перевод без HTML-тегов, без пояснений и без комментариев.\n\n"
    "{text}"
)

def _parse_csv_env_list(env_name: str) -> set[str]:
    raw_value = str(os.environ.get(env_name, "") or "").strip()
    if not raw_value:
        return set()
    return {item.strip() for item in raw_value.split(",") if item.strip()}


def _filter_disabled_providers(providers_config: dict) -> dict:
    disabled_provider_ids = _parse_csv_env_list(_DISABLED_PROVIDER_IDS_ENV)
    if not disabled_provider_ids:
        return providers_config

    removed_provider_ids = sorted(
        provider_id for provider_id in providers_config.keys()
        if provider_id in disabled_provider_ids
    )
    if removed_provider_ids:
        print(
            "[CONFIG INFO] Отключены провайдеры runtime-профиля: "
            + ", ".join(removed_provider_ids)
        )

    return {
        provider_id: provider_data
        for provider_id, provider_data in providers_config.items()
        if provider_id not in disabled_provider_ids
    }


def _load_providers_config():
    if _PROVIDERS_FILE.exists():
        try:
            with open(_PROVIDERS_FILE, 'r', encoding='utf-8') as f:
                return _filter_disabled_providers(json.load(f))
        except Exception:
            return _filter_disabled_providers(_DEFAULT_API_PROVIDERS_CONFIG)
    return _filter_disabled_providers(_DEFAULT_API_PROVIDERS_CONFIG)

def _load_default_prompt():
    if _PROMPT_FILE.exists():
        try:
            with open(_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_PROMPT_TEXT
    return _DEFAULT_PROMPT_TEXT

def _load_default_basic_translation_prompt():
    if _BASIC_TRANSLATION_PROMPT_FILE.exists():
        try:
            with open(_BASIC_TRANSLATION_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_BASIC_TRANSLATION_PROMPT_TEXT
    return _DEFAULT_BASIC_TRANSLATION_PROMPT_TEXT

def _load_short_basic_translation_prompt():
    if _SHORT_BASIC_TRANSLATION_PROMPT_FILE.exists():
        try:
            with open(_SHORT_BASIC_TRANSLATION_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_BASIC_TRANSLATION_PROMPT_TEXT
    return _DEFAULT_BASIC_TRANSLATION_PROMPT_TEXT

def _load_default_sequential_prompt():
    if _SEQUENTIAL_PROMPT_FILE.exists():
        try:
            with open(_SEQUENTIAL_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_SEQUENTIAL_PROMPT_TEXT
    return _DEFAULT_SEQUENTIAL_PROMPT_TEXT

def _load_system_text_rules():
    """Правила оформления системного текста LitRPG (флажок в режиме обработки)."""
    if _SYSTEM_TEXT_RULES_FILE.exists():
        try:
            with open(_SYSTEM_TEXT_RULES_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return ""
    return ""

def _load_default_glossary_prompt():
    if _GLOSSARY_PROMPT_FILE.exists():
        try:
            with open(_GLOSSARY_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_GLOSSARY_PROMPT_TEXT
    return _DEFAULT_GLOSSARY_PROMPT_TEXT

def _load_default_correction_prompt():
    if _CORRECTION_PROMPT_FILE.exists():
        try:
            with open(_CORRECTION_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_CORRECTION_PROMPT_TEXT
    return _DEFAULT_CORRECTION_PROMPT_TEXT

def _load_default_untranslated_prompt():
    if _UNTRANSLATED_PROMPT_FILE.exists():
        try:
            with open(_UNTRANSLATED_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return "Переведи следующий текст:"
    return "Переведи следующий текст:"
    
def _load_default_manual_translation_prompt():
    if _MANUAL_TRANSLATION_PROMPT_FILE.exists():
        try:
            with open(_MANUAL_TRANSLATION_PROMPT_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_MANUAL_TRANSLATION_PROMPT_TEXT
    return _DEFAULT_MANUAL_TRANSLATION_PROMPT_TEXT

def _load_default_word_exceptions():
    if _WORD_EXCEPTIONS_FILE.exists():
        try:
            with open(_WORD_EXCEPTIONS_FILE, 'r', encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            return _DEFAULT_WORD_EXCEPTIONS_TEXT
    return _DEFAULT_WORD_EXCEPTIONS_TEXT

def _load_internal_prompts():
    """
    Загружает скрытые промпты из JSON или возвращает дефолты.
    Поддерживает многострочность через списки строк в JSON.
    """
    defaults = {
        "glossary_context_simple": "--- КОНТЕКСТ ---\n",
        "glossary_context_full": "--- КОНТЕКСТ ---\n",
        "batch_instruction": "\n\n### ИНСТРУКЦИЯ\n Keep all `<!-- i -->` including the last one. ###\n```html\n{full_text_for_api}\n```\n",
        "glossary_output_examples": {"base": ["  \"Arthur\": { \"rus\": \"Артур\", \"note\": \"Персонаж; Мужчина; Имя склоняется (позвал Артура)\" }"]},
        "glossary_tag_explanation": {
            "_INTRO_TEXT_": "GLOSSARY GUIDE\nThe `i` (info) field contains critical commands. Decode them as follows:",
	        "HOMONYM/ОМОНИМ": "Context Switch. Choose the translation that matches the current condition.",
	        "GENDER INTRIGUE/ГЕНДЕРНАЯ ИНТРИГА": "Complex Gender Protocol. Follow sub-tags based on chapter context."
        },
        "translation_output_examples": {
            "base": [
                "Src: <p>\"Hello,\" he said.</p>\nTgt: <p>─ Привет, ─ сказал он.</p>",
                "Src: <p>'Thinking,' he thought.</p>\nTgt: <p>«Мысли», – подумал он.</p>",
                "Src: <p>[System: Alert]</p>\nTgt: <p>[Система: Тревога]</p>"
            ]
        },
        "completion_instruction": (
            "\n---\n"
            "### ЗАДАЧА: ДОПЕРЕВОД ПРЕРВАННОГО ОТВЕТА ###\n"
            "Верни только недостающую часть перевода.\n"
            "Не повторяй уже переведенный фрагмент и не начинай заново с начала чанка.\n"
            "Продолжай с первого незавершенного безопасного места, сохраняя HTML-структуру, теги и служебные маркеры.\n"
            "Если последний фрагмент оборван внутри предложения или блока, начни с ближайшего естественного продолжения, не дублируя хвост.\n"
            "\n--- УЖЕ ПЕРЕВЕДЕНО:\n"
            "```html\n"
            "{partial_translation}\n"
            "```\n"
            "---\n"
            "Верни только продолжение, без пояснений и без повтора уже готового текста.\n"
        ),
        "correction_prompts": {
            "intro": "Данные в блоках:",
            "block_descriptions": {
                "context": "Контекст.",
                "conflicts": "Конфликты.",
                "overlaps": "Наложения.",
                "patterns": "Паттерны.",
                "hidden": "Скрытые."
            },
            "format_instructions": {
                "json_intro": "Формат JSON:",
                "schemas": {
                    "input_with_notes": "`\"Оригинал\": { \"rus\": \"Перевод\", \"note\": \"Примечание\" }`",
                    "output_with_notes": "`{ \"Оригинал\": { \"rus\": \"Исправленный Перевод\", \"note\": \"Исправленное Примечание\" } }`",
                    "input_simple": "`\"Оригинал\": { \"rus\": \"Перевод\" }`",
                    "output_simple": "`{ \"Оригинал\": { \"rus\": \"Исправленный Перевод\" } }`"
                },
                "warning_hint": "Исправь WARNING.",
                "note_policy": "Сохраняй грамматику примечаний",
                "task_goal": "Верни JSON:"
            },
            "examples": {
                "with_notes": "{\"A\": {\"rus\": \"B\", \"note\": \"C\"}}",
                "simple": "{\"A\": {\"rus\": \"B\"}}"
            }
        }
    }
    
    loaded_data = {}
    if _INTERNAL_PROMPTS_FILE.exists():
        try:
            with open(_INTERNAL_PROMPTS_FILE, 'r', encoding='utf-8') as f:
                loaded_data = json.load(f)
        except Exception as e:
            print(f"####################\n####################\n[CONFIG ERROR] НЕ УДАЛОСЬ ЗАГРУЗИТЬ internal_prompts.json: {e}\n####################\n####################")
    # Объединяем загруженные данные с дефолтными
    for key, value in loaded_data.items():
        if key in defaults and isinstance(defaults[key], dict) and isinstance(value, dict):
             defaults[key].update(value)
        else:
             defaults[key] = value
    
    # --- МАГИЯ СКЛЕИВАНИЯ ---
    # Если значение — это список, превращаем его в строку
    for key, value in defaults.items():
        if isinstance(value, list):
            defaults[key] = "\n".join(value) # <--- разделитель \n
            
    return defaults


# --- ЭТАП 2: ГЛОБАЛЬНЫЕ ПЕРЕМЕННЫЕ-ХРАНИЛИЩА ---
_API_PROVIDERS = {}
_DEFAULT_PROMPT = ""
_DEFAULT_BASIC_TRANSLATION_PROMPT = ""
_SHORT_BASIC_TRANSLATION_PROMPT = ""
_DEFAULT_SEQUENTIAL_PROMPT = ""
_SYSTEM_TEXT_RULES = ""
_DEFAULT_GLOSSARY_PROMPT = ""
_DEFAULT_WORD_EXCEPTIONS = ""
_DEFAULT_CORRECTION_PROMPT = ""
_DEFAULT_UNTRANSLATED_PROMPT = ""
_DEFAULT_MANUAL_TRANSLATION_PROMPT = ""
_INTERNAL_PROMPTS = {}
_ALL_MODELS = {}
_PROVIDER_DISPLAY_MAP = {}
_ALL_TRANSLATED_SUFFIXES = []
_DYNAMIC_PROVIDER_MODELS = {}
_DYNAMIC_PROVIDER_MODELS_TS = {}
_CUSTOM_PROVIDER_MODELS = {}
# Модели, отклонённые проверкой при последней загрузке пользовательских настроек.
_CUSTOM_MODEL_VALIDATION_ERRORS = []
_DYNAMIC_PROVIDER_MODELS_LOCK = threading.Lock()
_LOCAL_MODEL_DISCOVERY_TTL_SECONDS = 15.0
_LOCAL_MODEL_DISCOVERY_TIMEOUT_SECONDS = 0.75
_LOCAL_MODEL_DISCOVERY_DISABLE_ENV = "GT_DISABLE_LOCAL_MODEL_DISCOVERY"

# --- ПАРАМЕТРЫ РАСЧЕТА ТОКЕНОВ И РАЗМЕРОВ ---
CHARS_PER_ASCII_TOKEN = 4.0
CHARS_PER_CYRILLIC_TOKEN = 2.2
MODEL_OUTPUT_SAFETY_MARGIN = 0.95
ALPHABETIC_EXPANSION_FACTOR = 1.6
CJK_EXPANSION_FACTOR = 3.5


# Пары (имя_модели, provider_1, provider_2), для которых уже залогировано
# предупреждение о коллизии — чтобы не спамить лог при каждом all_models(),
# но снова предупредить, если та же модель столкнётся с ДРУГИМ провайдером.
# Сбрасывается вместе с _COMPOSED_PROVIDERS_CACHE/_ALL_MODELS_VIEW_CACHE в
# _invalidate_composed_providers() — после изменения реестра коллизия имеет
# шанс попасть в лог заново.
_MODEL_NAME_COLLISION_WARNED = set()


def _build_all_models(providers_config: dict) -> dict:
    """Строит плоскую карту {display_name: {...,'provider':...}} по всем провайдерам.

    Ключ — только отображаемое имя модели: при совпадении имени у двух
    провайдеров запись, обработанная позже в порядке providers_config.items(),
    молча перезаписывала бы предыдущую. Это унаследованное поведение
    сохранено (менять формат ключа нельзя — от него зависит резолв модели по
    имени во множестве мест за пределами этого модуля), но коллизия больше не
    остаётся незамеченной: каждая пара провайдеров, столкнувшаяся на одном
    имени модели, один раз попадает в лог с указанием обоих провайдеров."""
    combined = {}
    for provider_id, provider_data in providers_config.items():
        for model_name, model_config in provider_data.get("models", {}).items():
            existing = combined.get(model_name)
            if existing is not None and existing.get('provider') != provider_id:
                warn_key = (model_name, existing.get('provider'), provider_id)
                if warn_key not in _MODEL_NAME_COLLISION_WARNED:
                    _MODEL_NAME_COLLISION_WARNED.add(warn_key)
                    _logger.warning(
                        "Модель '%s' объявлена у нескольких провайдеров ('%s' и '%s'); "
                        "в all_models()/all_models_view() останется только последняя "
                        "по порядку обхода — резолв по имени для другого провайдера "
                        "станет недоступен.",
                        model_name, existing.get('provider'), provider_id,
                    )
            combined[model_name] = {**model_config, 'provider': provider_id}
    return combined


def custom_model_validation_errors():
    """Модели, отклонённые при последней загрузке пользовательских настроек."""
    return deepcopy(_CUSTOM_MODEL_VALIDATION_ERRORS)


def _normalize_custom_provider_models(custom_provider_models) -> dict:
    global _CUSTOM_MODEL_VALIDATION_ERRORS
    _CUSTOM_MODEL_VALIDATION_ERRORS = []

    if not isinstance(custom_provider_models, dict):
        return {}

    normalized = {}
    for provider_id, models in custom_provider_models.items():
        provider_key = str(provider_id or "").strip()
        if not provider_key or not isinstance(models, dict):
            continue

        normalized_models = {}
        for display_name, model_config in models.items():
            model_name = str(display_name or "").strip()
            if not model_name:
                continue

            if isinstance(model_config, dict):
                next_config = deepcopy(model_config)
            else:
                next_config = {"id": str(model_config or "").strip()}

            model_id = str(next_config.get("id") or "").strip()
            if not model_id:
                model_id = model_name

            next_config["id"] = model_id

            # Данные ввёл человек: чиним здесь, иначе строка в поле лимита
            # доедет до воркера. Саму модель не выбрасываем — исчезнувшая из
            # списка модель выглядит как потеря данных, и объяснить её в
            # интерфейсе сейчас негде. Убираем только негодные поля.
            next_config, field_errors = sanitize_model_config(next_config)
            for field_error in field_errors:
                _CUSTOM_MODEL_VALIDATION_ERRORS.append({
                    "provider": provider_key,
                    "model": model_name,
                    "error": field_error,
                })
                _logger.warning(
                    "Пользовательская модель «%s» провайдера «%s»: %s. "
                    "Поле проигнорировано, применится значение провайдера.",
                    model_name, provider_key, field_error,
                )
            if not next_config:
                continue

            next_config["user_defined"] = True
            normalized_models[model_name] = next_config

        if normalized_models:
            normalized[provider_key] = normalized_models

    return normalized


def _compose_runtime_providers() -> dict:
    providers = deepcopy(_API_PROVIDERS)
    for provider_id, models in _DYNAMIC_PROVIDER_MODELS.items():
        if provider_id in providers and models is not None:
            providers[provider_id]["models"] = deepcopy(models)
    for provider_id, models in _CUSTOM_PROVIDER_MODELS.items():
        if provider_id not in providers or not isinstance(models, dict):
            continue
        merged_models = deepcopy(providers[provider_id].get("models", {}))
        merged_models.update(deepcopy(models))
        providers[provider_id]["models"] = merged_models
    return providers


_COMPOSED_PROVIDERS_CACHE = None
_ALL_MODELS_VIEW_CACHE = None


def _invalidate_composed_providers():
    global _COMPOSED_PROVIDERS_CACHE, _ALL_MODELS_VIEW_CACHE
    _COMPOSED_PROVIDERS_CACHE = None
    _ALL_MODELS_VIEW_CACHE = None
    _MODEL_NAME_COLLISION_WARNED.clear()


def set_custom_provider_models(custom_provider_models):
    global _CUSTOM_PROVIDER_MODELS, _ALL_MODELS
    _CUSTOM_PROVIDER_MODELS = _normalize_custom_provider_models(custom_provider_models)
    _invalidate_composed_providers()
    if _API_PROVIDERS:
        _ALL_MODELS = _build_all_models(_compose_runtime_providers())
    return custom_provider_models_snapshot()


def add_custom_provider_model(provider_id: str, display_name: str, model_config: dict):
    custom_models = custom_provider_models_snapshot()
    provider_key = str(provider_id or "").strip()
    model_name = str(display_name or "").strip()
    if not provider_key or not model_name:
        return custom_models

    provider_models = custom_models.setdefault(provider_key, {})
    provider_models[model_name] = deepcopy(model_config or {})
    return set_custom_provider_models(custom_models)


def custom_provider_models_snapshot():
    return deepcopy(_CUSTOM_PROVIDER_MODELS)


def _local_model_discovery_enabled() -> bool:
    return os.environ.get(_LOCAL_MODEL_DISCOVERY_DISABLE_ENV, "").strip() != "1"


def _normalize_http_root(url_text: str | None) -> str | None:
    raw_url = str(url_text or "").strip()
    if not raw_url:
        return None

    try:
        parsed = urlparse(raw_url)
    except Exception:
        return None

    if not parsed.scheme or not parsed.netloc:
        return None

    path = (parsed.path or "").rstrip("/")
    lowered_path = path.lower()
    for suffix in (
        "/v1/chat/completions",
        "/chat/completions",
        "/v1/completions",
        "/api/chat",
        "/api/generate",
        "/v1",
        "/api",
    ):
        if lowered_path.endswith(suffix):
            path = path[:-len(suffix)]
            break

    path = path.rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _join_http_path(root_url: str, suffix: str) -> str:
    parsed = urlparse(root_url)
    base_path = (parsed.path or "").rstrip("/")
    if suffix.startswith("/"):
        final_path = f"{base_path}{suffix}" if base_path else suffix
    else:
        final_path = f"{base_path}/{suffix}" if base_path else f"/{suffix}"
    return urlunparse((parsed.scheme, parsed.netloc, final_path, "", "", ""))


def _normalize_local_chat_url(url_text: str | None) -> str | None:
    root_url = _normalize_http_root(url_text)
    if not root_url:
        return None
    return _join_http_path(root_url, "/v1/chat/completions")


def _guess_local_endpoint_label(root_url: str) -> str:
    parsed = urlparse(root_url)
    host = (parsed.hostname or "").lower()
    port = parsed.port

    if port == 11434:
        return "Ollama"
    if port == 1234:
        return "LM Studio"
    if host in {"127.0.0.1", "localhost", "0.0.0.0"} and port:
        return f"Local {port}"
    return parsed.netloc or "Local"


def _iter_local_discovery_sources(provider_config: dict) -> list[dict]:
    ordered_sources: dict[str, dict] = {}

    def register_candidate(url_text: str | None, label: str | None = None):
        root_url = _normalize_http_root(url_text)
        if not root_url:
            return

        source_key = root_url.lower()
        resolved_label = str(label or "").strip() or _guess_local_endpoint_label(root_url)
        source_entry = {
            "root_url": root_url,
            "chat_url": _join_http_path(root_url, "/v1/chat/completions"),
            "label": resolved_label,
        }

        existing = ordered_sources.get(source_key)
        if not existing:
            ordered_sources[source_key] = source_entry
            return
        if resolved_label and existing.get("label", "").startswith("Local "):
            ordered_sources[source_key] = source_entry

    for endpoint in provider_config.get("discovery_endpoints", []) or []:
        if isinstance(endpoint, str):
            register_candidate(endpoint)
        elif isinstance(endpoint, dict):
            register_candidate(
                endpoint.get("root_url") or endpoint.get("base_url") or endpoint.get("chat_url"),
                endpoint.get("name"),
            )

    register_candidate(provider_config.get("base_url"))
    for model_config in provider_config.get("models", {}).values():
        if isinstance(model_config, dict):
            register_candidate(model_config.get("base_url"))

    return list(ordered_sources.values())


def _index_static_local_models(static_models: dict, provider_base_url: str | None) -> tuple[dict, dict]:
    by_model_and_url = {}
    by_model_id = {}

    for display_name, model_config in static_models.items():
        if not isinstance(model_config, dict):
            continue

        model_id = str(model_config.get("id") or "").strip()
        if not model_id:
            continue

        chat_url = _normalize_local_chat_url(model_config.get("base_url") or provider_base_url) or ""
        entry = {
            "display_name": display_name,
            "config": deepcopy(model_config),
            "chat_url": chat_url,
        }
        by_model_and_url[(model_id, chat_url.lower())] = entry
        by_model_id.setdefault(model_id, []).append(entry)

    return by_model_and_url, by_model_id


def _fetch_local_models_json(url: str) -> tuple[bool, object | None]:
    if _ensure_requests_module() is None:
        return False, None

    try:
        response = requests.get(url, timeout=_LOCAL_MODEL_DISCOVERY_TIMEOUT_SECONDS)
    except Exception:
        return False, None

    if response.status_code != 200:
        return False, None

    try:
        return True, response.json()
    except Exception:
        return False, None


def _post_local_models_json(url: str, payload: dict) -> tuple[bool, object | None]:
    if _ensure_requests_module() is None:
        return False, None

    try:
        response = requests.post(url, json=payload, timeout=_LOCAL_MODEL_DISCOVERY_TIMEOUT_SECONDS)
    except Exception:
        return False, None

    if response.status_code != 200:
        return False, None

    try:
        return True, response.json()
    except Exception:
        return False, None


_LOCAL_CONTEXT_LENGTH_KEYS = {
    "context_length",
    "context_window",
    "ctx_length",
    "max_context_length",
    "max_context_window",
    "max_position_embeddings",
    "n_ctx",
    "num_ctx",
}
_LOCAL_OUTPUT_TOKEN_LIMIT_KEYS = {
    "max_completion_tokens",
    "max_output_tokens",
    "max_response_tokens",
    "output_token_limit",
}
_LOCAL_DEFAULT_TEMPERATURE_KEYS = {
    "base_temperature",
    "default_temperature",
    "temperature",
}
_LOCAL_PARAMETERS_TEXT_KEYS = {
    "modelfile",
    "parameters",
    "template",
}


def _coerce_positive_int(value):
    if isinstance(value, bool) or value is None:
        return None

    try:
        if isinstance(value, str):
            normalized = value.strip().replace(" ", "").replace("_", "").replace(",", "")
            if not normalized.isdigit():
                return None
            number = int(normalized)
        else:
            number = int(value)
    except (TypeError, ValueError):
        return None

    return number if number > 0 else None


def _coerce_float(value):
    if isinstance(value, bool) or value is None:
        return None

    try:
        if isinstance(value, str):
            normalized = value.strip().replace(",", ".")
            if not normalized:
                return None
            number = float(normalized)
        else:
            number = float(value)
    except (TypeError, ValueError):
        return None

    return number


def _extract_positive_int_by_keys(payload, accepted_keys: set[str]):
    if isinstance(payload, dict):
        for raw_key, value in payload.items():
            key = str(raw_key).strip().lower().replace("-", "_")
            tail_key = key.rsplit(".", 1)[-1]
            if key in accepted_keys or tail_key in accepted_keys:
                number = _coerce_positive_int(value)
                if number is not None:
                    return number

        for value in payload.values():
            number = _extract_positive_int_by_keys(value, accepted_keys)
            if number is not None:
                return number

    elif isinstance(payload, list):
        for value in payload:
            number = _extract_positive_int_by_keys(value, accepted_keys)
            if number is not None:
                return number

    return None


def _extract_float_by_keys(payload, accepted_keys: set[str]):
    if isinstance(payload, dict):
        for raw_key, value in payload.items():
            key = str(raw_key).strip().lower().replace("-", "_")
            tail_key = key.rsplit(".", 1)[-1]
            if key in accepted_keys or tail_key in accepted_keys:
                number = _coerce_float(value)
                if number is not None:
                    return number

        for value in payload.values():
            number = _extract_float_by_keys(value, accepted_keys)
            if number is not None:
                return number

    elif isinstance(payload, list):
        for value in payload:
            number = _extract_float_by_keys(value, accepted_keys)
            if number is not None:
                return number

    return None


def _extract_parameters_text_blocks(payload) -> list[str]:
    blocks = []
    if isinstance(payload, dict):
        for raw_key, value in payload.items():
            key = str(raw_key).strip().lower().replace("-", "_")
            tail_key = key.rsplit(".", 1)[-1]
            if (key in _LOCAL_PARAMETERS_TEXT_KEYS or tail_key in _LOCAL_PARAMETERS_TEXT_KEYS) and isinstance(value, str):
                blocks.append(value)
            blocks.extend(_extract_parameters_text_blocks(value))
    elif isinstance(payload, list):
        for value in payload:
            blocks.extend(_extract_parameters_text_blocks(value))
    return blocks


def _extract_local_parameter_from_text(text: str, parameter_names: set[str]):
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].strip().lower().replace("-", "_")
        if name in parameter_names:
            return parts[1].strip().strip('"')
        if name == "parameter" and len(parts) >= 3:
            nested_name = parts[1].strip().lower().replace("-", "_")
            if nested_name in parameter_names:
                return parts[2].strip().strip('"')
    return None


def _extract_local_parameter_from_text_blocks(payload, parameter_names: set[str], coercer):
    for block in _extract_parameters_text_blocks(payload):
        value = _extract_local_parameter_from_text(block, parameter_names)
        if value is None:
            continue
        number = coercer(value)
        if number is not None:
            return number
    return None


def _extract_local_model_metadata(model_payload) -> dict:
    metadata = {}
    context_length = _extract_positive_int_by_keys(model_payload, _LOCAL_CONTEXT_LENGTH_KEYS)
    if context_length is None:
        context_length = _extract_local_parameter_from_text_blocks(
            model_payload,
            {"context_length", "context_window", "ctx_length", "n_ctx", "num_ctx"},
            _coerce_positive_int,
        )
    if context_length is not None:
        metadata["context_length"] = context_length

    max_output_tokens = _extract_positive_int_by_keys(model_payload, _LOCAL_OUTPUT_TOKEN_LIMIT_KEYS)
    if max_output_tokens is None:
        max_output_tokens = _extract_local_parameter_from_text_blocks(
            model_payload,
            {"max_completion_tokens", "max_output_tokens", "max_response_tokens"},
            _coerce_positive_int,
        )
    if max_output_tokens is not None:
        metadata["max_output_tokens"] = max_output_tokens

    default_temperature = _extract_float_by_keys(model_payload, _LOCAL_DEFAULT_TEMPERATURE_KEYS)
    if default_temperature is None:
        default_temperature = _extract_local_parameter_from_text_blocks(
            model_payload,
            {"temperature"},
            _coerce_float,
        )
    if default_temperature is not None:
        metadata["default_temperature"] = default_temperature

    return metadata


def _make_discovered_local_model_entry(model_id: str, model_payload=None) -> dict:
    entry = {"id": model_id}
    if isinstance(model_payload, dict):
        entry.update(_extract_local_model_metadata(model_payload))
    return entry


def _extract_model_entries_from_ollama_payload(payload) -> list[dict]:
    models = payload.get("models", []) if isinstance(payload, dict) else []
    discovered = []
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = item.get("model") or item.get("name") or item.get("id")
        if isinstance(model_id, str) and model_id.strip():
            discovered.append(_make_discovered_local_model_entry(model_id.strip(), item))
    return discovered


def _extract_model_entries_from_openai_payload(payload) -> list[dict]:
    if isinstance(payload, dict):
        models = payload.get("data", [])
    elif isinstance(payload, list):
        models = payload
    else:
        models = []
    discovered = []
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id") or item.get("model")
        if isinstance(model_id, str) and model_id.strip():
            discovered.append(_make_discovered_local_model_entry(model_id.strip(), item))
    return discovered


def _merge_discovered_local_model_entry(existing: dict | None, new_entry: dict) -> dict:
    merged = dict(existing or {})
    for key, value in new_entry.items():
        if key == "id":
            merged[key] = value
        elif value not in (None, "") and not merged.get(key):
            merged[key] = value
    return merged


def _discover_models_for_local_source(
    source: dict,
    include_details: bool = True,
) -> tuple[bool, list[dict]]:
    discovered_by_id = {}
    is_successful = False
    root_url = source.get("root_url")

    if not root_url:
        return False, []

    ok, payload = _fetch_local_models_json(_join_http_path(root_url, "/api/tags"))
    if ok:
        is_successful = True
        for model_entry in _extract_model_entries_from_ollama_payload(payload):
            model_id = model_entry.get("id")
            if model_id:
                discovered_by_id[model_id] = _merge_discovered_local_model_entry(
                    discovered_by_id.get(model_id),
                    model_entry,
                )

    ok, payload = _fetch_local_models_json(_join_http_path(root_url, "/v1/models"))
    if ok:
        is_successful = True
        for model_entry in _extract_model_entries_from_openai_payload(payload):
            model_id = model_entry.get("id")
            if model_id:
                discovered_by_id[model_id] = _merge_discovered_local_model_entry(
                    discovered_by_id.get(model_id),
                    model_entry,
                )

    ok, payload = _fetch_local_models_json(_join_http_path(root_url, "/api/v0/models"))
    if ok:
        is_successful = True
        for model_entry in _extract_model_entries_from_openai_payload(payload):
            model_id = model_entry.get("id")
            if model_id:
                discovered_by_id[model_id] = _merge_discovered_local_model_entry(
                    discovered_by_id.get(model_id),
                    model_entry,
                )

    if include_details:
        for model_id in list(discovered_by_id.keys()):
            ok, payload = _post_local_models_json(
                _join_http_path(root_url, "/api/show"),
                {"model": model_id},
            )
            if ok:
                discovered_by_id[model_id] = _merge_discovered_local_model_entry(
                    discovered_by_id.get(model_id),
                    _make_discovered_local_model_entry(model_id, payload),
                )
                continue

            quoted_model_id = quote(model_id, safe="")
            ok, payload = _fetch_local_models_json(
                _join_http_path(root_url, f"/v1/models/{quoted_model_id}")
            )
            if ok:
                discovered_by_id[model_id] = _merge_discovered_local_model_entry(
                    discovered_by_id.get(model_id),
                    _make_discovered_local_model_entry(model_id, payload),
                )
                continue

            ok, payload = _fetch_local_models_json(
                _join_http_path(root_url, f"/api/v0/models/{quoted_model_id}")
            )
            if ok:
                discovered_by_id[model_id] = _merge_discovered_local_model_entry(
                    discovered_by_id.get(model_id),
                    _make_discovered_local_model_entry(model_id, payload),
                )

    return is_successful, sorted(
        discovered_by_id.values(),
        key=lambda item: str(item.get("id") or "").casefold(),
    )


def _apply_discovered_local_model_metadata(model_config: dict, model_entry: dict) -> dict:
    model_config["server_discovered"] = True

    context_length = _coerce_positive_int(model_entry.get("context_length"))
    if context_length is not None:
        model_config["context_length"] = context_length

    max_output_tokens = _coerce_positive_int(model_entry.get("max_output_tokens"))
    if max_output_tokens is not None:
        model_config["max_output_tokens"] = max_output_tokens
    else:
        model_config.pop("max_output_tokens", None)

    default_temperature = _coerce_float(model_entry.get("default_temperature"))
    if default_temperature is not None:
        model_config["default_temperature"] = default_temperature

    return model_config


def _default_local_model_config(model_entry: dict, source: dict) -> dict:
    model_id = str(model_entry.get("id") or "").strip()
    config = {
        "id": model_id,
        "rpm": 1000,
        "needs_chunking": True,
        "max_concurrent_requests": 1,
        "base_url": source.get("chat_url"),
    }
    return _apply_discovered_local_model_metadata(config, model_entry)


def _build_local_model_entry(model_entry: dict, source: dict, static_by_model_and_url: dict, static_by_model_id: dict) -> tuple[str, dict]:
    model_id = str(model_entry.get("id") or "").strip()
    chat_url = str(source.get("chat_url") or "")
    match = static_by_model_and_url.get((model_id, chat_url.lower()))

    if match is None:
        candidates = static_by_model_id.get(model_id, [])
        if len(candidates) == 1:
            match = candidates[0]

    if match is not None:
        resolved_config = deepcopy(match["config"])
        resolved_config["id"] = model_id
        resolved_config["base_url"] = chat_url
        return match["display_name"], _apply_discovered_local_model_metadata(
            resolved_config,
            model_entry,
        )

    label = str(source.get("label") or "").strip()
    display_name = f"{model_id} ({label})" if label else model_id
    return display_name, _default_local_model_config(model_entry, source)


def _discover_local_provider_models(
    provider_config: dict,
    include_details: bool = True,
) -> dict:
    static_models = deepcopy(provider_config.get("models", {}))
    if not _local_model_discovery_enabled() or _ensure_requests_module() is None:
        return static_models

    discovery_sources = _iter_local_discovery_sources(provider_config)
    if not discovery_sources:
        return static_models

    static_by_model_and_url, static_by_model_id = _index_static_local_models(
        static_models,
        provider_config.get("base_url"),
    )
    discovered_models = {}
    successful_sources = 0

    for source in discovery_sources:
        is_successful, model_entries = _discover_models_for_local_source(
            source,
            include_details=include_details,
        )
        if not is_successful:
            continue

        successful_sources += 1
        for model_entry in model_entries:
            display_name, model_config = _build_local_model_entry(
                model_entry,
                source,
                static_by_model_and_url,
                static_by_model_id,
            )
            discovered_models[display_name] = model_config

    if successful_sources > 0:
        return discovered_models
    return static_models


def _provider_uses_dynamic_model_discovery(provider_id: str, provider_config: dict | None = None) -> bool:
    if provider_id == "local":
        return True
    provider_config = provider_config or _API_PROVIDERS.get(provider_id, {})
    return bool(provider_config.get("dynamic_model_discovery"))


CHATGPT_PLAN_SPEEDS = {"priority": "Fast", "ultrafast": "Ultrafast"}


def chatgpt_plan_service_tier(model_id, choices):
    """Select the speed of the actual request model, including auto-profile overrides."""
    tier = choices.get(model_id) if isinstance(choices, dict) else None
    return tier if isinstance(tier, str) and tier in CHATGPT_PLAN_SPEEDS else None


def chatgpt_plan_effort(model_config, efforts):
    """Look up a saved choice by model ID, ignoring levels removed by OpenAI."""
    if isinstance(efforts, dict):
        level = efforts.get(model_config.get("id"))
        if isinstance(level, str) and level.lower() in (model_config.get("thinkingLevel") or ()):
            return level.lower()
    return None


def set_chatgpt_plan_models(models: dict):
    """Publish only the selected account's models. OAuth stays outside project settings."""
    global _ALL_MODELS
    _ensure_configs_initialized()
    with _DYNAMIC_PROVIDER_MODELS_LOCK:
        if _DYNAMIC_PROVIDER_MODELS.get("chatgpt_plan") == models:
            return
        _DYNAMIC_PROVIDER_MODELS["chatgpt_plan"] = deepcopy(models)
        _invalidate_composed_providers()
        _ALL_MODELS = _build_all_models(_compose_runtime_providers())


def _refresh_dynamic_provider_models(provider_id: str, force: bool = False) -> dict:
    global _ALL_MODELS

    normalized_provider = str(provider_id or "").strip()
    provider_config = _API_PROVIDERS.get(normalized_provider, {})
    if not normalized_provider or not _provider_uses_dynamic_model_discovery(normalized_provider, provider_config):
        return {}

    with _DYNAMIC_PROVIDER_MODELS_LOCK:
        cached_models = _DYNAMIC_PROVIDER_MODELS.get(normalized_provider)
        cached_ts = _DYNAMIC_PROVIDER_MODELS_TS.get(normalized_provider, 0.0)
        now = time.time()

        if not force and cached_models is not None and (now - cached_ts) < _LOCAL_MODEL_DISCOVERY_TTL_SECONDS:
            return cached_models

        resolved_models = _discover_local_provider_models(
            provider_config,
            include_details=force,
        )
        _DYNAMIC_PROVIDER_MODELS[normalized_provider] = resolved_models
        _DYNAMIC_PROVIDER_MODELS_TS[normalized_provider] = now
        _invalidate_composed_providers()
        _ALL_MODELS = _build_all_models(_compose_runtime_providers())
        return resolved_models

# --- ЭТАП 3: ГЛАВНАЯ ФУНКЦИЯ-ИНИЦИАЛИЗАТОР ---
def initialize_configs():
    global _API_PROVIDERS, _DEFAULT_PROMPT, _DEFAULT_BASIC_TRANSLATION_PROMPT, _SHORT_BASIC_TRANSLATION_PROMPT, _DEFAULT_SEQUENTIAL_PROMPT, _SYSTEM_TEXT_RULES, _DEFAULT_GLOSSARY_PROMPT, _DEFAULT_CORRECTION_PROMPT, _DEFAULT_UNTRANSLATED_PROMPT, _DEFAULT_MANUAL_TRANSLATION_PROMPT, _DEFAULT_WORD_EXCEPTIONS, _ALL_MODELS, _PROVIDER_DISPLAY_MAP, _ALL_TRANSLATED_SUFFIXES, _INTERNAL_PROMPTS, _DYNAMIC_PROVIDER_MODELS, _DYNAMIC_PROVIDER_MODELS_TS
    
    print("[CONFIG INFO] Централизованная инициализация конфигураций…")
    _API_PROVIDERS = _load_providers_config()
    _DEFAULT_PROMPT = _load_default_prompt()
    _DEFAULT_BASIC_TRANSLATION_PROMPT = _load_default_basic_translation_prompt()
    _SHORT_BASIC_TRANSLATION_PROMPT = _load_short_basic_translation_prompt()
    _DEFAULT_SEQUENTIAL_PROMPT = _load_default_sequential_prompt()
    _SYSTEM_TEXT_RULES = _load_system_text_rules()
    _DEFAULT_GLOSSARY_PROMPT = _load_default_glossary_prompt()
    _DEFAULT_WORD_EXCEPTIONS = _load_default_word_exceptions()
    _DEFAULT_CORRECTION_PROMPT = _load_default_correction_prompt()
    _DEFAULT_UNTRANSLATED_PROMPT = _load_default_untranslated_prompt()
    _DEFAULT_MANUAL_TRANSLATION_PROMPT = _load_default_manual_translation_prompt()
    _INTERNAL_PROMPTS = _load_internal_prompts()
    _DYNAMIC_PROVIDER_MODELS = {}
    _DYNAMIC_PROVIDER_MODELS_TS = {}

    _API_PROVIDERS['dry_run'] = {
        "display_name": "Пробный запуск",
        "visible": False,
        "handler_class": "DryRunApiHandler",
        "file_suffix": "_dry_run.html",
        "reset_policy": {"type": "rolling", "duration_hours": 999},
        "models": {"dry-run-model": {"id": "dry-run-model", "rpm": 1000}}
    }
    
    _invalidate_composed_providers()
    _ALL_MODELS = _build_all_models(_compose_runtime_providers())
    _PROVIDER_DISPLAY_MAP = {
        p_data["display_name"]: p_id for p_id, p_data in _API_PROVIDERS.items()
    }
    _ALL_TRANSLATED_SUFFIXES = list(set(
        p.get("file_suffix", "_translated.html") for p in _API_PROVIDERS.values()
    ))
    print("[CONFIG INFO] Глобальные конфигурации успешно инициализированы.")

# --- ЭТАП 4: ПУБЛИЧНЫЕ ФУНКЦИИ-ГЕТТЕРЫ (стабильный API) ---
def _ensure_configs_initialized():
    if not _API_PROVIDERS:
        initialize_configs()

def api_providers():
    _ensure_configs_initialized()
    return deepcopy(api_providers_view())

def api_providers_view():
    """Кэшированный реестр провайдеров БЕЗ копирования. Только для чтения:
    мутация результата повредит глобальный кэш — для изменений берите
    api_providers()."""
    global _COMPOSED_PROVIDERS_CACHE
    _ensure_configs_initialized()
    if _COMPOSED_PROVIDERS_CACHE is None:
        _COMPOSED_PROVIDERS_CACHE = _compose_runtime_providers()
    return _COMPOSED_PROVIDERS_CACHE

def default_prompt():
    _ensure_configs_initialized()
    return _DEFAULT_PROMPT
def builtin_translation_prompt_variants():
    _ensure_configs_initialized()
    variants = {
        "Базовый перевод": _DEFAULT_BASIC_TRANSLATION_PROMPT,
        "сокращённый": _SHORT_BASIC_TRANSLATION_PROMPT,
    }
    try:
        if _HYBRID_TRANSLATION_PROMPT_FILE.exists():
            text = _HYBRID_TRANSLATION_PROMPT_FILE.read_text(encoding='utf-8').strip()
            if text:
                variants["Точный перевод (приоритет верности)"] = text
    except Exception:
        pass
    return variants
def default_sequential_prompt():
    _ensure_configs_initialized()
    return _DEFAULT_SEQUENTIAL_PROMPT
def system_text_rules():
    _ensure_configs_initialized()
    return _SYSTEM_TEXT_RULES
def default_glossary_prompt():
    _ensure_configs_initialized()
    return _DEFAULT_GLOSSARY_PROMPT
def builtin_glossary_prompt_variants():
    variants = {}
    try:
        if _GENRE_GLOSSARY_PROMPT_FILE.exists():
            text = _GENRE_GLOSSARY_PROMPT_FILE.read_text(encoding='utf-8').strip()
            if text:
                variants["builtin:genre_cultivation"] = {
                    "label": "Культивация / жанровый канонизатор",
                    "text": text,
                }
    except Exception:
        pass
    return variants
def default_correction_prompt():
    _ensure_configs_initialized()
    return _DEFAULT_CORRECTION_PROMPT

def default_untranslated_prompt():
    _ensure_configs_initialized()
    return _DEFAULT_UNTRANSLATED_PROMPT

def default_manual_translation_prompt():
    _ensure_configs_initialized()
    return _DEFAULT_MANUAL_TRANSLATION_PROMPT

def internal_prompts():
    _ensure_configs_initialized()
    return _INTERNAL_PROMPTS
def canonical_model_name(provider_id: str | None, model_name: str | None) -> str | None:
    """Resolve the old label only for an explicitly selected Arbz provider."""
    if provider_id == "arbz" and model_name == "Gemini 3.8 Flash":
        return "Gemini 3.8 Flash (Arbz / Qroute)"
    return model_name


def all_models():
    _ensure_configs_initialized()
    return _build_all_models(api_providers())

def resolve_legacy_model_name(models: dict, model_name: str) -> str:
    """Resolve a previous name or ID within the selected provider's catalog."""
    if model_name and model_name not in models:
        for name, model in models.items():
            if isinstance(model, dict) and model_name in (model.get("legacy_name"), model.get("legacy_id")):
                return name
    return model_name

def all_models_view():
    """Кэшированная карта моделей БЕЗ копирования. Только для чтения:
    вложенные структуры разделяются с реестром провайдеров — для изменений
    берите all_models()."""
    global _ALL_MODELS_VIEW_CACHE
    _ensure_configs_initialized()
    if _ALL_MODELS_VIEW_CACHE is None:
        _ALL_MODELS_VIEW_CACHE = _build_all_models(api_providers_view())
    return _ALL_MODELS_VIEW_CACHE

def provider_needs_dynamic_model_refresh(provider_id: str | None) -> bool:
    """True, если у провайдера динамический discovery и кэш моделей устарел.

    Лёгкая проверка без HTTP: GUI использует её, чтобы решить, запускать ли
    фоновое обновление (см. DynamicModelsRefresher), не блокируя поток."""
    _ensure_configs_initialized()
    normalized_provider = str(provider_id or "").strip()
    if not normalized_provider or not _provider_uses_dynamic_model_discovery(normalized_provider):
        return False
    if not _local_model_discovery_enabled() or _ensure_requests_module() is None:
        return False
    with _DYNAMIC_PROVIDER_MODELS_LOCK:
        if _DYNAMIC_PROVIDER_MODELS.get(normalized_provider) is None:
            return True
        cached_ts = _DYNAMIC_PROVIDER_MODELS_TS.get(normalized_provider, 0.0)
    return (time.time() - cached_ts) >= _LOCAL_MODEL_DISCOVERY_TTL_SECONDS

def ensure_dynamic_provider_models(provider_id: str | None, force: bool = False):
    _ensure_configs_initialized()
    normalized_provider = str(provider_id or "").strip()
    if normalized_provider and _provider_uses_dynamic_model_discovery(normalized_provider):
        _refresh_dynamic_provider_models(normalized_provider, force=force)
    if normalized_provider:
        return api_providers().get(normalized_provider, {})
    return api_providers()

def refresh_dynamic_models(provider_id: str | None = None):
    return ensure_dynamic_provider_models(provider_id, force=True)

def provider_display_map():
    _ensure_configs_initialized()
    return _PROVIDER_DISPLAY_MAP

def all_translated_suffixes():
    _ensure_configs_initialized()
    return _ALL_TRANSLATED_SUFFIXES
def default_word_exceptions():
    _ensure_configs_initialized()
    return _DEFAULT_WORD_EXCEPTIONS

def provider_requires_api_key(provider_id: str | None) -> bool:
    _ensure_configs_initialized()
    if not provider_id:
        return True
    provider_cfg = _API_PROVIDERS.get(provider_id, {})
    return provider_cfg.get("requires_api_key", True)

def provider_max_instances(provider_id: str | None) -> int | None:
    _ensure_configs_initialized()
    if not provider_id:
        return None
    provider_cfg = _API_PROVIDERS.get(provider_id, {})
    raw_value = provider_cfg.get("max_instances")
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None

def provider_placeholder_api_key(provider_id: str | None) -> str:
    _ensure_configs_initialized()
    normalized_provider = str(provider_id or "default").strip() or "default"
    provider_cfg = _API_PROVIDERS.get(normalized_provider, {})
    configured_value = str(provider_cfg.get("placeholder_api_key", "")).strip()
    if configured_value:
        return configured_value
    return f"__virtual_session__:{normalized_provider}"

def _deduplicate_paths(candidates: list[Path | None]) -> list[Path]:
    unique_paths = []
    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        try:
            normalized = candidate.resolve(strict=False)
        except Exception:
            normalized = Path(candidate)
        key = str(normalized).lower()
        if key in seen:
            continue
        seen.add(key)
        unique_paths.append(normalized)
    return unique_paths

def find_workascii_root() -> Path | None:
    dev_root = get_dev_project_root()
    executable_dir = get_executable_dir()
    internal_dir = get_internal_resource_dir()

    candidates = []
    for base in [executable_dir, internal_dir, dev_root, dev_root.parent]:
        if not base:
            continue
        candidates.extend([
            base / "work_ascii",
            base.parent / "work_ascii",
        ])

    for candidate in _deduplicate_paths(candidates):
        if candidate.exists() and candidate.is_dir():
            return candidate
    return None

def default_workascii_runtime_root() -> Path:
    candidates = [
        get_executable_dir(),
        get_internal_resource_dir(),
        get_dev_project_root(),
        find_workascii_root(),
    ]
    for candidate in _deduplicate_paths(candidates):
        if candidate.exists() and candidate.is_dir():
            return candidate
    return get_dev_project_root()

def default_workascii_profile_dir(workascii_root: str | Path | None = None) -> Path | None:
    root = Path(workascii_root) if workascii_root else default_workascii_runtime_root()
    if not root:
        return None

    candidates = [
        root / "chatgpt-profile-run",
        root / "output" / "chatgpt" / "profile",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]

def _python_playwright_driver_dir() -> Path | None:
    try:
        spec = importlib.util.find_spec("playwright")
    except Exception:
        spec = None
    if not spec or not spec.origin:
        return None
    driver_dir = Path(spec.origin).parent / "driver"
    if driver_dir.exists() and driver_dir.is_dir():
        return driver_dir
    return None

def find_playwright_package_root(workascii_root: str | Path | None = None) -> Path | None:
    root = Path(workascii_root) if workascii_root else None
    executable_dir = get_executable_dir()
    internal_dir = get_internal_resource_dir()
    dev_root = get_dev_project_root()
    driver_dir = _python_playwright_driver_dir()
    env_root = os.environ.get("PLAYWRIGHT_PACKAGE_ROOT")

    candidates = [
        (root / "playwright_runtime" / "package") if root else None,
        (executable_dir / "playwright_runtime" / "package") if executable_dir else None,
        (internal_dir / "playwright_runtime" / "package") if internal_dir else None,
        (dev_root / "playwright_runtime" / "package") if dev_root else None,
        (driver_dir / "package") if driver_dir else None,
        Path(env_root) if env_root else None,
        (root / "node_modules" / "playwright") if root else None,
    ]
    for candidate in _deduplicate_paths(candidates):
        if candidate.exists() and candidate.is_dir() and (candidate / "package.json").exists():
            return candidate
    return None

def _playwright_required_browser_cache_dirs(package_root: Path | None) -> list[str]:
    if not package_root:
        return []

    browsers_json = package_root / "browsers.json"
    if not browsers_json.exists():
        return []

    try:
        with open(browsers_json, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []

    cache_dir_names = {
        "chromium-headless-shell": "chromium_headless_shell",
    }
    required_names = {"chromium", "chromium-headless-shell"}
    required_dirs = []
    for browser in data.get("browsers", []):
        if not isinstance(browser, dict):
            continue
        browser_name = browser.get("name")
        revision = browser.get("revision")
        if browser_name not in required_names or not revision:
            continue
        cache_name = cache_dir_names.get(browser_name, browser_name)
        required_dirs.append(f"{cache_name}-{revision}")
    return required_dirs

def _playwright_browser_cache_matches_package(candidate: Path, package_root: Path | None) -> bool:
    required_dirs = _playwright_required_browser_cache_dirs(package_root)
    if not required_dirs:
        return True
    return all((candidate / required_dir).is_dir() for required_dir in required_dirs)

def _python_playwright_package_root() -> Path | None:
    driver_dir = _python_playwright_driver_dir()
    if not driver_dir:
        return None
    package_root = driver_dir / "package"
    if package_root.exists() and package_root.is_dir() and (package_root / "package.json").exists():
        return package_root
    return None

def find_playwright_browsers_path(
    workascii_root: str | Path | None = None,
    package_root: str | Path | None = None,
) -> Path | None:
    root = Path(workascii_root) if workascii_root else None
    executable_dir = get_executable_dir()
    internal_dir = get_internal_resource_dir()
    dev_root = get_dev_project_root()
    validation_package_root = (
        Path(package_root)
        if package_root
        else _python_playwright_package_root() or find_playwright_package_root(workascii_root)
    )
    env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    localappdata = os.environ.get("LOCALAPPDATA")
    try:
        home_dir = Path.home()
    except RuntimeError:
        home_dir = None

    candidates = [
        (root / "playwright_runtime" / "ms-playwright") if root else None,
        (root / "ms-playwright") if root else None,
        (executable_dir / "playwright_runtime" / "ms-playwright") if executable_dir else None,
        (internal_dir / "playwright_runtime" / "ms-playwright") if internal_dir else None,
        (dev_root / "playwright_runtime" / "ms-playwright") if dev_root else None,
        Path(env_root) if env_root else None,
        (Path(localappdata) / "ms-playwright") if localappdata else None,
        (home_dir / ".cache" / "ms-playwright") if home_dir else None,
        (home_dir / "Library" / "Caches" / "ms-playwright") if home_dir else None,
    ]
    for candidate in _deduplicate_paths(candidates):
        if (
            candidate.exists()
            and candidate.is_dir()
            and _playwright_browser_cache_matches_package(candidate, validation_package_root)
        ):
            return candidate
    return None

def find_node_executable(workascii_root: str | Path | None = None) -> Path | None:
    root = Path(workascii_root) if workascii_root else None
    which_node = shutil.which("node")
    env_node = os.environ.get("PLAYWRIGHT_NODEJS_PATH")
    executable_dir = get_executable_dir()
    internal_dir = get_internal_resource_dir()
    dev_root = get_dev_project_root()
    driver_dir = _python_playwright_driver_dir()

    candidates = []
    for executable_name in ("node.exe", "node"):
        candidates.extend([
            (root / "playwright_runtime" / executable_name) if root else None,
            (root / executable_name) if root else None,
            (executable_dir / "playwright_runtime" / executable_name) if executable_dir else None,
            (executable_dir / executable_name) if executable_dir else None,
            (internal_dir / "playwright_runtime" / executable_name) if internal_dir else None,
            (dev_root / "playwright_runtime" / executable_name) if dev_root else None,
            (dev_root / executable_name) if dev_root else None,
            (driver_dir / executable_name) if driver_dir else None,
        ])

    candidates.extend([
        (root / "node_modules" / ".bin" / "node") if root else None,
        Path(env_node) if env_node else None,
        Path(which_node) if which_node else None,
    ])

    for candidate in _deduplicate_paths(candidates):
        if candidate.exists() and candidate.is_file():
            return candidate
    return None

def configure_playwright_runtime() -> None:
    """Настраивает окружение для запуска Playwright: на Windows переключает
    политику event loop на Proactor (нужна Playwright'у), а также выставляет
    PLAYWRIGHT_BROWSERS_PATH/PLAYWRIGHT_NODEJS_PATH/PLAYWRIGHT_PACKAGE_ROOT
    из найденных путей (см. find_playwright_browsers_path/find_node_executable/
    find_playwright_package_root), если такие пути существуют на диске.

    Каноническая реализация (cluster-02 dedup): раньше эта функция была
    скопирована байт-в-байт под именами configure_ranobelib_playwright_runtime
    (main.py) и configure_playwright_runtime (qidian_rulate/workers.py) - оба
    места уже импортировали этот модуль как api_config, поэтому дубли удалены
    в пользу единственной реализации здесь.
    """
    if sys.platform == "win32" and hasattr(asyncio, "WindowsProactorEventLoopPolicy"):
        try:
            current_policy = asyncio.get_event_loop_policy()
        except Exception:
            current_policy = None
        if not isinstance(current_policy, asyncio.WindowsProactorEventLoopPolicy):
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    resolved_paths = {
        "PLAYWRIGHT_BROWSERS_PATH": find_playwright_browsers_path(),
        "PLAYWRIGHT_NODEJS_PATH": find_node_executable(),
        "PLAYWRIGHT_PACKAGE_ROOT": find_playwright_package_root(),
    }
    for env_name, resolved_path in resolved_paths.items():
        if not resolved_path:
            continue
        path_obj = Path(resolved_path)
        if path_obj.exists():
            os.environ[env_name] = str(path_obj)

def _discover_base_glossary_ids() -> list:
    glossary_dir = get_resource_path("config/base_glossaries")
    discovered = set(_BASE_GLOSSARY_FILES.keys())
    try:
        if glossary_dir.exists() and glossary_dir.is_dir():
            discovered.update(path.stem for path in glossary_dir.glob("*.json"))
    except Exception as e:
        print(f"[CONFIG WARN] Не удалось просканировать базовые глоссарии: {e}")
    return sorted(discovered)

def base_glossary_names():
    return {
        glossary_id: _BASE_GLOSSARY_DISPLAY_NAMES.get(
            glossary_id,
            glossary_id.replace("_", " ").replace("-", " ").title()
        )
        for glossary_id in _discover_base_glossary_ids()
    }

def load_base_glossary(name: str) -> list:
    relative_path = _BASE_GLOSSARY_FILES.get(name)
    if not relative_path:
        safe_name = Path(str(name)).name
        if not safe_name or safe_name != str(name):
            return []
        relative_path = f"config/base_glossaries/{safe_name}.json"

    glossary_path = get_resource_path(relative_path)
    if not glossary_path.exists():
        return []

    try:
        with open(glossary_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        print(f"[CONFIG ERROR] Не удалось загрузить базовый глоссарий '{name}': {e}")
        return []

    normalized = []
    if isinstance(data, dict):
        iterable = data.items()
        for original, value in iterable:
            if not isinstance(value, dict):
                continue
            rus = value.get('rus') or value.get('translation') or ""
            if not original or not rus:
                continue
            normalized.append({
                "original": str(original),
                "rus": str(rus),
                "note": str(value.get('note', "")),
            })
    elif isinstance(data, list):
        for value in data:
            if not isinstance(value, dict):
                continue
            original = value.get('original')
            rus = value.get('rus') or value.get('translation') or ""
            if not original or not rus:
                continue
            normalized.append({
                "original": str(original),
                "rus": str(rus),
                "note": str(value.get('note', "")),
            })

    return normalized

# --- ГЕТТЕРЫ ДЛЯ СТАТИЧЕСКИХ КОНСТАНТ ---
def default_reset_policy(): return {"type": "rolling", "duration_hours": 24}
def default_model_name(): return _DEFAULT_MODEL_NAME
def max_retries(): return 1
def retry_delay_seconds(): return 25
def default_max_output_tokens(): return 8192
def chunk_search_window(): return 500
def min_chunk_size(): return 500
def min_forced_chunk_size(): return 250


# Subprocess-spawning handler classes (Playwright browser, Node bridge).
_SUBPROCESS_HANDLER_CLASSES = {
    "BrowserApiHandler",
    "QoderApiHandler",
    "WorkAsciiChatGptApiHandler",
}


def uses_legacy_worker_thread(provider_config: dict) -> bool:
    """Subprocess-spawning handlers keep the per-thread worker model; everything
    else runs on the shared AsyncWorkerRuntime. The explicit flag is the override;
    the handler-class set is a safety net so a future subprocess-backed provider
    that forgets the flag is still routed to the legacy path."""
    if not provider_config:
        return False
    if provider_config.get("worker_runtime") == "thread":
        return True
    return provider_config.get("handler_class") in _SUBPROCESS_HANDLER_CLASSES
