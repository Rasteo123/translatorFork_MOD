# -*- coding: utf-8 -*-
import json
import os
import re
import math
import time
import uuid
from bs4 import BeautifulSoup
from PyQt6 import QtGui
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QTableWidget, QHeaderView, QApplication, QHBoxLayout, QLineEdit,
    QDialogButtonBox, QTableWidgetItem, QMessageBox, QGroupBox, QWidget, QListWidget, QStyle,
    QCheckBox, QLabel, QPushButton, QGridLayout, QComboBox, QFrame, QSizePolicy, QLayout, QScrollArea, QMenu, QTextEdit
)
from PyQt6.QtCore import Qt, QSize, pyqtSignal, pyqtSlot, QRect, QPoint, QTimer

# Используем тот же самый делегат, что и в менеджере глоссариев
from ..glossary_dialogs.custom_widgets import ExpandingTextEditDelegate
from ....api import config as api_config
from ....utils.helpers import TokenUsageTrackerMixin
from ....utils import cjk_ranges
from ....utils.glossary_tools import glossary_entry_key, normalize_glossary_entries
from ....utils.io_utils import atomic_write_json

from ...widgets import (
    KeyManagementWidget, ModelSettingsWidget, LogWidget, PresetWidget
)
from ...widgets.common_widgets import NoScrollSpinBox, NoScrollDoubleSpinBox, NoScrollComboBox
from ...item_background import ItemBackgroundDelegate
from ...widgets.ancestor_utils import find_ancestor_by_predicate
from ...shell import ShellPage
from gemini_translator.ui import theme_manager
from ...overlay_host import exec_dialog
from ..menu_utils import PageDialogProxyMixin, make_page_delegating_meta

# Алиасы для удобства
QSpinBox = NoScrollSpinBox
QDoubleSpinBox = NoScrollDoubleSpinBox
# QComboBox = NoScrollComboBox # Здесь оставляем стандартный или переопределенный по желанию


# Паттерны
ALIEN_WORD_PATTERN = re.compile(r'[^\W\d_а-яА-ЯёЁ]+')
# cluster-32 dedup + fix (раунд 1 + 2): раньше здесь был узкий диапазон
# (Unified без Ext-A + кана + хангыль), из-за чего термины с иероглифами
# CJK Ext-A получали lang_tag='other' и пропадали из списка при фильтре
# только по 'cjk'. Раунд 2: детектор кандидатов (untranslated_detector.py)
# ищет их через широкий ALL_CJK_PATTERN, который включает ещё CJK
# Compatibility Ideographs и Bopomofo -- та же пропажа была и для них.
# Используем gemini_translator.utils.cjk_ranges.CJK_SCRIPTS_CHAR_RE (все
# CJK-письменности: Unified + Ext-A + compat ideographs + кана + хангыль +
# бопомофо) -- НЕ широкий ALL_CJK_CHAR_RE: тот также включает
# CJK-пунктуацию/Kangxi radicals, из-за чего одиночные символы вроде
# '\u3011' ('】') стали бы 'cjk' вместо 'other', ломая пин на это
# поведение в tests/test_untranslated_fixer_navigation.py.
LATIN_PATTERN = re.compile(r'[a-zA-Z]')
GREEK_PATTERN = re.compile(r'[\u0370-\u03ff\u1f00-\u1fff]')
NORMAL_CHARS_PATTERN = re.compile(r'[а-яА-ЯёЁ0-9\s\.,!?;:«»"\'\-\(\)\[\]\%№—–\/\+\*]')
SOURCE_TYPE_LABELS = {
    'system': 'SYSTEM',
    'user': 'USER',
}
# Заливки правленого и очищенного контекста — те же токены темы, что у
# статусов «Редакт.» и «На удаление» в проверке перевода.
EDITED_CONTEXT_FILL = 'info_row_bg'
CLEARED_CONTEXT_FILL = 'danger_row_bg'
UNTRANSLATED_FIXER_BACKGROUND_ROLE = 'untranslated_fixer'
UNTRANSLATED_PROMPT_GUARDRAILS_MARKER = "## ОБЯЗАТЕЛЬНЫЙ ПАТЧ ПРОМПТА: CJK, ССЫЛКИ И РЕКЛАМА"
UNTRANSLATED_PROMPT_GUARDRAILS = f"""{UNTRANSLATED_PROMPT_GUARDRAILS_MARKER}

Эти правила имеют приоритет над любыми более ранними инструкциями текущего промпта:

1. CJK-недоперевод в обычной русской фразе запрещен. Любые китайские, японские или корейские слова/иероглифы, которые не являются видимой надписью, знаком, татуировкой, позой, именем или намеренным визуальным объектом, нужно полностью заменить естественным русским переводом. Нельзя оставлять конструкцию вида «русский текст <иероглифы> русский текст».
2. Если CJK-элемент стоит в кавычках после русского пояснения или как техническая вставка после названия, выбери один литературный русский вариант и удали оригинальные иероглифы. Не добавляй скобки, сноски или пояснения.
3. Удаляй из содержимого фрагмента все внешние ссылки, URL, домены, рекламные призывы, донаты, Telegram/Discord/Patreon/Boosty, водяные знаки переводчика, подписи сайтов, навигационную рекламу и призывы перейти/подписаться/купить/читать дальше. Это исключение из правила структурной идентичности: рекламные `<a>`, `span`, `br` и другой мусор внутри обрабатываемого `<p data-id="...">` можно и нужно удалить.
4. Внутренние художественные ссылки EPUB, сноски и якоря сохраняй только если они являются частью повествования или сноски книги. Внешние веб-ссылки и рекламные ссылки всегда удаляй вместе с рекламным текстом.
5. После правки внутри каждого возвращенного `<p data-id="...">` не должно остаться CJK-символов, URL, доменов, `http`, `www`, `t.me`, `discord`, `patreon`, `boosty`, рекламных подписей и посторонних сервисных сообщений, кроме случаев намеренной визуальной графики по правилам промпта.
"""


def build_effective_untranslated_prompt(prompt_text: str | None) -> str:
    base_prompt = str(prompt_text or "").strip()
    if not base_prompt:
        base_prompt = api_config.default_untranslated_prompt()

    if UNTRANSLATED_PROMPT_GUARDRAILS_MARKER in base_prompt:
        return base_prompt

    return f"{base_prompt}\n\n{UNTRANSLATED_PROMPT_GUARDRAILS}".strip()

# --- ВСПОМОГАТЕЛЬНЫЕ КЛАССЫ ИНТЕРФЕЙСА ---

# --- ВСПОМОГАТЕЛЬНЫЕ КЛАССЫ ИНТЕРФЕЙСА ---

class FlowLayout(QLayout):
    """Стандартный FlowLayout для размещения тегов облаком."""
    def __init__(self, parent=None, margin=0, h_spacing=5, v_spacing=5):
        super().__init__(parent)
        if parent is not None: self.setContentsMargins(margin, margin, margin, margin)
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self._items = []

    def addItem(self, item): self._items.append(item)
    def count(self): return len(self._items)
    def itemAt(self, index): return self._items[index] if 0 <= index < len(self._items) else None
    def takeAt(self, index): return self._items.pop(index) if 0 <= index < len(self._items) else None
    def expandingDirections(self): return Qt.Orientation(0)
    def hasHeightForWidth(self): return True
    def heightForWidth(self, width): return self._do_layout(QRect(0, 0, width, 0), True)
    def setGeometry(self, rect): super().setGeometry(rect); self._do_layout(rect, False)
    def sizeHint(self): return self.minimumSize()
    def minimumSize(self):
        size = QSize()
        for item in self._items: size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect, test_only):
        x, y, line_height = rect.x(), rect.y(), 0
        spacing_x, spacing_y = self._h_spacing, self._v_spacing
        
        for item in self._items:
            w = item.widget()
            space_x = spacing_x
            space_y = spacing_y
            next_x = x + item.sizeHint().width() + space_x
            if next_x - space_x > rect.right() and line_height > 0:
                x = rect.x()
                y = y + line_height + space_y
                next_x = x + item.sizeHint().width() + space_x
                line_height = 0
            if not test_only: item.setGeometry(QRect(QPoint(x, y), item.sizeHint()))
            x = next_x
            line_height = max(line_height, item.sizeHint().height())
        return y + line_height - rect.y()

class FilterTagWidget(QFrame):
    """Виджет одного тега: [ (+) Термин | X ] или [ (-) Термин | X ]"""
    removed = pyqtSignal(str, str) # term, type

    def __init__(self, text, tag_type, parent=None):
        super().__init__(parent)
        self.text = text
        self.tag_type = tag_type # 'whitelist' or 'blacklist'
        
        layout = QHBoxLayout(self)
        layout.setContentsMargins(5, 2, 5, 2)
        layout.setSpacing(5)
        
        # Визуал
        self.setFrameShape(QFrame.Shape.StyledPanel)
        
        # CSS: 
        # 1. padding: 0px для кнопки (чтобы крестик был виден).
        # 2. Спец-стиль для QLabel#separator (делаем его тоньше и полупрозрачным).
        if tag_type == 'whitelist':
            # Зеленоватый
            self.setStyleSheet(f"""
                QFrame {{ background-color: rgba(46, 204, 113, 40); border: 1px solid {theme_manager.color('success')}; border-radius: 4px; }}
                QLabel {{ color: {theme_manager.color('success')}; font-weight: bold; border: none; background: transparent; }}
                QLabel#separator {{ font-weight: normal; color: rgba(46, 204, 113, 0.6); }}
                QPushButton {{ background: transparent; color: {theme_manager.color('success')}; font-weight: bold; border: none; padding: 0px; }}
                QPushButton:hover {{ color: {theme_manager.color('accent_text')}; }}
            """)
            prefix = "(+)"
        else:
            # Красноватый
            self.setStyleSheet(f"""
                QFrame {{ background-color: rgba(231, 76, 60, 40); border: 1px solid {theme_manager.color('danger')}; border-radius: 4px; }}
                QLabel {{ color: {theme_manager.color('danger')}; font-weight: bold; border: none; background: transparent; }}
                QLabel#separator {{ font-weight: normal; color: rgba(231, 76, 60, 0.6); }}
                QPushButton {{ background: transparent; color: {theme_manager.color('danger')}; font-weight: bold; border: none; padding: 0px; }}
                QPushButton:hover {{ color: {theme_manager.color('accent_text')}; }}
            """)
            prefix = "(-)"

        # 1. Текст тега
        lbl = QLabel(f"{prefix} {text}")
        layout.addWidget(lbl)
        
        # 2. Сепаратор (НОВОЕ)
        sep = QLabel("|")
        sep.setObjectName("separator") # Имя для CSS селектора выше
        layout.addWidget(sep)
        
        # 3. Кнопка удаления
        btn_close = QPushButton("×")
        btn_close.setFixedSize(16, 16)
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.clicked.connect(self._on_remove)
        layout.addWidget(btn_close)

    def _on_remove(self):
        self.removed.emit(self.text, self.tag_type)
        self.deleteLater()


class ProjectGlossaryController:
    """Синхронизирует project_glossary.json и, если он есть, родительский glossary_widget."""

    def __init__(self, owner):
        self.owner = owner
        self.project_folder = None
        self.glossary_widget = None
        self.glossary_owner = None
        self._discover_context()

    @staticmethod
    def _has_project_info(node):
        project_manager = getattr(node, 'project_manager', None)
        if project_manager and getattr(project_manager, 'project_folder', None):
            return True
        return bool(getattr(node, 'output_folder', None))

    def _discover_context(self):
        start = self.owner.parent()

        project_node = find_ancestor_by_predicate(start, self._has_project_info)
        if project_node is not None:
            project_manager = getattr(project_node, 'project_manager', None)
            if project_manager and getattr(project_manager, 'project_folder', None):
                self.project_folder = project_manager.project_folder
            else:
                self.project_folder = project_node.output_folder

        glossary_node = find_ancestor_by_predicate(start, lambda node: hasattr(node, 'glossary_widget'))
        if glossary_node is not None:
            self.glossary_widget = glossary_node.glossary_widget
            self.glossary_owner = glossary_node

    def is_available(self):
        return bool(self.project_folder or self.glossary_widget)

    def _normalize_entries(self, glossary_data):
        return normalize_glossary_entries(
            glossary_data, note_fallbacks=('note',), stamp_missing_timestamp=True
        )

    def load(self):
        if self.glossary_widget and hasattr(self.glossary_widget, 'commit_active_editor'):
            self.glossary_widget.commit_active_editor()

        if self.glossary_widget and hasattr(self.glossary_widget, 'get_glossary'):
            return self._normalize_entries(self.glossary_widget.get_glossary())

        if not self.project_folder:
            return []

        project_glossary_path = os.path.join(self.project_folder, "project_glossary.json")
        if not os.path.exists(project_glossary_path):
            return []

        try:
            with open(project_glossary_path, 'r', encoding='utf-8') as f:
                return self._normalize_entries(json.load(f))
        except Exception as e:
            QMessageBox.warning(self.owner, "Ошибка глоссария", f"Не удалось прочитать project_glossary.json:\n{e}")
            return []

    def save(self, glossary_entries):
        normalized = self._normalize_entries(glossary_entries)

        if self.glossary_widget and hasattr(self.glossary_widget, 'set_glossary'):
            self.glossary_widget.set_glossary([entry.copy() for entry in normalized])
            if self.glossary_owner and hasattr(self.glossary_owner, 'initial_glossary_state'):
                self.glossary_owner.initial_glossary_state = [entry.copy() for entry in normalized]

        if self.project_folder:
            project_glossary_path = os.path.join(self.project_folder, "project_glossary.json")
            atomic_write_json(project_glossary_path, normalized, indent=2, sort_keys=True)

        return normalized

    def build_index(self, glossary_entries):
        """Строит индекс term_key -> список записей ОДИН раз за проход.
        Без него find_entries сканирует линейно ВЕСЬ глоссарий для каждого
        отдельного термина каждой строки (ui-dialogs-validation/runtime/10):
        на большом глоссарии и большом числе строк это квадратичная
        стоимость на каждый тик фильтра. Индекс строится один раз перед
        циклом по строкам и переиспользуется через параметр `index`."""
        index = {}
        for entry in glossary_entries:
            key = glossary_entry_key(entry)
            if not key:
                continue
            index.setdefault(key, []).append(entry)
        return index

    def find_entries(self, glossary_entries, term, index=None):
        term_key = glossary_entry_key({'original': term})
        if not term_key:
            return []
        if index is not None:
            return [entry.copy() for entry in index.get(term_key, [])]
        return [entry.copy() for entry in glossary_entries if glossary_entry_key(entry) == term_key]

    def upsert_entry(self, glossary_entries, original, rus, note):
        original = (original or '').strip()
        rus = (rus or '').strip()
        note = (note or '').strip()
        if not original:
            raise ValueError("Термин не может быть пустым.")

        term_key = glossary_entry_key({'original': original})
        working = [entry.copy() for entry in glossary_entries]
        match_indices = [
            index for index, entry in enumerate(working)
            if glossary_entry_key(entry) == term_key
        ]

        removed_duplicates = max(0, len(match_indices) - 1)
        new_entry = {
            'original': original,
            'rus': rus,
            'note': note,
            'timestamp': time.time(),
        }

        if match_indices:
            first_index = match_indices[0]
            existing_entry = working[first_index]
            new_entry['timestamp'] = existing_entry.get('timestamp') or time.time()

            new_working = []
            for index, entry in enumerate(working):
                if index == first_index:
                    new_working.append(new_entry)
                elif index in match_indices[1:]:
                    continue
                else:
                    new_working.append(entry)

            status = 'noop'
            if removed_duplicates or any(existing_entry.get(key, '') != new_entry.get(key, '') for key in ('original', 'rus', 'note')):
                status = 'updated'
            saved = self.save(new_working)
        else:
            working.append(new_entry)
            saved = self.save(working)
            status = 'added'

        return saved, {
            'status': status,
            'removed_duplicates': removed_duplicates,
        }

    def delete_term(self, glossary_entries, term):
        term_key = glossary_entry_key({'original': term})
        if not term_key:
            return glossary_entries, 0

        filtered = [
            entry.copy() for entry in glossary_entries
            if glossary_entry_key(entry) != term_key
        ]
        removed_count = len(glossary_entries) - len(filtered)
        if removed_count:
            filtered = self.save(filtered)
        return filtered, removed_count


