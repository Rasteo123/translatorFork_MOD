"""ChatGPT sign-in and plan controls for the translation model picker."""

import threading

from PyQt6 import QtCore, QtGui, QtWidgets

from ...api import config
from ...api.errors import NetworkError, ProviderSessionError
from .common_widgets import NoScrollComboBox


class _AccountJob(QtCore.QObject):
    open_url = QtCore.pyqtSignal(str)
    finished = QtCore.pyqtSignal(str, bool)

    def __init__(self):
        super().__init__()
        self.cancelled = threading.Event()

    def run(self, action, ref, proxy):
        from ...api import chatgpt_session as session

        warning = ""
        signed_in = False
        try:
            if action == "logout":
                session.sign_out(ref, proxy)
            else:
                if action == "login":
                    ref = session.sign_in(ref, self.open_url.emit, self.cancelled, proxy)
                    signed_in = True
                elif action == "select":
                    session.select(ref)
                    if not session.snapshot()[2]:
                        return
                session.refresh_models(ref, proxy)
        except (ProviderSessionError, NetworkError) as exc:
            warning = str(exc)
        except Exception as exc:
            # Browser URLs, request bodies and exception details can contain credentials.
            warning = f"Не удалось выполнить операцию ChatGPT ({type(exc).__name__})."
        finally:
            self.finished.emit(warning, signed_in)


class ChatGPTPlanWidget(QtWidgets.QGroupBox):
    catalog_changed = QtCore.pyqtSignal()
    permission_changed = QtCore.pyqtSignal()

    def __init__(self, settings_manager, parent=None):
        super().__init__("Подписка ChatGPT", parent)
        self.settings_manager = settings_manager
        self.job = None
        self._legacy_refreshes = set()
        self.ref = ""
        self.connected = False
        layout = QtWidgets.QGridLayout(self)
        self.accounts = NoScrollComboBox()
        self.accounts.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.accounts.activated.connect(self._select)
        self.login = QtWidgets.QPushButton("Войти через ChatGPT")
        self.login.clicked.connect(lambda: self._start("login", self.ref))
        self.logout = QtWidgets.QPushButton("Выйти")
        self.logout.clicked.connect(lambda: self._start("logout", self.ref))
        self.refresh = QtWidgets.QPushButton("Обновить модели")
        self.refresh.clicked.connect(lambda: self._start("refresh", self.ref))
        self.cancel = QtWidgets.QPushButton("Отменить вход")
        self.cancel.clicked.connect(self.cancel_login)
        self.status = QtWidgets.QLabel()
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.consent = QtWidgets.QCheckBox("Разрешаю перевод очереди, в том числе в фоне")
        self.consent.setToolTip("При запуске переводчик отправит текст и инструкции в OpenAI и использует лимит подписки.")
        self.consent.toggled.connect(self.permission_changed)
        self.usage = QtWidgets.QPushButton("Управление лимитами ↗")
        self.usage.clicked.connect(self._usage)
        layout.addWidget(self.accounts, 0, 0, 1, 2)
        layout.addWidget(self.login, 1, 0)
        layout.addWidget(self.logout, 1, 1)
        layout.addWidget(self.cancel, 2, 0, 1, 2)
        layout.addWidget(self.status, 3, 0, 1, 2)
        layout.addWidget(self.consent, 4, 0, 1, 2)
        layout.addWidget(self.refresh, 5, 0)
        layout.addWidget(self.usage, 5, 1)
        self.hide()

    @staticmethod
    def _usage():
        from ...api.chatgpt_oauth import USAGE_URL
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(USAGE_URL))

    def approved_account(self):
        if self.connected and self.job is None and self.consent.isChecked():
            return self.ref
        return None

    def sync(self):
        from ...api import chatgpt_session as session
        try:
            ref, labels, connected, models = session.snapshot()
        except ProviderSessionError as exc:
            ref, labels, connected, models = "", {}, False, {}
            message = str(exc)
        else:
            if connected:
                message = "Используется подписка ChatGPT." if models else "Обновите список доступных моделей."
            else:
                message = "Войдите и разрешите использовать подписку для перевода."
        if ref != self.ref or not connected:
            self.consent.setChecked(False)
        self.ref, self.connected = ref, connected
        config.set_chatgpt_plan_models(models if connected else {})
        self.accounts.clear()
        for key, label in labels.items():
            self.accounts.addItem(label, key)
        self.accounts.addItem("Добавить аккаунт…", "")
        self.accounts.setCurrentIndex(self.accounts.findData(ref))
        self.accounts.setVisible(bool(labels))
        self.logout.setVisible(connected)
        self.layout().addWidget(self.usage, 5 if connected else 1, 1)
        self.refresh.setVisible(connected)
        self.consent.setVisible(connected)
        self.login.setText("Войти заново" if connected else "Войти через ChatGPT")
        self.cancel.setVisible(False)
        if self.job is None:
            self.status.setText(message)
            # Refresh catalogs saved before Thinking or speed selection was supported.
            if (connected and models and ref not in self._legacy_refreshes
                    and any("supports_reasoning_effort" not in m or "service_tiers" not in m for m in models.values())):
                self._legacy_refreshes.add(ref)
                self._start("refresh", ref)

    def _select(self, index):
        ref = self.accounts.itemData(index)
        self.accounts.setCurrentIndex(self.accounts.findData(self.ref))
        if ref != self.ref:
            self._start("select" if ref else "login", ref)

    def cancel_login(self):
        if self.job:
            self.job.cancelled.set()

    def _open(self, url):
        if self.job and not self.job.cancelled.is_set():
            if not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromEncoded(url.encode("ascii"))):
                self.cancel_login()
                QtWidgets.QMessageBox.warning(self, "ChatGPT", "Не удалось открыть системный браузер.")

    def _start(self, action, ref):
        if self.job:
            return
        load_proxy = getattr(self.settings_manager, "load_proxy_settings", None)
        proxy = load_proxy() if callable(load_proxy) else None
        job = self.job = _AccountJob()
        job.open_url.connect(self._open)
        job.finished.connect(self._finish)
        self.destroyed.connect(job.cancelled.set)
        for widget in (self.accounts, self.login, self.logout, self.refresh, self.consent):
            widget.setEnabled(False)
        self.cancel.setVisible(action == "login")
        self.status.setText("Завершите вход в браузере…" if action == "login" else "Обновление сессии…")
        threading.Thread(target=job.run, args=(action, ref, proxy), daemon=True).start()

    def _finish(self, warning, signed_in):
        self.destroyed.disconnect(self.job.cancelled.set)
        self.job = None
        for widget in (self.accounts, self.login, self.logout, self.refresh, self.consent):
            widget.setEnabled(True)
        self.sync()
        self.catalog_changed.emit()
        if warning:
            self.status.setText(warning)
        if signed_in and self.connected:
            settings = QtCore.QSettings("TranslatorFork", "ChatGPTPlan")
            if not settings.value("welcomed", False, type=bool):
                QtWidgets.QMessageBox.information(
                    self, "Подписка ChatGPT подключена",
                    "При запуске перевода текст глав и инструкции будут отправлены в OpenAI. "
                    "Запросы расходуют лимит подписки. Его можно настроить кнопкой «Управление лимитами».",
                )
                settings.setValue("welcomed", True)