class GlossaryTermDialog(QDialog):
    """Небольшой диалог редактирования одного термина из проверки недоперевода."""

    def __init__(
        self,
        *,
        term,
        translation="",
        note="",
        title="Термин глоссария",
        existing_entries=None,
        replace_in_occurrences_default=False,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 360)
        self._result = None

        existing_entries = existing_entries or []

        layout = QVBoxLayout(self)
        intro_label = QLabel(
            "Изменение сохранится в project_glossary.json. "
            "При необходимости можно сразу заменить этот термин в найденных вхождениях."
        )
        intro_label.setWordWrap(True)
        layout.addWidget(intro_label)

        if existing_entries:
            summary = QLabel(
                f"Найдено записей в глоссарии: {len(existing_entries)}. "
                "Сохранение объединит дубликаты этого термина в одну запись."
            )
            summary.setWordWrap(True)
            summary.setStyleSheet(f"color: {theme_manager.color('warning')};")
            layout.addWidget(summary)

            preview = QListWidget()
            preview.setAlternatingRowColors(True)
            preview.setMaximumHeight(110)
            for entry in existing_entries:
                preview.addItem(
                    f"{entry.get('original', '')} -> {entry.get('rus', '')}"
                    f"{' | ' + entry.get('note', '') if entry.get('note') else ''}"
                )
            layout.addWidget(preview)

        form_group = QGroupBox("Параметры")
        form_layout = QGridLayout(form_group)

        self.term_edit = QLineEdit(term)
        self.term_edit.setReadOnly(True)
        self.term_edit.setToolTip("Исходный термин из проверки недоперевода.")

        self.translation_edit = QLineEdit(translation)
        self.translation_edit.setPlaceholderText("Правильный перевод")

        self.note_edit = QLineEdit(note)
        self.note_edit.setPlaceholderText("Примечание / контекст (необязательно)")

        form_layout.addWidget(QLabel("Термин:"), 0, 0)
        form_layout.addWidget(self.term_edit, 0, 1)
        form_layout.addWidget(QLabel("Перевод:"), 1, 0)
        form_layout.addWidget(self.translation_edit, 1, 1)
        form_layout.addWidget(QLabel("Примечание:"), 2, 0)
        form_layout.addWidget(self.note_edit, 2, 1)

        layout.addWidget(form_group)

        self.replace_checkbox = QCheckBox("Сразу заменить термин в найденных вхождениях")
        self.replace_checkbox.setChecked(bool(replace_in_occurrences_default))
        layout.addWidget(self.replace_checkbox)

        button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        button_box.button(QDialogButtonBox.StandardButton.Ok).setText("Сохранить")
        button_box.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        button_box.accepted.connect(self._accept_and_store)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def _accept_and_store(self):
        term = self.term_edit.text().strip()
        translation = self.translation_edit.text().strip()
        note = self.note_edit.text().strip()

        if not term:
            QMessageBox.warning(self, "Пустой термин", "Термин не должен быть пустым.")
            return
        if not translation:
            QMessageBox.warning(self, "Пустой перевод", "Укажите перевод термина.")
            return

        self._result = {
            'term': term,
            'translation': translation,
            'note': note,
            'replace_in_occurrences': self.replace_checkbox.isChecked(),
        }
        self.accept()

    def get_result(self):
        return self._result
   
# --- КЛАСС: Расширенный диалог фильтрации (Облако тегов) ---
# --- КЛАСС: Расширенный диалог фильтрации (Облако тегов) ---
class AdvancedTagFilterDialog(QDialog):
    
    def __init__(self, whitelist_set, blacklist_set, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Фильтр терминов (Теги)")
        self.resize(600, 450)
        
        # Копируем сеты, чтобы изменения применились только по кнопке ОК
        self.whitelist = set(whitelist_set)
        self.blacklist = set(blacklist_set)
        
        # --- ПОИСК ПАПКИ ПРОЕКТА ---
        # Поднимаемся по иерархии родителей, пока не найдем project_manager
        self.project_folder = None
        owner_node = find_ancestor_by_predicate(
            parent, lambda node: bool(getattr(node, 'project_manager', None))
        )
        if owner_node is not None and hasattr(owner_node.project_manager, 'project_folder'):
            self.project_folder = owner_node.project_manager.project_folder
        
        layout = QVBoxLayout(self)
        
        # --- Блок добавления ---
        input_group = QGroupBox("Новый фильтр")
        input_layout = QHBoxLayout(input_group)
        
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("Введите слово или часть слова...")
        self.input_edit.returnPressed.connect(self._add_to_whitelist)
        
        self.btn_add_white = QPushButton("Требовать (+)")
        self.btn_add_white.setStyleSheet(f"background-color: {theme_manager.color('success')}; color: {theme_manager.color('accent_text')}; font-weight: bold;")
        self.btn_add_white.clicked.connect(self._add_to_whitelist)
        
        self.btn_add_black = QPushButton("Исключать (-)")
        self.btn_add_black.setStyleSheet(f"background-color: {theme_manager.color('danger')}; color: {theme_manager.color('accent_text')}; font-weight: bold;")
        self.btn_add_black.clicked.connect(self._add_to_blacklist)
        
        input_layout.addWidget(self.input_edit)
        input_layout.addWidget(self.btn_add_white)
        input_layout.addWidget(self.btn_add_black)
        
        layout.addWidget(input_group)
        
        # --- Область тегов ---
        layout.addWidget(QLabel("<b>Активные фильтры (нажмите ✖ для удаления):</b>"))
        
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # Серый фон для контраста тегов
        scroll.setStyleSheet(f"QScrollArea {{ background-color: {theme_manager.color('panel_bg')}; border-radius: 4px; }}")
        
        self.container = QWidget()
        self.container.setStyleSheet("background: transparent;")
        self.flow_layout = FlowLayout(self.container, margin=15, h_spacing=10, v_spacing=10)
        scroll.setWidget(self.container)
        
        layout.addWidget(scroll)
        
        # --- Кнопки Проекта (Показываем только если найден менеджер проекта) ---
        if self.project_folder:
            project_buttons_layout = QHBoxLayout()
            self.btn_save_project = QPushButton("💾 Сохранить в проект")
            self.btn_load_project = QPushButton("📂 Загрузить из проекта")
            
            self.btn_save_project.setToolTip("Сохранить текущие фильтры в папку проекта")
            self.btn_load_project.setToolTip("Добавить сохраненные фильтры из папки проекта")
            
            self.btn_save_project.clicked.connect(self._save_to_project)
            self.btn_load_project.clicked.connect(self._load_from_project)
            
            project_buttons_layout.addWidget(self.btn_load_project)
            project_buttons_layout.addWidget(self.btn_save_project)
            project_buttons_layout.addStretch()
            
            layout.addLayout(project_buttons_layout)
        
        # --- Кнопки диалога (РУСИФИКАЦИЯ) ---
        bbox = QDialogButtonBox()
        apply_btn = bbox.addButton("Применить фильтры", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_btn = bbox.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
        
        bbox.accepted.connect(self.accept)
        bbox.rejected.connect(self.reject)
        layout.addWidget(bbox)
        
        self._render_tags()

    def _render_tags(self):
        # Очистка лейаута
        while self.flow_layout.count():
            item = self.flow_layout.takeAt(0)
            if item.widget(): item.widget().deleteLater()

        # Рендер White
        for term in sorted(list(self.whitelist)):
            self._create_tag(term, 'whitelist')
            
        # Рендер Black
        for term in sorted(list(self.blacklist)):
            self._create_tag(term, 'blacklist')

    def _create_tag(self, term, t_type):
        tag = FilterTagWidget(term, t_type)
        tag.removed.connect(self._on_tag_removed)
        self.flow_layout.addWidget(tag)

    def _on_tag_removed(self, term, t_type):
        if t_type == 'whitelist': self.whitelist.discard(term)
        else: self.blacklist.discard(term)

    def _add_to_whitelist(self):
        text = self.input_edit.text().strip().lower()
        if text and text not in self.whitelist and text not in self.blacklist:
            self.whitelist.add(text)
            self._create_tag(text, 'whitelist')
            self.input_edit.clear()

    def _add_to_blacklist(self):
        text = self.input_edit.text().strip().lower()
        if text and text not in self.whitelist and text not in self.blacklist:
            self.blacklist.add(text)
            self._create_tag(text, 'blacklist')
            self.input_edit.clear()
            
    def get_lists(self):
        return self.whitelist, self.blacklist

    def _save_to_project(self):
        import os
        if not self.project_folder: return
        file_path = os.path.join(self.project_folder, "untranslated_filters.json")
        try:
            data = {
                "whitelist": sorted(list(self.whitelist)),
                "blacklist": sorted(list(self.blacklist))
            }
            atomic_write_json(file_path, data, indent=4)
            QMessageBox.information(self, "Сохранено", f"Фильтры успешно сохранены в проект:\n{file_path}")
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить фильтры:\n{e}")

    def _load_from_project(self):
        import os
        import json
        if not self.project_folder: return
        file_path = os.path.join(self.project_folder, "untranslated_filters.json")
        if not os.path.exists(file_path):
            QMessageBox.information(self, "Нет файла", "В папке проекта нет сохраненных фильтров.")
            return
            
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            
            loaded_white = set(data.get("whitelist", []))
            loaded_black = set(data.get("blacklist", []))
            
            # Объединяем загруженные списки с уже имеющимися тегами
            self.whitelist.update(loaded_white)
            self.blacklist.update(loaded_black)
            
            self._render_tags()
            QMessageBox.information(self, "Загружено", "Фильтры успешно загружены из проекта.")
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось загрузить фильтры:\n{e}")

def _partition_blacklist_entries(blacklist_set):
    """Разбивает набор blacklist на одиночные слова (множество, проверка
    вхождения за O(1)) и многословные фразы (список, AND-проверка по
    haystack). Вынесено в свободную функцию (а не метод), чтобы её можно
    было вызвать один раз ДО цикла по строкам, не требуя от вызывающего
    объекта ничего, кроме самого множества (ui-dialogs-validation/
    runtime/10: раньше это разбиение пересобиралось заново — двумя
    линейными проходами по ВСЕМУ blacklist_set — для КАЖДОГО кандидата
    КАЖДОЙ строки)."""
    singles = set()
    phrases = []
    for entry in blacklist_set:
        words = str(entry).split()
        # Пустые записи (например, из untranslated_filters.json без
        # валидации) раньше молча игнорировались: len(''.split()) == 0 не
        # попадало ни в single (==1), ни в phrase (>1) старой ветки.
        # _phrase_matches_context('', haystack) же трактует пустую фразу как
        # len(words) <= 1 и возвращает '' in haystack == True для ЛЮБОГО
        # контекста — если бы такая запись попала в phrases, blacklist
        # блокировал бы вообще всех кандидатов (ui-dialogs-validation/
        # runtime/10, доработка). Сохраняем прежнюю семантику: игнорируем.
        if not words:
            continue
        if len(words) == 1:
            singles.add(entry.lower())
        else:
            phrases.append(entry)
    return singles, phrases


# --- ОСНОВНОЙ КЛАСС ---
class UntranslatedFixerPage(ShellPage):
    """
    Диалог для пакетного исправления найденных недопереводов.
    Версия 6.0: Пагинация и сохранение выделения.
    """
    page_title = "Исправление недопереводов"
    result_ready = pyqtSignal(bool)
    navigate_to_chapter_requested = pyqtSignal(dict)
    mark_chapters_for_retry_requested = pyqtSignal(list)

    def __init__(self, data_list, parent=None, initial_source_filter='all'):
        super().__init__(parent)
        self._validator_host = parent
        self.setWindowTitle("Помощник исправления недопереводов")
        
        self.original_data = data_list
        self.changes = []
        self.initial_source_filter = initial_source_filter if initial_source_filter in {'all', 'system', 'user'} else 'all'
        self.glossary_controller = ProjectGlossaryController(self)
        self.project_glossary = self.glossary_controller.load()
        self.glossary_was_updated = False
        
        # --- ДВА СПИСКА ---
        self.blacklist_set = set() # Бывший temp_ignore_set
        self.whitelist_set = set()
        
        self.filtered_indices = []
        self.selected_indices = set()
        
        self.current_page = 0
        self.page_size = 50
        
        self._pre_analyze_data()
        self.init_ui()
        self.apply_filters()
        
        self.selected_indices = set(self.filtered_indices)
        self.update_table_view()

    def _pre_analyze_data(self):
        for item in self.original_data:
            if item.get('_deleted'):
                continue
            item['source_type'] = item.get('source_type') if item.get('source_type') in {'system', 'user'} else 'system'
            term = str(item.get('term', '') or '')
            raw_context = item.get('context', '')
            
            if cjk_ranges.CJK_SCRIPTS_CHAR_RE.search(term): item['lang_tag'] = 'cjk'
            elif LATIN_PATTERN.search(term): item['lang_tag'] = 'latin'
            elif GREEK_PATTERN.search(term): item['lang_tag'] = 'greek'
            else: item['lang_tag'] = 'other'

            try:
                clean_text = BeautifulSoup(raw_context, 'html.parser').get_text()
            except Exception:
                clean_text = raw_context

            total_len = len(clean_text)
            alien_chars = len([c for c in clean_text if not NORMAL_CHARS_PATTERN.match(c)])
            alien_ratio = (alien_chars / total_len * 100.0) if total_len > 0 else 0.0
            
            item['stats'] = (total_len, alien_chars, alien_ratio)
            item['clean_text_cache'] = clean_text

    def _get_effective_context_payload(self, item):
        current_context = item.get('new_context', item['context'])
        if item.get('_effective_context_source') != current_context:
            try:
                clean_text = BeautifulSoup(current_context, 'html.parser').get_text()
            except Exception:
                clean_text = current_context

            total_len = len(clean_text)
            alien_chars = len([char for char in clean_text if not NORMAL_CHARS_PATTERN.match(char)])
            alien_ratio = (alien_chars / total_len * 100.0) if total_len > 0 else 0.0

            item['_effective_context_source'] = current_context
            item['_effective_clean_text_cache'] = clean_text
            item['_effective_stats'] = (total_len, alien_chars, alien_ratio)

        return (
            current_context,
            item.get('_effective_clean_text_cache', item.get('clean_text_cache', '')),
            item.get('_effective_stats', item.get('stats', (0, 0, 0))),
        )

    def _blacklist_partition(self):
        """Разбивает blacklist_set один раз на одиночные слова (множество
        для проверки за O(1)) и многословные фразы (список для AND-проверки
        по haystack). Раньше это разбиение пересобиралось заново — двумя
        линейными проходами по ВСЕМУ blacklist_set — для КАЖДОГО кандидата
        КАЖДОЙ строки в _collect_visible_candidates_for_item
        (ui-dialogs-validation/runtime/10). Вызывающий код, обрабатывающий
        много строк за раз (apply_filters, подсчёт связанных вхождений),
        обязан вызвать это один раз до цикла и передать результат."""
        return _partition_blacklist_entries(self.blacklist_set)

    def _collect_visible_candidates_for_item(self, item, blacklist_partition=None):
        if blacklist_partition is None:
            # Свободная функция, а не self._blacklist_partition(): метод
            # может отсутствовать на минимальных тестовых харнессах, которые
            # связывают только этот метод целиком (см.
            # tests/test_untranslated_fixer_navigation.py).
            blacklist_partition = _partition_blacklist_entries(self.blacklist_set)
        blacklist_singles, blacklist_phrases = blacklist_partition

        _, clean_text, stats = self._get_effective_context_payload(item)
        clean_text_lower = clean_text.lower()
        source_type = item.get('source_type', 'system')
        term = str(item.get('term', '') or '').strip()
        term_lower = term.lower()

        # phrase_blocked_for_item не зависит от кандидата (аргументы —
        # blacklist_phrases и clean_text_lower, оба инвариантны в обоих
        # циклах ниже), поэтому считается один раз на item, а не заново на
        # каждого кандидата в каждом из двух циклов (ui-dialogs-validation/
        # runtime/10: до этой правки half-фикс ускорял только одиночные
        # слова — множество O(1) — а фразовый blacklist оставался
        # мультипликативным: N кандидатов * M фраз * 2 цикла проверок на
        # КАЖДУЮ строку).
        phrase_blocked_for_item = any(
            self._phrase_matches_context(e, clean_text_lower)
            for e in blacklist_phrases
        )

        all_candidates = ALIEN_WORD_PATTERN.findall(clean_text)
        symbol_candidates = []
        seen_symbols = set()
        for char in clean_text:
            if not char.strip():
                continue
            if NORMAL_CHARS_PATTERN.match(char):
                continue
            if ALIEN_WORD_PATTERN.fullmatch(char):
                continue
            if char in seen_symbols:
                continue
            seen_symbols.add(char)
            symbol_candidates.append(char)

        display_candidates = list(all_candidates)
        for symbol in symbol_candidates:
            if not any(candidate.lower() == symbol.lower() for candidate in display_candidates):
                display_candidates.append(symbol)

        if term and not any(candidate.lower() == term_lower for candidate in display_candidates):
            display_candidates.insert(0, term)
        remaining_candidates = []
        valid_alien_chars_count = 0

        for word in display_candidates:
            word_lower = word.lower()
            # Однословные записи blacklist: точное совпадение с кандидатом
            # (проверка за O(1) по предвычисленному множеству).
            # Многословные фразы: результат один на весь item (см.
            # phrase_blocked_for_item выше) — не зависит от word.
            single_blocked = word_lower in blacklist_singles
            if not single_blocked and not phrase_blocked_for_item:
                remaining_candidates.append(word)

        for word in all_candidates + symbol_candidates:
            word_lower = word.lower()
            single_blocked = word_lower in blacklist_singles
            if not single_blocked and not phrase_blocked_for_item:
                valid_alien_chars_count += len(word)

        total_len = stats[0]
        if self.blacklist_set:
            alien_chars = valid_alien_chars_count
            alien_ratio = (valid_alien_chars_count / total_len * 100.0) if total_len > 0 else 0.0
        else:
            alien_chars = stats[1]
            alien_ratio = stats[2]

        if not remaining_candidates and term and term_lower not in self.blacklist_set:
            remaining_candidates = [term]

        return {
            'clean_text': clean_text,
            'clean_text_lower': clean_text_lower,
            'remaining_candidates': remaining_candidates,
            'stats': (total_len, alien_chars, alien_ratio),
        }

    @staticmethod
    def _phrase_matches_context(phrase: str, haystack: str) -> bool:
        """Проверяет, содержит ли контекст ВСЕ слова фразы (логика AND).
        Для одиночных значений — обычная проверка вхождения.
        """
        words = phrase.split()
        if len(words) <= 1:
            return phrase.lower() in haystack
        return all(w.lower() in haystack for w in words)

    def _sort_visible_candidates(self, candidates, term=""):
        term_key = str(term or "").strip().lower()

        def sort_key(candidate):
            candidate_text = str(candidate or "")
            candidate_key = candidate_text.lower()
            is_current_term = bool(term_key and candidate_key == term_key)
            is_problem_symbol = (
                len(candidate_text) == 1
                and not NORMAL_CHARS_PATTERN.match(candidate_text)
                and not ALIEN_WORD_PATTERN.fullmatch(candidate_text)
            )
            priority = 0 if is_current_term else (1 if is_problem_symbol else 2)
            return (priority, -len(candidate_text), candidate_key)

        return sorted(candidates, key=sort_key)

    def _get_glossary_entries_for_term(self, term, index=None):
        return self.glossary_controller.find_entries(self.project_glossary, term, index=index)

    def _get_glossary_match_summary(self, term, index=None):
        entries = self._get_glossary_entries_for_term(term, index=index)
        if not entries:
            return ""

        parts = []
        for entry in entries[:3]:
            summary = f"{entry.get('original', '')} -> {entry.get('rus', '')}"
            if entry.get('note'):
                summary += f" | {entry.get('note')}"
            parts.append(summary)
        if len(entries) > 3:
            parts.append(f"... и ещё {len(entries) - 3}")
        return "\n".join(parts)

    def _count_related_occurrences_batch(self, terms):
        """Считает связанные вхождения сразу для НЕСКОЛЬКИХ терминов за один
        проход по self.original_data. _show_row_action_menu раньше вызывал
        _count_related_occurrences(term) по кругу для top_candidates[:10] —
        10 независимых проходов по всем строкам (и внутри каждого —
        пересборку blacklist-разбиения на строку) вместо одного
        (ui-dialogs-validation/runtime/10)."""
        term_keys = {str(t or '').strip().lower() for t in terms}
        term_keys.discard('')
        counts = dict.fromkeys(term_keys, 0)
        if not term_keys:
            return counts

        blacklist_partition = self._blacklist_partition()
        for item in self.original_data:
            candidates = self._collect_visible_candidates_for_item(item, blacklist_partition)['remaining_candidates']
            candidate_keys = {candidate.lower() for candidate in candidates}
            for key in term_keys & candidate_keys:
                counts[key] += 1
        return counts

    def _count_related_occurrences(self, term):
        term_key = (term or '').strip().lower()
        if not term_key:
            return 0
        return self._count_related_occurrences_batch([term_key]).get(term_key, 0)

    def _replace_term_in_context_html(self, html_fragment, term, replacement):
        pattern = re.compile(re.escape(term), re.IGNORECASE)
        soup = BeautifulSoup(html_fragment, 'html.parser')
        container = soup.body if soup.body else soup
        changed = False

        for node in list(container.find_all(string=pattern)):
            if node.find_parent(['script', 'style', 'head', 'title']):
                continue
            new_value = pattern.sub(replacement, str(node))
            if new_value != str(node):
                node.replace_with(new_value)
                changed = True

        if not changed:
            return html_fragment
        return ''.join(str(child) for child in container.contents)

    def _replace_term_in_related_occurrences(self, term, replacement):
        changed_groups = 0
        term_key = (term or '').strip().lower()
        if not term_key:
            return changed_groups

        blacklist_partition = self._blacklist_partition()
        for item in self.original_data:
            candidates = self._collect_visible_candidates_for_item(item, blacklist_partition)['remaining_candidates']
            if not any(candidate.lower() == term_key for candidate in candidates):
                continue

            source_context = item.get('new_context', item['context'])
            updated_context = self._replace_term_in_context_html(source_context, term, replacement)
            if updated_context != source_context:
                item['new_context'] = updated_context
                changed_groups += 1

        return changed_groups

    def _sync_project_glossary(self, glossary_entries):
        self.project_glossary = [entry.copy() for entry in glossary_entries]
        self.glossary_was_updated = True

    def _focus_on_related_occurrences(self, term):
        term_key = (term or '').strip().lower()
        if not term_key:
            return

        self.blacklist_set.discard(term_key)
        self.whitelist_set.add(term_key)
        self._update_tags_info_label()
        self.apply_filters()

        matches = len(self.filtered_indices)
        if matches:
            QMessageBox.information(
                self,
                "Связанные вхождения",
                f"Показаны строки, где присутствует термин '{term}'. Совпадений: {matches}."
            )
        else:
            QMessageBox.information(
                self,
                "Связанные вхождения",
                f"Для термина '{term}' не осталось строк после текущих фильтров."
            )

    def _open_glossary_term_dialog(self, term, replace_in_occurrences_default=False):
        if not self.glossary_controller.is_available():
            QMessageBox.warning(
                self,
                "Глоссарий недоступен",
                "Не удалось определить проектный глоссарий. Откройте проверку из проекта, где доступен project_glossary.json."
            )
            return

        existing_entries = self._get_glossary_entries_for_term(term)
        base_entry = existing_entries[0] if existing_entries else {}
        title = "Заменить перевод термина" if replace_in_occurrences_default else (
            "Изменить термин в глоссарии" if existing_entries else "Добавить термин в глоссарий"
        )

        dialog = GlossaryTermDialog(
            term=term,
            translation=base_entry.get('rus', term if replace_in_occurrences_default else ''),
            note=base_entry.get('note', ''),
            title=title,
            existing_entries=existing_entries,
            replace_in_occurrences_default=replace_in_occurrences_default,
            parent=self,
        )
        if exec_dialog(self, dialog) != QDialog.DialogCode.Accepted:
            return

        result = dialog.get_result()
        if not result:
            return

        try:
            saved_glossary, info = self.glossary_controller.upsert_entry(
                self.project_glossary,
                result['term'],
                result['translation'],
                result['note'],
            )
        except Exception as e:
            QMessageBox.critical(self, "Ошибка глоссария", f"Не удалось сохранить термин:\n{e}")
            return

        self._sync_project_glossary(saved_glossary)

        replaced_groups = 0
        if result['replace_in_occurrences']:
            replaced_groups = self._replace_term_in_related_occurrences(term, result['translation'])

        self.apply_filters()
        self.update_table_view(save_ui=False)

        status_map = {
            'added': "добавлен",
            'updated': "обновлён",
            'noop': "уже был актуален",
        }
        message_parts = [f"Термин '{term}' {status_map.get(info['status'], 'сохранён')}."]
        if info.get('removed_duplicates'):
            message_parts.append(f"Удалено дублей: {info['removed_duplicates']}.")
        if replaced_groups:
            message_parts.append(f"Обновлено найденных вхождений: {replaced_groups}.")
        QMessageBox.information(self, "Глоссарий обновлён", " ".join(message_parts))

    def _delete_term_from_glossary(self, term):
        existing_entries = self._get_glossary_entries_for_term(term)
        if not existing_entries:
            QMessageBox.information(self, "Глоссарий", f"Термин '{term}' не найден в project_glossary.json.")
            return

        msg = QMessageBox(self)
        msg.setWindowTitle("Удаление термина")
        msg.setText(f"Удалить термин '{term}' из глоссария?")
        msg.setInformativeText(f"Будет удалено записей: {len(existing_entries)}.")
        msg.setIcon(QMessageBox.Icon.Question)
        yes_button = msg.addButton("Да, удалить", QMessageBox.ButtonRole.YesRole)
        msg.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        msg.exec()

        if msg.clickedButton() != yes_button:
            return

        try:
            saved_glossary, removed_count = self.glossary_controller.delete_term(self.project_glossary, term)
        except Exception as e:
            QMessageBox.critical(self, "Ошибка глоссария", f"Не удалось удалить термин:\n{e}")
            return

        if not removed_count:
            QMessageBox.information(self, "Глоссарий", f"Термин '{term}' уже отсутствует.")
            return

        self._sync_project_glossary(saved_glossary)
        self.apply_filters()
        self.update_table_view(save_ui=False)
        QMessageBox.information(self, "Глоссарий обновлён", f"Удалено записей: {removed_count}.")

    def has_glossary_updates(self):
        return self.glossary_was_updated

    def init_ui(self):
        layout = QVBoxLayout(self)

        # --- ФИЛЬТРЫ ---
        filter_group = QGroupBox("Параметры фильтрации")
        filter_layout = QGridLayout(filter_group)
        filter_layout.setSpacing(10)
        
        # Ряд 1: Чекбоксы языков + Кнопка фильтров справа
        lang_layout = QHBoxLayout()
        self.chk_latin = QCheckBox("Латиница"); self.chk_latin.setChecked(True)
        self.chk_cjk = QCheckBox("Азия (CJK)"); self.chk_cjk.setChecked(True)
        self.chk_greek = QCheckBox("Греческий"); self.chk_greek.setChecked(True)
        self.chk_other = QCheckBox("Другое"); self.chk_other.setChecked(True)
        
        for chk in [self.chk_latin, self.chk_cjk, self.chk_greek, self.chk_other]:
            chk.stateChanged.connect(self.apply_filters)
            lang_layout.addWidget(chk)
        
        lang_layout.addStretch() # Пружина сдвигает всё вправо
        
        # --- БЛОК УПРАВЛЕНИЯ ТЕГАМИ (Справа) ---
        # Зеленый счетчик (WhiteList)
        self.lbl_white_count = QLabel("0")
        self.lbl_white_count.setStyleSheet(f"color: {theme_manager.color('success')}; font-weight: bold; font-size: 10pt;")
        self.lbl_white_count.setToolTip("Количество активных фильтров 'Требовать' (+)")
        
        # Разделитель
        sep_slash = QLabel("/")
        sep_slash.setStyleSheet(f"color: {theme_manager.color('text_muted')};")
        
        # Красный счетчик (BlackList)
        self.lbl_black_count = QLabel("0")
        self.lbl_black_count.setStyleSheet(f"color: {theme_manager.color('danger')}; font-weight: bold; font-size: 10pt;")
        self.lbl_black_count.setToolTip("Количество активных фильтров 'Исключать' (-)")
        
        # Кнопка настройки
        self.btn_open_tags = QPushButton("⚙️ Фильтры")
        self.btn_open_tags.setToolTip("Настроить списки исключений и требований (Whitelist/Blacklist)")
        self.btn_open_tags.clicked.connect(self._open_tag_manager)
        
        lang_layout.addWidget(self.lbl_white_count)
        lang_layout.addWidget(sep_slash)
        lang_layout.addWidget(self.lbl_black_count)
        lang_layout.addSpacing(5)
        lang_layout.addWidget(self.btn_open_tags)
        
        filter_layout.addWidget(QLabel("<b>Типы языков:</b>"), 0, 0)
        filter_layout.addLayout(lang_layout, 0, 1)

        # Ряд 2: Числовые параметры
        numeric_row = QHBoxLayout()
        self.ratio_mode_combo = QComboBox(); self.ratio_mode_combo.addItems(["% чужеродности", "Кол-во чужих симв."])
        self.ratio_op = QComboBox(); self.ratio_op.addItems([">", "<", "="]); self.ratio_op.setCurrentText(">")
        self.ratio_spin = QDoubleSpinBox(); self.ratio_spin.setRange(0, 100); self.ratio_spin.setValue(0.0); self.ratio_spin.setSingleStep(5.0)

        numeric_row.addWidget(self.ratio_mode_combo)
        numeric_row.addWidget(self.ratio_op)
        numeric_row.addWidget(self.ratio_spin)
        numeric_row.addSpacing(30)
        
        self.len_op = QComboBox(); self.len_op.addItems([">", "<", "="]); self.len_op.setCurrentText(">")
        self.len_spin = QSpinBox(); self.len_spin.setRange(0, 50000); self.len_spin.setValue(0); self.len_spin.setSingleStep(10)

        numeric_row.addWidget(QLabel("<b>Общая длина:</b>"))
        numeric_row.addWidget(self.len_op)
        numeric_row.addWidget(self.len_spin)
        numeric_row.addSpacing(20)

        self.source_filter_combo = QComboBox()
        self.source_filter_combo.addItem("Все источники", "all")
        self.source_filter_combo.addItem("Только системные", "system")
        self.source_filter_combo.addItem("Только пользовательские", "user")
        numeric_row.addWidget(QLabel("<b>Источник:</b>"))
        numeric_row.addWidget(self.source_filter_combo)
        numeric_row.addStretch()

        self.ratio_mode_combo.currentIndexChanged.connect(self._on_ratio_mode_changed)
        self.ratio_mode_combo.currentIndexChanged.connect(self.apply_filters)
        for w in [self.ratio_op, self.ratio_spin, self.len_op, self.len_spin]:
            if isinstance(w, QComboBox): w.currentIndexChanged.connect(self.apply_filters)
            else: w.valueChanged.connect(self.apply_filters)
        self.source_filter_combo.currentIndexChanged.connect(self.apply_filters)

        desired_source_index = max(0, self.source_filter_combo.findData(self.initial_source_filter))
        self.source_filter_combo.blockSignals(True)
        self.source_filter_combo.setCurrentIndex(desired_source_index)
        self.source_filter_combo.blockSignals(False)

        filter_layout.addLayout(numeric_row, 1, 0, 1, 2)
        
        layout.addWidget(filter_group)
        
        # --- ТАБЛИЦА ---
        self.table = QTableWidget()
        self.table.setItemDelegate(ItemBackgroundDelegate(self.table))
        self.table.setAlternatingRowColors(True)
        self.table.setColumnCount(5)
        # Меняем заголовок последней колонки
        self.table.setHorizontalHeaderLabels(["✅", "Термин / Локация", "Контекст (редактируемый)", "Инфо", "Действ."])
        
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(4, 50)

        delegate = ExpandingTextEditDelegate(self.table)
        self.table.setItemDelegateForColumn(2, delegate)
        self.table.setWordWrap(True)
        self.table.verticalHeader().setDefaultSectionSize(60)
        
        self.table.cellChanged.connect(self._on_cell_changed)
        
        layout.addWidget(self.table)

        # --- ПАНЕЛЬ УПРАВЛЕНИЯ И ПАГИНАЦИЯ ---
        control_panel = QFrame()
        cp_layout = QHBoxLayout(control_panel)
        
        self.btn_check_vis = QPushButton("☑ Все на странице")
        self.btn_uncheck_vis = QPushButton("☐ Снять на странице")
        self.btn_check_vis.clicked.connect(lambda: self.toggle_visible_selection(True))
        self.btn_uncheck_vis.clicked.connect(lambda: self.toggle_visible_selection(False))
        
        cp_layout.addWidget(self.btn_check_vis)
        cp_layout.addWidget(self.btn_uncheck_vis)
        cp_layout.addWidget(QLabel("|"))

        self.btn_prev_page = QPushButton("◀")
        self.btn_next_page = QPushButton("▶")
        self.lbl_page_info = QLabel("Страница 1 из 1")
        self.spin_page_size = QSpinBox()
        self.spin_page_size.setRange(10, 500)
        self.spin_page_size.setValue(50)
        self.spin_page_size.setSuffix(" строк/стр.")
        self.spin_page_size.setFixedWidth(120)
        
        self.btn_prev_page.clicked.connect(self.prev_page)
        self.btn_next_page.clicked.connect(self.next_page)
        self.spin_page_size.valueChanged.connect(self._on_page_size_changed)

        cp_layout.addWidget(self.btn_prev_page)
        cp_layout.addWidget(self.lbl_page_info)
        cp_layout.addWidget(self.btn_next_page)
        cp_layout.addWidget(self.spin_page_size)
        
        cp_layout.addStretch()
        
        self.total_filtered_label = QLabel("Всего: 0 (Выбрано: 0)")
        self.total_filtered_label.setStyleSheet(f"font-weight: bold; color: {theme_manager.color('text_muted')};")
        
        self.btn_clear_selected = QPushButton("🗑️ Очистить текст (Выбранное)")
        self.btn_clear_selected.setStyleSheet(f"background-color: {theme_manager.color('danger')}; color: {theme_manager.color('accent_text')};")
        self.btn_clear_selected.clicked.connect(self._clear_selected_content)
        
        self.ai_translate_btn = QPushButton("🤖 Перевести выбранное...")
        self.ai_translate_btn.setStyleSheet("font-weight: bold; font-size: 11pt; padding: 5px;")
        self.ai_translate_btn.clicked.connect(self._start_ai_translation)

        self.btn_mark_retry = QPushButton("🔄 К переотправке (выбранное)")
        self.btn_mark_retry.setStyleSheet(f"background-color: {theme_manager.color('warning')}; color: {theme_manager.color('accent_text')};")
        self.btn_mark_retry.setToolTip("Пометить главы выбранных строк к повторному переводу в основном окне проверки.")
        self.btn_mark_retry.clicked.connect(self._mark_selected_chapters_for_retry)
        
        cp_layout.addWidget(self.total_filtered_label)
        cp_layout.addWidget(self.btn_clear_selected)
        cp_layout.addWidget(self.btn_mark_retry)
        cp_layout.addWidget(self.ai_translate_btn)
        
        layout.addWidget(control_panel)

        # --- Dialog Buttons ---
        button_box = QDialogButtonBox()
        apply_button = button_box.addButton("Применить и закрыть", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_button = button_box.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)
        
        # Обновляем цифры при старте
        self._update_tags_info_label()
    # --- ПАГИНАЦИЯ ---
    def _on_page_size_changed(self):
        self.page_size = self.spin_page_size.value()
        self.current_page = 0
        self.update_table_view()

    def prev_page(self):
        if self.current_page > 0:
            self.current_page -= 1
            self.update_table_view()

    def next_page(self):
        max_page = max(0, (len(self.filtered_indices) - 1) // self.page_size)
        if self.current_page < max_page:
            self.current_page += 1
            self.update_table_view()
    
    def _open_tag_manager(self):
        dlg = AdvancedTagFilterDialog(self.whitelist_set, self.blacklist_set, self)
        if exec_dialog(self, dlg):
            self.whitelist_set, self.blacklist_set = dlg.get_lists()
            self._update_tags_info_label()
            self.apply_filters()

    def _update_tags_info_label(self):
        w = len(self.whitelist_set)
        b = len(self.blacklist_set)
        # Обновляем наши новые красивые лейблы
        if hasattr(self, 'lbl_white_count'):
            self.lbl_white_count.setText(str(w))
        if hasattr(self, 'lbl_black_count'):
            self.lbl_black_count.setText(str(b))
        
    # --- ЛОГИКА ---
            
    def _on_ratio_mode_changed(self):
        mode = self.ratio_mode_combo.currentIndex()
        self.ratio_spin.blockSignals(True)
        if mode == 0: 
            self.ratio_spin.setRange(0, 100); self.ratio_spin.setSuffix("%"); self.ratio_spin.setDecimals(1); self.ratio_spin.setSingleStep(5.0)
            if self.ratio_spin.value() > 100: self.ratio_spin.setValue(100)
        else:
            self.ratio_spin.setRange(0, 10000); self.ratio_spin.setSuffix(" шт."); self.ratio_spin.setDecimals(0); self.ratio_spin.setSingleStep(1.0)
        self.ratio_spin.blockSignals(False)

    def _check_numeric_condition(self, value, op, target):
        if op == ">": return value > target
        if op == "<": return value < target
        return value == target

    def apply_filters(self):
        self._save_current_view_changes()

        active_tags = set()
        if self.chk_latin.isChecked(): active_tags.add('latin')
        if self.chk_cjk.isChecked(): active_tags.add('cjk')
        if self.chk_greek.isChecked(): active_tags.add('greek')
        if self.chk_other.isChecked(): active_tags.add('other')
        
        ratio_mode = self.ratio_mode_combo.currentIndex()
        target_ratio = self.ratio_spin.value()
        op_ratio = self.ratio_op.currentText()
        target_len = self.len_spin.value()
        op_len = self.len_op.currentText()
        source_filter = self.source_filter_combo.currentData()
        
        self.filtered_indices = []

        # Разбиение blacklist и индекс глоссария строятся ОДИН раз на весь
        # проход по строкам, а не заново для каждой строки/кандидата — иначе
        # apply_filters (подключён к valueChanged/currentIndexChanged всех
        # фильтров, т.е. срабатывает на каждый тик спинбокса) даёт
        # квадратичную стоимость по строкам × кандидатам × (blacklist +
        # размер глоссария) (ui-dialogs-validation/runtime/10).
        blacklist_partition = self._blacklist_partition()
        glossary_index = self.glossary_controller.build_index(self.project_glossary)

        for i, item in enumerate(self.original_data):
            if item.get('_deleted'):
                continue

            item_source = item.get('source_type', 'system')
            if source_filter != 'all' and item_source != source_filter:
                continue

            # 1. Базовый фильтр по типу языка (по основному кандидату)
            if item.get('lang_tag') not in active_tags: continue

            payload = self._collect_visible_candidates_for_item(item, blacklist_partition)
            clean_text_lower = payload['clean_text_lower']
            remaining_candidates = payload['remaining_candidates']
            total_len, alien_chars, alien_ratio = payload['stats']
            search_haystack = clean_text_lower
            if item.get('term'):
                search_haystack += "\n" + str(item.get('term', '')).lower()

            # Если после фильтрации не осталось ни одного кандидата — скрываем строку.
            if not remaining_candidates:
                continue

            # Работает как "Поиск": требуем наличия всех слов фразы/слова в тексте.
            if self.whitelist_set and not any(
                self._phrase_matches_context(good, search_haystack)
                for good in self.whitelist_set
            ):
                continue

            # Обновляем данные для отображения в таблице (показываем только актуальные проблемы)
            remaining_candidates = self._sort_visible_candidates(
                remaining_candidates,
                item.get('term', ''),
            )
            display_terms = ", ".join(remaining_candidates[:3])
            if len(remaining_candidates) > 3: display_terms += "..."
            
            item['_display_term'] = display_terms
            item['_all_candidates'] = remaining_candidates
            item['_glossary_matches'] = [
                candidate for candidate in remaining_candidates
                if self._get_glossary_entries_for_term(candidate, index=glossary_index)
            ]
            # ------------------------------------

            # Перезаписываем статистику для отображения в колонке "Инфо"
            item['_current_stats'] = (total_len, alien_chars, alien_ratio)

            # --- ЧИСЛОВЫЕ ФИЛЬТРЫ ---
            val_to_check = alien_ratio if ratio_mode == 0 else alien_chars
            is_manual_user_item = item_source == 'user' and bool(remaining_candidates) and alien_chars == 0
            
            if not is_manual_user_item and not self._check_numeric_condition(val_to_check, op_ratio, target_ratio): continue
            if not self._check_numeric_condition(total_len, op_len, target_len): continue
                
            self.filtered_indices.append(i)
        
        self.current_page = 0
        filtered_set = set(self.filtered_indices)
        self.selected_indices = self.selected_indices.intersection(filtered_set)
        
        self.update_table_view()


    def update_table_view(self, save_ui=True):
        """
        Обновление таблицы с учетом пагинации.
        :param save_ui: Если True, сохраняет текущие правки из ячеек в память перед обновлением.
                        Если False, просто перерисовывает таблицу (используется после применения перевода).
        """
        if save_ui:
            self._save_current_view_changes()
        
        total_items = len(self.filtered_indices)
        max_page = max(0, (total_items - 1) // self.page_size)
        
        if self.current_page > max_page: self.current_page = max_page
        
        start_idx = self.current_page * self.page_size
        end_idx = min(start_idx + self.page_size, total_items)
        
        batch_indices = self.filtered_indices[start_idx:end_idx]
        
        # Обновляем UI элементы
        self.lbl_page_info.setText(f"Стр. {self.current_page + 1} из {max_page + 1}")
        self.btn_prev_page.setEnabled(self.current_page > 0)
        self.btn_next_page.setEnabled(self.current_page < max_page)
        
        self._update_counts_label()
        self.populate_table(batch_indices)
   
    def _update_counts_label(self):
        self.total_filtered_label.setText(f"Всего: {len(self.filtered_indices)} (Выбрано: {len(self.selected_indices)})")

    def _save_current_view_changes(self):
        """Сохраняем текст из виджетов в структуру данных."""
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 2)
            if not item: continue
            idx = item.data(Qt.ItemDataRole.UserRole)
            txt = item.text().strip()
            stored = self.original_data[idx].get('new_context', self.original_data[idx]['context'])
            if txt != stored: self.original_data[idx]['new_context'] = txt

    def populate_table(self, indices):
        self.table.blockSignals(True)

        self.table.clearContents()
        self.table.setRowCount(0)

        self.table.setRowCount(len(indices))

        # Индекс глоссария строится один раз на всю страницу, а не на
        # каждый термин каждой видимой строки внутри
        # _get_glossary_match_summary -> _get_glossary_entries_for_term
        # (ui-dialogs-validation/runtime/10, доработка): без него — полный
        # линейный проход по project_glossary на каждый из до 3 терминов
        # каждой строки на КАЖДУЮ перерисовку страницы.
        glossary_index = self.glossary_controller.build_index(self.project_glossary)

        for row, idx in enumerate(indices):
            data = self.original_data[idx]
            
            # 0. Checkbox
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            state = Qt.CheckState.Checked if idx in self.selected_indices else Qt.CheckState.Unchecked
            chk.setCheckState(state)
            chk.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            chk.setData(Qt.ItemDataRole.UserRole, idx) 
            
            # 1. Term
            display_term = data.get('_display_term', data['term'])
            loc = data.get('location_info', '')
            lang = data.get('lang_tag', '?').upper()
            source_label = SOURCE_TYPE_LABELS.get(data.get('source_type', 'system'), 'SYSTEM')
            
            term_item = QTableWidgetItem(f"{display_term}\n[{source_label} | {lang}] {loc}")
            term_item.setFlags(term_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if "Текст вне абзацев" in loc:
                term_item.setForeground(QtGui.QColor("#E74C3C"))

            if data.get('source_type') == 'user':
                term_item.setForeground(QtGui.QColor("#6DCFF6"))

            glossary_matches = data.get('_glossary_matches', [])
            if glossary_matches:
                term_item.setForeground(QtGui.QColor("#2ECC71"))
                tooltip_lines = ["Есть связанные записи в глоссарии:"]
                for term in glossary_matches[:3]:
                    tooltip_lines.append(self._get_glossary_match_summary(term, index=glossary_index))
                term_item.setToolTip("\n\n".join(line for line in tooltip_lines if line))
            
            # 2. Context
            original_ctx = data['context']
            current_ctx = data.get('new_context', original_ctx)
            
            ctx_item = QTableWidgetItem(current_ctx)
            ctx_item.setData(Qt.ItemDataRole.UserRole, idx)
            
            if current_ctx != original_ctx:
                ctx_item.setBackground(theme_manager.qcolor(EDITED_CONTEXT_FILL))
            
            # 3. Info
            tot, alien, ratio = data.get('_current_stats', data.get('stats', (0,0,0)))
            info_item = QTableWidgetItem(f"{tot} | {alien} | {ratio:.1f}%")
            info_item.setFlags(info_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            info_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if ratio > 40: info_item.setForeground(QtGui.QColor("#E74C3C"))
            elif ratio > 0: info_item.setForeground(QtGui.QColor("#F39C12"))
            else: info_item.setForeground(QtGui.QColor("#2ECC71"))

            # 4. Action Button (Menu)
            btn_widget = QWidget()
            btn_layout = QHBoxLayout(btn_widget)
            btn_layout.setContentsMargins(0, 0, 0, 0)
            btn_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            
            # Вместо простого игнора делаем меню действий
            action_btn = QPushButton("⚡")
            action_btn.setFixedSize(30, 24)
            action_btn.setToolTip("Меню действий: глоссарий, замены, фильтры, связанные вхождения")
            
            # Передаем индекс данных, чтобы достать кандидатов
            action_btn.clicked.connect(lambda ch, i=idx, btn=action_btn: self._show_row_action_menu(i, btn))
            
            btn_layout.addWidget(action_btn)
            
            self.table.setItem(row, 0, chk)
            self.table.setItem(row, 1, term_item)
            self.table.setItem(row, 2, ctx_item)
            self.table.setItem(row, 3, info_item)
            self.table.setCellWidget(row, 4, btn_widget)
        
        self.table.blockSignals(False)
    
    def _show_row_action_menu(self, data_index, button_widget):
        item_data = self.original_data[data_index]
        candidates = item_data.get('_all_candidates', [])
        
        unique_candidates = []
        seen = set()
        for c in candidates:
            if c.lower() not in seen:
                seen.add(c.lower())
                unique_candidates.append(c)
        
        # Показываем больше кандидатов
        top_candidates = unique_candidates[:15]
        
        menu = QMenu(self)
        # СТИЛИ МЕНЮ ДЛЯ РЕАКЦИИ НА НАВЕДЕНИЕ
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {theme_manager.color('panel_bg')};
                border: 1px solid {theme_manager.color('text_secondary')};
            }}
            QMenu::item {{
                padding: 6px 25px 6px 20px;
                color: {theme_manager.color('text_primary')};
                font-size: 10pt;
            }}
            QMenu::item:selected {{
                background-color: {theme_manager.color('info')};
                color: {theme_manager.color('accent_text')};
            }}
            QMenu::separator {{
                height: 1px;
                background: {theme_manager.color('text_secondary')};
                margin: 5px 0;
            }}
            QMenu::item:disabled {{
                color: {theme_manager.color('text_secondary')};
            }}
        """)

        edit_action = menu.addAction("Редактировать")
        edit_action.triggered.connect(lambda: self._start_context_edit(data_index))

        open_context_action = menu.addAction("Открыть контекст")
        open_context_action.triggered.connect(lambda: self._show_context_preview(data_index))

        go_to_chapter_action = menu.addAction("Перейти к главе в проверке")
        go_to_chapter_action.setToolTip("Закрыть помощник и выбрать эту главу в основном окне проверки.")
        go_to_chapter_action.setEnabled(bool(item_data.get('internal_html_path')))
        go_to_chapter_action.triggered.connect(lambda: self._request_chapter_navigation(data_index))

        mark_retry_action = menu.addAction("🔄 Пометить главу к переотправке")
        mark_retry_action.setToolTip("Пометить эту главу к повторному переводу в основном окне проверки.")
        mark_retry_action.setEnabled(bool(item_data.get('internal_html_path')))
        mark_retry_action.triggered.connect(lambda: self._mark_single_chapter_for_retry(data_index))

        menu.addSeparator()

        if item_data.get('source_type') == 'user' and item_data.get('entry_id'):
            delete_mark_action = menu.addAction("Удалить пометку из проекта")
            delete_mark_action.triggered.connect(lambda: self._delete_user_mark(data_index))
            menu.addSeparator()

        glossary_menu = menu.addMenu("📘 Глоссарий и замены")
        if top_candidates:
            menu_terms = top_candidates[:10]
            # Один проход по всем строкам на всю пачку терминов и один
            # индекс глоссария вместо 10 отдельных full-scan на открытие
            # меню (ui-dialogs-validation/runtime/10).
            related_counts = self._count_related_occurrences_batch(menu_terms)
            glossary_index = self.glossary_controller.build_index(self.project_glossary)
            for term in menu_terms:
                related_count = related_counts.get(str(term or '').strip().lower(), 0)
                existing_entries = self._get_glossary_entries_for_term(term, index=glossary_index)
                submenu_title = f"{term} [{related_count}]"
                if existing_entries:
                    submenu_title += f" | G:{len(existing_entries)}"

                term_menu = glossary_menu.addMenu(submenu_title)
                glossary_action = term_menu.addAction(
                    "Изменить термин в глоссарии…" if existing_entries else "Добавить в глоссарий…"
                )
                glossary_action.triggered.connect(
                    lambda checked=False, t=term: self._open_glossary_term_dialog(
                        t,
                        replace_in_occurrences_default=False,
                    )
                )

                replace_action = term_menu.addAction("Заменить перевод термина…")
                replace_action.triggered.connect(
                    lambda checked=False, t=term: self._open_glossary_term_dialog(
                        t,
                        replace_in_occurrences_default=True,
                    )
                )

                delete_action = term_menu.addAction("Удалить ошибочный термин из глоссария")
                delete_action.setEnabled(bool(existing_entries))
                delete_action.triggered.connect(lambda checked=False, t=term: self._delete_term_from_glossary(t))

                term_menu.addSeparator()
                focus_action = term_menu.addAction(f"Показать связанные вхождения ({related_count})")
                focus_action.triggered.connect(lambda checked=False, t=term: self._focus_on_related_occurrences(t))
        else:
            dummy_glossary = glossary_menu.addAction("Нет терминов для действий с глоссарием")
            dummy_glossary.setEnabled(False)

        menu.addSeparator()

        # --- Раздел White List (Требовать) ---
        if top_candidates:
            title_white = menu.addAction("🟢 Требовать ВСЕ")
            title_white.setToolTip("Добавить все слова ниже в список обязательных")
            title_white.triggered.connect(lambda: self._add_multiple_filter_tags(top_candidates, 'white'))
            if len(top_candidates) > 1:
                combo_phrase = " ".join(top_candidates)
                combo_preview = " & ".join(f'"{t}"' for t in top_candidates)
                combo_white = menu.addAction(f"   🔗 Комбинация: {combo_preview}")
                combo_white.setToolTip("Показывать строку только если контекст содержит ВСЕ эти слова одновременно")
                combo_white.triggered.connect(lambda ch=False, p=combo_phrase: self._add_filter_tag(p, 'white'))
            for term in top_candidates:
                action = menu.addAction(f'   + "{term}"')
                action.triggered.connect(lambda ch, t=term: self._add_filter_tag(t, 'white'))
        else:
            dummy_w = menu.addAction("🟢 Требовать (нет слов)")
            dummy_w.setEnabled(False)

        menu.addSeparator()

        # --- Раздел Black List (Скрыть) ---
        if top_candidates:
            title_black = menu.addAction("🔴 Скрыть ВСЕ")
            title_black.setToolTip("Добавить все слова ниже в список исключений")
            title_black.triggered.connect(lambda: self._add_multiple_filter_tags(top_candidates, 'black'))
            if len(top_candidates) > 1:
                combo_phrase = " ".join(top_candidates)
                combo_preview = " & ".join(f'"{t}"' for t in top_candidates)
                combo_black = menu.addAction(f"   🔗 Комбинация: {combo_preview}")
                combo_black.setToolTip("Скрывать строку только если контекст содержит ВСЕ эти слова одновременно")
                combo_black.triggered.connect(lambda ch=False, p=combo_phrase: self._add_filter_tag(p, 'black'))
            for term in top_candidates:
                action = menu.addAction(f'   - "{term}"')
                action.triggered.connect(lambda ch, t=term: self._add_filter_tag(t, 'black'))
        else:
            dummy_b = menu.addAction("🔴 Скрыть (нет слов)")
            dummy_b.setEnabled(False)



        # Показываем меню
        menu.exec(button_widget.mapToGlobal(button_widget.rect().bottomLeft()))

    def _build_chapter_navigation_payload(self, data_index):
        item_data = self.original_data[data_index]
        occurrences = item_data.get('occurrences') or []
        literal_html = ""
        for occurrence in occurrences:
            literal_html = occurrence.get('literal_html') or ""
            if literal_html:
                break

        context = item_data.get('new_context', item_data.get('context', ''))
        context_preview = item_data.get('context_preview') or ""
        if not context_preview and context:
            try:
                context_preview = BeautifulSoup(context, 'html.parser').get_text(" ", strip=True)
            except Exception:
                context_preview = str(context)

        return {
            'internal_html_path': item_data.get('internal_html_path'),
            'term': item_data.get('term') or item_data.get('_display_term') or "",
            'source_type': item_data.get('source_type', 'system'),
            'context': context,
            'context_preview': context_preview,
            'literal_html': literal_html,
            'location_info': item_data.get('location_info', ''),
        }

    def _request_chapter_navigation(self, data_index):
        self._save_current_view_changes()
        payload = self._build_chapter_navigation_payload(data_index)
        if not payload.get('internal_html_path'):
            QMessageBox.information(
                self,
                "Переход недоступен",
                "Для этой строки не удалось определить файл главы."
            )
            return

        self.navigate_to_chapter_requested.emit(payload)
        self.reject()

    def _mark_single_chapter_for_retry(self, data_index):
        item_data = self.original_data[data_index]
        internal_path = item_data.get('internal_html_path')
        if not internal_path:
            QMessageBox.information(
                self,
                "Переход недоступен",
                "Для этой строки не удалось определить файл главы."
            )
            return

        self.mark_chapters_for_retry_requested.emit([internal_path])

        occurrences = item_data.get('occurrences', [])
        new_occurrences = [occ for occ in occurrences if occ.get('internal_html_path') != internal_path]
        item_data['occurrences'] = new_occurrences
        remaining_paths = list(dict.fromkeys(occ.get('internal_html_path') for occ in new_occurrences if occ.get('internal_html_path')))

        term = item_data.get('term') or item_data.get('_display_term') or os.path.basename(internal_path)

        if not remaining_paths:
            # Сразу скрываем эти строки в текущем окне
            for item in self.original_data:
                if item.get('internal_html_path') == internal_path:
                    item['_deleted'] = True
            self.apply_filters()
            QMessageBox.information(
                self,
                "Глава помечена",
                f"Глава '{os.path.basename(internal_path)}' помечена к переотправке и скрыта.\n"
                f"Термин: {term}"
            )
        else:
            item_data['internal_html_path'] = remaining_paths[0]
            self.apply_filters()
            QMessageBox.information(
                self,
                "Глава помечена",
                f"Глава '{os.path.basename(internal_path)}' помечена к переотправке.\n\n"
                f"Эта же недопереведённая строка найдена ещё в {len(remaining_paths)} других главах, поэтому она осталась в списке."
            )

    def _mark_selected_chapters_for_retry(self):
        unique_paths = set()
        for data_index in self.selected_indices:
            if data_index < len(self.original_data):
                path = self.original_data[data_index].get('internal_html_path')
                if path:
                    unique_paths.add(path)

        if not unique_paths:
            QMessageBox.warning(
                self,
                "Ничего не выбрано",
                "Среди выбранных строк нет глав с определённым путём файла."
            )
            return

        self.mark_chapters_for_retry_requested.emit(list(unique_paths))

        hidden_count = 0
        remained_count = 0

        # Сразу скрываем или обновляем эти строки в текущем окне
        for item in self.original_data:
            if item.get('_deleted'):
                continue

            cur_path = item.get('internal_html_path')
            if cur_path in unique_paths:
                occurrences = item.get('occurrences', [])
                new_occurrences = [occ for occ in occurrences if occ.get('internal_html_path') not in unique_paths]
                item['occurrences'] = new_occurrences

                remaining_paths = list(dict.fromkeys(occ.get('internal_html_path') for occ in new_occurrences if occ.get('internal_html_path')))

                if not remaining_paths:
                    item['_deleted'] = True
                    hidden_count += 1
                else:
                    item['internal_html_path'] = remaining_paths[0]
                    remained_count += 1

        self.apply_filters()

        msg = f"Помечено глав к переотправке: {len(unique_paths)}."
        if remained_count > 0:
            msg += f"\n\nНекоторые из проблем (уникальных строк: {remained_count}) встречаются в других непомеченных главах, поэтому они остались в списке."

        QMessageBox.information(
            self,
            "Главы помечены",
            msg
        )

    def _start_context_edit(self, data_index):
        for row in range(self.table.rowCount()):
            ctx_item = self.table.item(row, 2)
            if not ctx_item:
                continue
            if ctx_item.data(Qt.ItemDataRole.UserRole) != data_index:
                continue

            self.table.setCurrentCell(row, 2)
            self.table.scrollToItem(ctx_item)
            self.table.editItem(ctx_item)
            return

        QMessageBox.information(
            self,
            "Редактирование недоступно",
            "Элемент сейчас не виден в таблице. Снимите фильтры или откройте нужную страницу."
        )

    def _show_context_preview(self, data_index):
        item_data = self.original_data[data_index]
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Контекст: {item_data.get('term', '')[:80]}")
        dialog.resize(760, 520)

        layout = QVBoxLayout(dialog)
        source_key = item_data.get('source_type', 'system')
        source_label = "Пользовательская" if source_key == 'user' else "Системная"
        meta_label = QLabel(
            f"<b>{item_data.get('term', '')}</b><br>"
            f"{source_label} пометка<br>"
            f"{item_data.get('location_info', '')}"
        )
        meta_label.setWordWrap(True)
        layout.addWidget(meta_label)

        context_view = QTextEdit()
        context_view.setReadOnly(True)
        context_view.setPlainText(item_data.get('context_preview') or item_data.get('context', ''))
        layout.addWidget(context_view)

        previews = item_data.get('occurrence_previews') or []
        if previews:
            layout.addWidget(QLabel("<b>Вхождения:</b>"))
            preview_box = QTextEdit()
            preview_box.setReadOnly(True)
            preview_box.setPlainText("\n\n".join(previews))
            preview_box.setMaximumHeight(180)
            layout.addWidget(preview_box)

        button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        button_box.rejected.connect(dialog.reject)
        button_box.accepted.connect(dialog.accept)
        layout.addWidget(button_box)

        exec_dialog(self, dialog)

    def _get_project_manager(self):
        def has_project_manager(node):
            return bool(getattr(node, 'project_manager', None))

        node = find_ancestor_by_predicate(getattr(self, '_validator_host', None), has_project_manager)
        if node is None:
            node = find_ancestor_by_predicate(self.parent(), has_project_manager)
        return node.project_manager if node is not None else None

    def _delete_user_mark(self, data_index):
        item_data = self.original_data[data_index]
        entry_id = item_data.get('entry_id')
        if not entry_id:
            return

        answer = QMessageBox.question(
            self,
            "Удалить пометку",
            f"Удалить пользовательскую пометку \"{item_data.get('term', '')}\" из проекта?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        project_manager = self._get_project_manager()
        if not project_manager:
            QMessageBox.warning(self, "Проект недоступен", "Не удалось получить менеджер проекта.")
            return

        removed_count = project_manager.remove_user_problem_terms([entry_id])
        if removed_count <= 0:
            QMessageBox.warning(self, "Не удалено", "Пометка уже отсутствует в проекте или не была удалена.")
            return

        item_data['_deleted'] = True
        self.selected_indices.discard(data_index)
        self.apply_filters()

        parent = self.parent()
        if parent and hasattr(parent, '_recalc_untranslated_stats_ui'):
            parent._recalc_untranslated_stats_ui()

    def _add_multiple_filter_tags(self, terms, list_type):
        """Пакетное добавление списка терминов."""
        updated = False
        target_set = self.whitelist_set if list_type == 'white' else self.blacklist_set
        
        for term in terms:
            t = term.lower()
            if t not in target_set:
                target_set.add(t)
                updated = True
        
        if updated:
            self._update_tags_info_label()
            self.apply_filters()

    def _add_filter_tag(self, term, list_type):
        term = term.lower()
        if list_type == 'white':
            self.whitelist_set.add(term)
        else:
            self.blacklist_set.add(term)
            
        self._update_tags_info_label()
        self.apply_filters()

    def _on_cell_changed(self, row, col):
        """Обработка кликов по чекбоксам для обновления глобального множества."""
        if col == 0:
            item = self.table.item(row, 0)
            idx = item.data(Qt.ItemDataRole.UserRole)
            if item.checkState() == Qt.CheckState.Checked:
                self.selected_indices.add(idx)
            else:
                self.selected_indices.discard(idx)
            self._update_counts_label()

    def toggle_visible_selection(self, check):
        """Меняет состояние только для ВИДИМЫХ на странице элементов."""
        self.table.blockSignals(True)
        state = Qt.CheckState.Checked if check else Qt.CheckState.Unchecked
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            idx = item.data(Qt.ItemDataRole.UserRole)
            item.setCheckState(state)
            if check:
                self.selected_indices.add(idx)
            else:
                self.selected_indices.discard(idx)
        self.table.blockSignals(False)
        self._update_counts_label()

    def _clear_selected_content(self):
        """
        Очищает текст. Показывает диалог с выбором:
        - для ФИЗИЧЕСКИ выделенных (синим) строк
        - для всех ОТМЕЧЕННЫХ галочками строк
        """
        # Создаем диалог выбора
        msg = QMessageBox(self)
        msg.setWindowTitle("Выбор режима очистки")
        msg.setText("Какой текст вы хотите очистить?")
        msg.setIcon(QMessageBox.Icon.Question)
        
        b_selected = msg.addButton("Выделенное курсором", QMessageBox.ButtonRole.ActionRole)
        b_checked = msg.addButton("Отмеченное флажками", QMessageBox.ButtonRole.ActionRole)
        b_cancel = msg.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        
        msg.exec()
        
        clicked_button = msg.clickedButton()
        
        if clicked_button == b_cancel or clicked_button is None:
            return # Пользователь отменил

        # --- Вариант 1: Очистка выделенного курсором (старое поведение) ---
        if clicked_button == b_selected:
            selected_items = self.table.selectedItems()
            if not selected_items:
                QMessageBox.warning(self, "Ничего не выделено", "Выделите строки мышкой (через Shift/Ctrl), текст которых нужно очистить.")
                return

            rows = sorted(list(set(item.row() for item in selected_items)))
            count = self._clear_context_rows(rows)

            if count > 0:
                QMessageBox.information(self, "Очищено", f"Очищен текст в {count} выделенных строках.")

        # --- Вариант 2: Очистка всех отмеченных флагом ---
        elif clicked_button == b_checked:
            if not self.selected_indices:
                QMessageBox.warning(self, "Ничего не отмечено", "Нет элементов, отмеченных флагом.")
                return
            
            # Сначала сохраняем любые ручные правки на текущей странице
            self._save_current_view_changes()

            count = 0
            # Проходим по всем отмеченным индексам (даже на других страницах)
            for idx in self.selected_indices:
                self.original_data[idx]['new_context'] = ""
                count += 1
                
            # Важно! Обновляем всю таблицу, так как изменения могли затронуть другие страницы
            self.update_table_view(save_ui=False)
            
            if count > 0:
                QMessageBox.information(self, "Очищено", f"Очищен текст в {count} отмеченных флагом строках.")

    def _clear_context_rows(self, rows):
        """Очищает контекст в строках таблицы и помечает их. Возвращает число очищенных."""
        fill = theme_manager.qcolor(CLEARED_CONTEXT_FILL)
        count = 0
        for row in rows:
            ctx_item = self.table.item(row, 2)
            if not ctx_item: continue

            idx = ctx_item.data(Qt.ItemDataRole.UserRole)
            self.original_data[idx]['new_context'] = ""
            ctx_item.setText("")
            ctx_item.setBackground(fill)
            count += 1
        return count

    def _start_ai_translation(self):
        # 1. Сначала сохраняем ручные правки, если они были до нажатия кнопки
        self._save_current_view_changes()
        
        if not self.selected_indices:
            return QMessageBox.warning(self, "Ничего не выбрано", "Нет отмеченных элементов для перевода.")
            
        sorted_indices = sorted(list(self.selected_indices))
        
        # 2. Формируем список задач
        tasks_list = []
        batch_size = self.page_size
        
        for i in range(0, len(sorted_indices), batch_size):
            batch_indices = sorted_indices[i : i + batch_size]
            html_parts = []
            for idx in batch_indices:
                data_item = self.original_data[idx]
                # Берем текущий контекст (даже если он уже правился руками)
                txt = data_item.get('new_context', data_item['context'])
                uid = f"{idx}"
                html_parts.append(f'<p data-id="{uid}">{txt}</p>')
            
            full_html = "<html><body>" + "\n".join(html_parts) + "</body></html>"
            tasks_list.append(full_html)

        # 3. Запускаем диалог
        settings_owner = getattr(self, '_validator_host', None)
        if not (settings_owner and hasattr(settings_owner, 'settings_manager')):
            settings_owner = self.parent()
        if not (settings_owner and hasattr(settings_owner, 'settings_manager')): return
        
        page = AITranslationPage(tasks_list, settings_owner.settings_manager, self)
        
        def on_result(results):
            if not results: return
            
            updated_count = 0
            
            for html_res in results:
                try:
                    soup = BeautifulSoup(html_res, 'html.parser')
                    for p in soup.find_all('p', attrs={'data-id': True}):
                        uid = p['data-id']
                        try:
                            idx = int(uid)
                            new_txt = p.decode_contents()
                            
                            # Обновляем данные в памяти
                            self.original_data[idx]['new_context'] = new_txt
                            
                            # Раньше тут снималось выделение, теперь оставляем:
                            # self.selected_indices.discard(idx) 
                            
                            updated_count += 1
                        except Exception:
                            pass
                except Exception as e:
                    print(f"Error parsing result: {e}")
            
            # ВАЖНО: Вызываем обновление с save_ui=False, 
            # чтобы старый текст из ячеек не перезаписал только что полученный перевод
            self.update_table_view(save_ui=False)
            
            QMessageBox.information(self, "Готово", f"Успешно обновлено строк: {updated_count}")

        page.result_ready.connect(on_result)
        self.request_push.emit(page)


    def accept(self):
        self._save_current_view_changes()
        self.changes.clear()
        for item in self.original_data:
            if 'new_context' in item and item['new_context'] != item['context']:
                self.changes.append(item.copy())
        
        if not self.changes:
            self.result_ready.emit(True)
            return

        msg = QMessageBox(self)
        msg.setWindowTitle("Применение")
        msg.setText(f"Изменений: {len(self.changes)}.")
        msg.setInformativeText("Как применить?")
        
        b_save = msg.addButton("Применить и Сохранить", QMessageBox.ButtonRole.AcceptRole)
        b_apply = msg.addButton("Только в память", QMessageBox.ButtonRole.YesRole)
        b_cancel = msg.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        
        msg.exec()
        
        if msg.clickedButton() == b_cancel or msg.clickedButton() is None: 
            return

        self._should_save_immediately = (msg.clickedButton() == b_save)
        self.result_ready.emit(True)

    def reject(self):
        self.result_ready.emit(False)

    def should_save_immediately(self): return getattr(self, '_should_save_immediately', False)
    def get_changes(self): return self.changes

    def save_filter_state(self):
        """Сохраняет текущее состояние фильтров в словарь для кеширования."""
        return {
            'blacklist_set': set(self.blacklist_set),
            'whitelist_set': set(self.whitelist_set),
            'chk_latin': self.chk_latin.isChecked(),
            'chk_cjk': self.chk_cjk.isChecked(),
            'chk_greek': self.chk_greek.isChecked(),
            'chk_other': self.chk_other.isChecked(),
            'ratio_mode_index': self.ratio_mode_combo.currentIndex(),
            'ratio_op': self.ratio_op.currentText(),
            'ratio_value': self.ratio_spin.value(),
            'len_op': self.len_op.currentText(),
            'len_value': self.len_spin.value(),
            'source_filter': self.source_filter_combo.currentData(),
            'page_size': self.spin_page_size.value(),
            'current_page': self.current_page,
            'selected_indices': set(self.selected_indices),
        }

    def restore_filter_state(self, state, *, restore_selection=False):
        """Восстанавливает состояние фильтров из словаря. Не вызывает apply_filters многократно.

        restore_selection=True использовать только когда данные (fingerprint) не изменились.
        """
        if not state:
            return

        widgets_to_block = [
            self.chk_latin, self.chk_cjk, self.chk_greek, self.chk_other,
            self.ratio_mode_combo, self.ratio_op, self.ratio_spin,
            self.len_op, self.len_spin, self.source_filter_combo,
            self.spin_page_size,
        ]
        for w in widgets_to_block:
            w.blockSignals(True)

        self.blacklist_set = set(state.get('blacklist_set', set()))
        self.whitelist_set = set(state.get('whitelist_set', set()))

        self.chk_latin.setChecked(state.get('chk_latin', True))
        self.chk_cjk.setChecked(state.get('chk_cjk', True))
        self.chk_greek.setChecked(state.get('chk_greek', True))
        self.chk_other.setChecked(state.get('chk_other', True))

        self.ratio_mode_combo.setCurrentIndex(state.get('ratio_mode_index', 0))
        self.ratio_op.setCurrentText(state.get('ratio_op', '>'))
        self.ratio_spin.setValue(state.get('ratio_value', 0.0))
        self.len_op.setCurrentText(state.get('len_op', '>'))
        self.len_spin.setValue(state.get('len_value', 0))

        source_index = max(0, self.source_filter_combo.findData(state.get('source_filter', 'all')))
        self.source_filter_combo.setCurrentIndex(source_index)

        self.page_size = state.get('page_size', 50)
        self.spin_page_size.setValue(self.page_size)

        for w in widgets_to_block:
            w.blockSignals(False)

        self._update_tags_info_label()
        self.apply_filters()

        if restore_selection:
            # Восстанавливаем выделение и страницу только если данные те же
            saved_selection = state.get('selected_indices', set())
            valid_selection = saved_selection & set(self.filtered_indices)
            self.selected_indices = valid_selection if valid_selection else set(self.filtered_indices)
            saved_page = state.get('current_page', 0)
            total_pages = max(1, (len(self.filtered_indices) + self.page_size - 1) // self.page_size)
            self.current_page = min(saved_page, total_pages - 1)
        else:
            self.selected_indices = set(self.filtered_indices)
            self.current_page = 0

        self.update_table_view()


class UntranslatedFixerDialog(
    PageDialogProxyMixin,
    QDialog,
    metaclass=make_page_delegating_meta(UntranslatedFixerPage),
):
    """Modal wrapper hosting UntranslatedFixerPage for the legacy exec() API."""

    navigate_to_chapter_requested = pyqtSignal(dict)
    mark_chapters_for_retry_requested = pyqtSignal(list)

    def __init__(self, data_list, parent=None, initial_source_filter='all'):
        super().__init__(parent)
        self.setWindowTitle("Помощник исправления недопереводов")
        self.page = UntranslatedFixerPage(data_list, parent, initial_source_filter=initial_source_filter)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.page)
        self.page.navigate_to_chapter_requested.connect(self.navigate_to_chapter_requested.emit)
        self.page.mark_chapters_for_retry_requested.connect(self.mark_chapters_for_retry_requested.emit)
        self.page.result_ready.connect(self._on_result)

    def _on_result(self, accepted: bool):
        self.done(QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected)

    def closeEvent(self, event):
        self.page.reject()
        event.accept()


# --- ДИАЛОГ ПЕРЕВОДА (ОБНОВЛЕННЫЙ v6: Dark Theme UI) ---
def build_translation_tasks_from_data_items(data_items, batch_size=50):
    tasks_list = []
    if batch_size <= 0:
        batch_size = 50

    for i in range(0, len(data_items), batch_size):
        batch_items = data_items[i:i + batch_size]
        html_parts = []
        for idx, data_item in batch_items:
            txt = data_item.get('new_context', data_item['context'])
            html_parts.append(f'<p data-id="{idx}">{txt}</p>')

        full_html = "<html><body>" + "\n".join(html_parts) + "</body></html>"
        tasks_list.append(full_html)

    return tasks_list


class AITranslationPage(TokenUsageTrackerMixin, ShellPage):
    """
    Адаптированная страница для сессии перевода недопереведенных фрагментов.
    Версия 6.0: 
    - Горизонтальная компоновка настроек (Label -> Spinbox).
    - Адаптация под темную тему (цвета текста, прозрачная кнопка).
    - Синхронизация с моделью.
    """
    result_ready = pyqtSignal(list)
    finished = pyqtSignal(int)
    # pcluster-03: единственное реальное расхождение с
    # ConsistencyValidatorPage._update_token_usage_label — текст тултипа.
    _token_usage_tooltip_scope = "текущую AI-сессию"

    def __init__(
        self,
        tasks_payloads,
        settings_manager,
        parent=None,
        session_settings=None,
        provider_id=None,
        active_keys=None,
        auto_start=False,
        suppress_popups=False,
    ):
        super().__init__(parent)
        
        app = QApplication.instance()
        if not hasattr(app, 'event_bus') or not hasattr(app, 'engine'):
            raise RuntimeError("AITranslationDialog requires a global event_bus and engine.")
        self.bus = app.event_bus
        self.engine = app.engine
        self.task_manager = self.engine.task_manager
        
        self.tasks_payloads = tasks_payloads if isinstance(tasks_payloads, list) else [tasks_payloads]
        self.settings_manager = settings_manager
        self.session_settings = session_settings or {}
        self.initial_provider_id = provider_id
        self.initial_active_keys = list(active_keys or [])
        self.auto_start = bool(auto_start)
        self.suppress_popups = bool(suppress_popups)
        self.finish_reason = ""

        self.translated_results = []
        self.is_session_active = False
        self._session_run_id = None
        self._owned_session_id = None
        # Снимок общей очереди (app.task_manager == engine.task_manager),
        # снятый перед первым clear_all_queues() этой страницы, — чтобы
        # вернуть чужие задачи (главы главного окна) на место после
        # завершения AI-сессии фиксера. None, пока ничего не сохранено.
        self._preserved_queue_snapshot = None
        self._token_input_total = 0
        self._token_output_total = 0
        self._token_total = 0

        self.page_title = f"AI-ассистент перевода ({len(self.tasks_payloads)} пакетов)"
        
        self._init_ui()
        self.bus.event_posted.connect(self._on_global_event)
        
        # Первичная синхронизация настроек модели
        self._on_external_model_changed()
        self._apply_initial_session_settings()

        if self.auto_start:
            QTimer.singleShot(0, self.start_auto_session)

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        
        # 1. Ключи
        self.key_widget = KeyManagementWidget(self.settings_manager, self, include_translation_only=True)
        distribution_group = self.key_widget.findChild(QWidget, "distribution_group")
        if distribution_group: distribution_group.setVisible(False)
        main_layout.addWidget(self.key_widget)

        # 2. Модель и Лог
        middle_panel_layout = QHBoxLayout()
        self.model_settings_widget = ModelSettingsWidget(self)
        self.model_settings_widget.set_provider_event_source(self.key_widget)
        
        # Скрываем лишнее
        for name in ["rpm_row", "concurrent_row", "right_column_widget"]:
            widget_to_hide = self.model_settings_widget.findChild(QWidget, name)
            if widget_to_hide: widget_to_hide.setVisible(False)
            
        self.model_settings_widget.model_combo.currentIndexChanged.connect(self._on_external_model_changed)
        middle_panel_layout.addWidget(self.model_settings_widget, 1)

        log_group = QGroupBox("Лог выполнения")
        log_layout = QVBoxLayout(log_group)
        self.log_widget = LogWidget(self)
        log_layout.addWidget(self.log_widget)
        middle_panel_layout.addWidget(log_group, 1)
        
        main_layout.addLayout(middle_panel_layout)

        # 3. Промпт
        self.prompt_widget = PresetWidget(
            parent=self,
            preset_name="Промпт исправления",
            default_prompt_func=api_config.default_untranslated_prompt,
            load_presets_func=self.settings_manager.load_untranslated_prompts,
            save_presets_func=self.settings_manager.save_untranslated_prompts,
            get_last_text_func=self.settings_manager.get_last_untranslated_prompt_text,
            get_last_preset_func=self.settings_manager.get_last_untranslated_prompt_preset_name,
            save_last_preset_func=self.settings_manager.save_last_untranslated_prompt_preset_name
        )
        self.prompt_widget.load_last_session_state()
        main_layout.addWidget(self.prompt_widget)

        # 4. НИЖНЯЯ ПАНЕЛЬ
        bottom_frame = QFrame()
        bottom_frame.setFrameShape(QFrame.Shape.StyledPanel)
        bottom_layout = QHBoxLayout(bottom_frame)
        bottom_layout.setContentsMargins(10, 10, 10, 10)
        
        # -- Группа настроек производительности --
        perf_layout = QHBoxLayout()
        perf_layout.setSpacing(20) # Чуть больше отступа между группами
        
        # Helper: Горизонтальная компоновка [Текст] [Спинбокс]
        def create_param_widget(title, spinbox):
            w = QWidget()
            l = QHBoxLayout(w) # <-- QHBoxLayout для горизонтали
            l.setContentsMargins(0, 0, 0, 0)
            l.setSpacing(8)
            lbl = QLabel(title)
            # Цвет #ccc хорошо читается на темном фоне
            lbl.setStyleSheet(f"font-size: 9pt; color: {theme_manager.color('text_muted')};")
            l.addWidget(lbl)
            l.addWidget(spinbox)
            return w

        # Threads
        self.threads_spin = QSpinBox()
        self.threads_spin.setRange(1, 20); self.threads_spin.setValue(1)
        self.threads_spin.setToolTip("Количество потоков (воркеров).")
        self.threads_spin.setMinimumWidth(70)
        
        # RPM
        self.rpm_spin = QSpinBox()
        self.rpm_spin.setRange(1, 1000); self.rpm_spin.setValue(10)
        self.rpm_spin.setToolTip("Лимит запросов в минуту (на один ключ).")
        self.rpm_spin.setMinimumWidth(70)
        
        # Concurrent
        self.concurrent_spin = QSpinBox()
        self.concurrent_spin.setRange(1, 50); self.concurrent_spin.setValue(1)
        self.concurrent_spin.setToolTip("Параллельных запросов внутри одного потока.")
        self.concurrent_spin.setMinimumWidth(70)
        
        perf_layout.addWidget(create_param_widget("Потоки:", self.threads_spin))
        perf_layout.addWidget(create_param_widget("RPM:", self.rpm_spin))
        perf_layout.addWidget(create_param_widget("Параллельно:", self.concurrent_spin))
        
        # Load info
        info_container = QWidget()
        info_layout = QVBoxLayout(info_container)
        info_layout.setContentsMargins(0,0,0,0)
        info_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.load_info_label = QLabel("~ ? зад/поток")
        self.load_info_label.setStyleSheet(f"color: {theme_manager.color('text_muted')}; font-size: 9pt; margin-left: 5px;")
        info_layout.addWidget(self.load_info_label)
        
        perf_layout.addWidget(info_container)

        self.token_usage_label = QLabel("Токены: 0")
        self.token_usage_label.setStyleSheet(f"color: {theme_manager.color('text_muted')}; font-size: 9pt;")
        self.token_usage_label.setToolTip("Оценка токенов, потраченных в текущей AI-сессии.")
        perf_layout.addWidget(self.token_usage_label)
        
        bottom_layout.addLayout(perf_layout)
        bottom_layout.addStretch()
        
        # -- Кнопки --
        self.btn_apply = QPushButton("Применить полученные (0)")
        self.btn_apply.setEnabled(False)
        self.btn_apply.setMinimumWidth(180)
        # Стартовый стиль: прозрачный
        self.btn_apply.setStyleSheet(f"background-color: transparent; color: {theme_manager.color('text_secondary')}; border: 1px solid {theme_manager.color('text_secondary')}; border-radius: 4px; padding: 6px;")
        
        self.start_stop_btn = QPushButton(f"🚀 Начать перевод")
        self.start_stop_btn.setMinimumWidth(150)
        self.start_stop_btn.setStyleSheet("font-weight: bold; font-size: 11pt; padding: 6px;")
        
        self.cancel_close_btn = QPushButton("Закрыть")
        
        bottom_layout.addWidget(self.btn_apply)
        bottom_layout.addWidget(self.start_stop_btn)
        bottom_layout.addWidget(self.cancel_close_btn)
        
        main_layout.addWidget(bottom_frame)
        
        # Коннекторы
        self.start_stop_btn.clicked.connect(self._on_start_stop_clicked)
        self.cancel_close_btn.clicked.connect(self.reject) 
        self.btn_apply.clicked.connect(self.accept) 
        
        self.key_widget.active_keys_changed.connect(self._update_threads_limit)
        self.threads_spin.valueChanged.connect(self._update_load_info)
        
        self.key_widget.provider_combo.currentIndexChanged.emit(self.key_widget.provider_combo.currentIndex())
        self._update_threads_limit()

    def _update_apply_button(self):
        """Обновляет состояние кнопки применения."""
        count = len(self.translated_results)
        should_be_active = (count > 0) and (not self.is_session_active)

        self.btn_apply.setEnabled(should_be_active)
        self.btn_apply.setText(f"Применить полученные ({count})")

        if should_be_active:
            # Активная: Зеленая
            self.btn_apply.setStyleSheet(f"background-color: {theme_manager.color('success')}; color: {theme_manager.color('accent_text')}; font-weight: bold; padding: 6px; border-radius: 4px;")
        else:
            # Неактивная: Прозрачная с рамкой (под темную тему)
            self.btn_apply.setStyleSheet(f"background-color: transparent; color: {theme_manager.color('text_secondary')}; border: 1px solid {theme_manager.color('text_secondary')}; border-radius: 4px; padding: 6px;")

    def _on_external_model_changed(self):
        settings = self.model_settings_widget.get_settings()
        model_name = settings.get('model')
        if not model_name: return

        model_cfg = api_config.all_models().get(model_name, {})
        provider_id = model_cfg.get('provider')
        
        rec_rpm = 10
        rec_concurrent = 1
        
        if provider_id:
            prov_cfg = api_config.api_providers().get(provider_id, {})
            if prov_cfg.get('rpm'): rec_rpm = prov_cfg.get('rpm')
        
        if model_cfg.get('rpm'): rec_rpm = model_cfg.get('rpm')
        if model_cfg.get('max_concurrent_requests'): 
            rec_concurrent = model_cfg.get('max_concurrent_requests')
            
        if rec_concurrent == 0: rec_concurrent = 5 
        
        self.rpm_spin.setValue(rec_rpm)
        self.concurrent_spin.setValue(rec_concurrent)

    def _check_can_close(self):
        if self.is_session_active:
            if self.engine and self.engine.session_id:
                self._on_start_stop_clicked()
                return False
            # is_session_active выставляется оптимистично в
            # _on_start_stop_clicked() ДО того, как движок реально подтвердит
            # старт событием session_started (translation_engine.py молча
            # игнорирует start_session_requested, если сессия уже занята
            # кем-то другим). Если у движка нет session_id — нашего запуска
            # не существует и session_started/session_finished для него не
            # придут никогда: _on_start_stop_clicked() тоже не сделал бы
            # ничего (ветка отправки manual_stop_requested требует
            # engine.session_id), и страница осталась бы невыходимой
            # навсегда. Разблокируем её сами и вернём чужую очередь на место.
            self._abort_stuck_session_start()

        # В авто-режиме (suppress_popups) модальный вопрос показывать нельзя —
        # диалог скрыт (dialog.hide()), и невидимое модальное окно повесило
        # бы автоматический пайплайн; выход в этом случае всегда разрешён.
        if self.translated_results and not self.suppress_popups:
            reply = QMessageBox.question(
                self,
                "Несохраненные результаты",
                f"Есть непримененные переводы ({len(self.translated_results)} шт.).\n"
                "Если вы закроете окно, они пропадут.\n\n"
                "Действительно выйти без сохранения?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            return reply == QMessageBox.StandardButton.Yes

        return True

    def _abort_stuck_session_start(self):
        """Сбрасывает "зависшее" is_session_active, когда движок так и не
        подтвердил старт этой сессии (engine.session_id пуст). Без этого
        сброса страница становится невыходимой: can_leave()/_check_can_close
        вечно видели бы is_session_active=True, а событие session_finished
        с нашим _session_run_id никогда не придёт, потому что сессии с этим
        run_id в движке никогда не было."""
        self._set_ui_active(False)
        self._session_run_id = None
        self._owned_session_id = None
        # getattr — на случай минимального тестового харнесса без этого
        # метода (см. _on_global_event ниже); на боевом объекте метод есть
        # всегда.
        restore_queue = getattr(self, '_restore_preserved_queue', None)
        if restore_queue:
            restore_queue()

    def reject(self):
        # ShellPage — это QWidget, а не QDialog: у него нет super().reject().
        # Раньше это защищённое определение было мёртвым кодом — его
        # затирало второе, безусловное def reject() в конце класса (см.
        # accept()/reject() ниже), из-за чего «Прервать» во время активной
        # сессии сразу закрывало страницу, не останавливая движок.
        if not self._check_can_close():
            return
        self.result_ready.emit([])
        self.finished.emit(0)
        self.request_back.emit()

    def closeEvent(self, event):
        if not self._check_can_close():
            event.ignore()
            return

        self._disconnect_global_events()
        super().closeEvent(event)

    def can_leave(self) -> bool:
        # Пока AI-сессия фиксера активна, уход со страницы (кнопка "Назад"
        # в шапке шелла, смена страницы и т.п.) должен быть запрещён так же,
        # как и явное "Прервать" — иначе сессия становится осиротевшей
        # фоновой (background_session=True) и никто её не останавливает.
        #
        # Важно: вето — на РЕАЛЬНУЮ сессию движка (engine.session_id), а не
        # только на локальный флаг is_session_active. Флаг выставляется
        # оптимистично в _on_start_stop_clicked() ДО ответа движка; если
        # движок проигнорировал старт (сессия уже была занята и потом
        # остановлена кем-то другим), session_id пуст, а session_started для
        # нашего запуска не придёт никогда — иначе can_leave() вето бы
        # навсегда и страницу нельзя было бы покинуть вообще ничем.
        return not (self.is_session_active and self.engine and self.engine.session_id)

    def on_leave(self):
        # Если can_leave() пропустил уход именно из-за "зависшего" запуска
        # (see can_leave/_abort_stuck_session_start) — состояние страницы
        # нужно всё равно привести в порядок и вернуть чужую очередь, пока
        # страница ещё жива (после on_leave она будет удалена deleteLater).
        if self.is_session_active and not (self.engine and self.engine.session_id):
            self._abort_stuck_session_start()
        self._disconnect_global_events()

    def _disconnect_global_events(self):
        if not self.bus:
            return
        try:
            self.bus.event_posted.disconnect(self._on_global_event)
        except (TypeError, RuntimeError):
            pass

    def _update_threads_limit(self):
        keys = self.key_widget.get_active_keys()
        num_keys = len(keys)
        self.threads_spin.setMaximum(max(1, num_keys))
        if num_keys > 0:
            self.threads_spin.setValue(min(self.threads_spin.value(), num_keys))
        self._update_load_info()
        self._update_start_button_state()

    def _update_load_info(self):
        tasks = len(self.tasks_payloads)
        threads = self.threads_spin.value()
        if threads > 0:
            per_thread = math.ceil(tasks / threads)
            self.load_info_label.setText(f"~ {per_thread} зад/поток")
        else:
            self.load_info_label.setText("?")

    def _post_event(self, name: str, data: dict = None):
        if not self.bus: return
        session_id = self.engine.session_id if self.engine and self.engine.session_id else None
        event = { 'event': name, 'source': 'AITranslationDialog', 'session_id': session_id, 'data': data or {} }
        self.bus.event_posted.emit(event)

    def _is_owned_session_lifecycle_event(self, event: dict) -> bool:
        data = event.get('data', {}) if isinstance(event, dict) else {}
        return bool(
            self._session_run_id
            and data.get('background_role') == UNTRANSLATED_FIXER_BACKGROUND_ROLE
            and data.get('background_run_id') == self._session_run_id
        )

    def _is_owned_session_event(self, event: dict) -> bool:
        return bool(
            self._owned_session_id
            and isinstance(event, dict)
            and event.get('session_id') == self._owned_session_id
        )

    def _update_start_button_state(self):
        can_start = not self.is_session_active and self.key_widget.can_start_ai_session()
        self.start_stop_btn.setEnabled(can_start)

    def _apply_initial_session_settings(self):
        if self.session_settings:
            self.model_settings_widget.set_settings(self.session_settings)

        model_name = self.model_settings_widget.get_settings().get('model')
        if model_name:
            self.key_widget.set_session_model(model_name)

        if self.initial_provider_id:
            self.key_widget.set_active_keys_for_provider(self.initial_provider_id, self.initial_active_keys)
        if self.auto_start and self.initial_provider_id == "chatgpt_plan":
            # Only inherit consent for this automatic continuation on the same account.
            self.model_settings_widget.set_available_models("chatgpt_plan")
            panel = self.model_settings_widget.chatgpt_plan
            if panel.connected and panel.ref == self.session_settings.get("chatgpt_plan_account"):
                panel.consent.setChecked(True)
            model_name = self.session_settings.get("model")
            if model_name:
                self.model_settings_widget.model_combo.setCurrentIndex(
                    self.model_settings_widget.model_combo.findText(model_name)
                )

    def start_auto_session(self):
        if not self.is_session_active:
            self._on_start_stop_clicked()

    def _finish_auto_session(self, accepted: bool):
        if accepted:
            self.accept()
        else:
            self.reject()

    def _on_start_stop_clicked(self):
        if self.is_session_active:
            if self.engine and self.engine.session_id:
                self.start_stop_btn.setText("Остановка…")
                self.start_stop_btn.setEnabled(False)
                self._post_event('manual_stop_requested')
        else:
            self._set_ui_active(True)
            self._session_run_id = uuid.uuid4().hex
            self._owned_session_id = None
            settings = self.get_settings()
            if settings.get("provider") == "chatgpt_plan" and (
                not settings.get("chatgpt_plan_account") or not settings.get("model_config", {}).get("id")
            ):
                self.finish_reason = "Войдите в ChatGPT, выберите модель и разрешите перевод очереди в фоне."
                self._session_run_id = None
                self._set_ui_active(False)
                if self.suppress_popups:
                    self._finish_auto_session(False)
                else:
                    QMessageBox.warning(self, "Подписка ChatGPT", self.finish_reason)
                return
            if not self.key_widget.can_start_ai_session():
                if self.suppress_popups:
                    self.finish_reason = "No active AI service session configured for untranslated fixer."
                    self._session_run_id = None
                    self._set_ui_active(False)
                    self._finish_auto_session(False)
                    return
                QMessageBox.warning(self, "Нет сессии", "Нет активной сессии сервиса или подключенного MCP-клиента.")
                self._session_run_id = None
                self._set_ui_active(False)
                return

            self.prompt_widget.save_last_session_state()
            self.settings_manager.save_last_untranslated_prompt_text(self.prompt_widget.get_prompt())
            
            self.translated_results = []
            self._reset_token_usage()
            self._update_apply_button()
            
            tasks_to_add = []
            prompt = build_effective_untranslated_prompt(self.prompt_widget.get_prompt())
            
            for i, payload in enumerate(self.tasks_payloads):
                task = ('raw_text_translation', payload, prompt, f"Пакет {i+1}/{len(self.tasks_payloads)}")
                tasks_to_add.append(task)

            if self._preserved_queue_snapshot is None:
                # self.task_manager — общая очередь главного окна. Сохраняем
                # то, что в ней уже лежит (главы, реально ждущие перевода —
                # 'pending'/'held'), прежде чем clear_all_queues() ниже её
                # сотрёт — иначе они теряются безвозвратно.
                #
                # Намеренно НЕ get_all_tasks_for_rebuild() (отдаёт ВСЕ задачи
                # независимо от статуса): уже переведённые ('completed')
                # главы при восстановлении через add_pending_tasks легли бы
                # обратно как 'pending' и перевелись бы заново — то есть одна
                # потеря данных менялась бы на другую, менее заметную. Главы
                # с ошибкой ('failed') этим же способом тоже не воскресают —
                # см. докстринг _restore_preserved_queue.
                self._preserved_queue_snapshot = self.task_manager.get_all_pending_tasks()
            self.task_manager.clear_all_queues()
            self.task_manager.add_pending_tasks(tasks_to_add)
            
            self._post_event('start_session_requested', {'settings': settings})

    def _restore_preserved_queue(self):
        """Возвращает в общую очередь задачи, снятые в _on_start_stop_clicked.

        Снимок берётся через get_all_pending_tasks() — только 'pending'/
        'held'. Известные, сознательно принятые компромиссы этого способа
        восстановления (полноценный fix потребовал бы нового API в
        task_manager.py — тегирования задач фиксера run_id и точечного
        удаления только своих строк, что вне разрешённых для этой правки
        файлов):

        - Главы со статусом 'completed' и 'failed' в снимок не попадают
          вовсе (не воскресают ни как есть, ни как 'pending') — история
          ошибок (task_errors) и частичные chunk_results для них теряются
          вместе с самой строкой задачи. Здесь это лучше, чем раньше:
          'completed' не переводится заново, а не превращается в 'pending'.
        - chain_id/chain_index у восстановленных задач обнуляются (round-trip
          через add_pending_tasks их не сохраняет) — последовательный
          перевод (контекст предыдущей главы по цепочке) для них деградирует
          до fallback-ветки для chain_id IS NULL.
        - add_pending_tasks повторно прогоняет payload через
          _normalize_payload → os.copy_to_mem, хотя payload в снимке уже
          виртуальный ('mem://...'): вместо no-op создаётся вторая полная
          копия исходного файла в memfs с вложенным путём, и каждый следующий
          цикл старт/финиш добавляет ещё один уровень вложенности.
        """
        snapshot = self._preserved_queue_snapshot
        self._preserved_queue_snapshot = None
        if snapshot:
            self.task_manager.add_pending_tasks([payload for _, payload in snapshot])

    @pyqtSlot(dict)
    def _on_global_event(self, event: dict):
        event_name = event.get('event')
        data = event.get('data', {})

        if event_name == 'session_started':
            if not self._is_owned_session_lifecycle_event(event):
                return
            self._owned_session_id = event.get('session_id')
            self._set_ui_active(True)
            return

        if event_name == 'session_finished':
            if not self._is_owned_session_lifecycle_event(event):
                return
            event_session_id = event.get('session_id')
            if self._owned_session_id and event_session_id != self._owned_session_id:
                return
            self.task_manager.clear_all_queues()
            # getattr вместо прямого вызова: некоторые существующие тесты
            # гоняют этот обработчик на минимальном харнессе, привязывающем
            # только часть методов класса, без _restore_preserved_queue.
            restore_queue = getattr(self, '_restore_preserved_queue', None)
            if restore_queue:
                restore_queue()
            self._set_ui_active(False)
            self.finish_reason = data.get('reason', '')
            self._owned_session_id = None

            if self.suppress_popups:
                self._disconnect_global_events()
                self._finish_auto_session(bool(self.translated_results))
                return
            
            if not self.translated_results:
                QMessageBox.warning(self, "Сессия завершена", f"Сессия завершилась без результатов. {data.get('reason', '')}")
            else:
                QMessageBox.information(self, "Готово", f"Сессия завершена. Получено ответов: {len(self.translated_results)}. Не забудьте нажать 'Применить'!")
            return

        if event_name == 'task_finished':
            if not self._is_owned_session_event(event):
                return
            if data.get('success'):
                task_info = data.get('task_info')
                if task_info and task_info[1] and task_info[1][0] == 'raw_text_translation':
                    res_html = data.get('result_data')
                    if res_html:
                        self.translated_results.append(res_html)
                        self._update_apply_button()

        if event_name == 'token_usage_updated':
            if not self._is_owned_session_event(event):
                return
            self._on_token_usage_updated(data)

    # _reset_token_usage / _update_token_usage_label: см.
    # TokenUsageTrackerMixin (pcluster-03); _token_usage_tooltip_scope
    # переопределён выше на уровне класса.

    def _on_token_usage_updated(self, data: dict):
        # Вызывается из _on_global_event ПОСЛЕ проверки
        # _is_owned_session_event (см. выше) — фильтр владения сессией не
        # трогаем. Само накопление (парсинг+клампинг+++) общее с
        # ConsistencyValidatorPage — TokenUsageTrackerMixin (pcluster-03,
        # issue №1 ревью).
        self._accumulate_token_usage(data)

    def _set_ui_active(self, active: bool):
        self.is_session_active = active
        self.key_widget.setEnabled(not active)
        self.model_settings_widget.setEnabled(not active)
        self.prompt_widget.setEnabled(not active)
        self.threads_spin.setEnabled(not active)
        self.rpm_spin.setEnabled(not active)
        self.concurrent_spin.setEnabled(not active)

        if active:
            self.start_stop_btn.setText("❌ Стоп")
            self.start_stop_btn.setStyleSheet(f"background-color: {theme_manager.color('danger')}; color: {theme_manager.color('accent_text')}; font-weight: bold; padding: 6px;")
            self.start_stop_btn.setEnabled(True)
            self.cancel_close_btn.setText("Прервать")
        else:
            self.start_stop_btn.setText(f"🚀 Начать перевод")
            self.start_stop_btn.setStyleSheet("font-weight: bold; font-size: 11pt; padding: 6px;")
            self.cancel_close_btn.setText("Закрыть")
            self._update_start_button_state()
            
        self._update_apply_button()

    def get_settings(self):
        settings = self.model_settings_widget.get_settings()
        provider_getter = getattr(
            self.key_widget,
            "get_raw_selected_provider",
            self.key_widget.get_selected_provider,
        )
        settings['provider'] = provider_getter()
        settings['api_keys'] = self.key_widget.get_active_keys()
        settings['rpm_limit'] = self.rpm_spin.value()
        settings['max_concurrent_requests'] = self.concurrent_spin.value()
        settings['num_instances'] = self.threads_spin.value()
        
        model_name = settings.get('model')
        settings['model_config'] = api_config.all_models().get(model_name, {}).copy()
        settings['force_accept'] = True
        settings['custom_prompt'] = api_config.default_prompt()
        settings['background_session'] = True
        settings['background_role'] = UNTRANSLATED_FIXER_BACKGROUND_ROLE
        settings['background_run_id'] = self._session_run_id
        return settings

    def get_translated_results(self):
        return self.translated_results

    def accept(self):
        self.result_ready.emit(self.get_translated_results())
        self.finished.emit(1)
        self.request_back.emit()

AITranslationDialog = AITranslationPage
####
