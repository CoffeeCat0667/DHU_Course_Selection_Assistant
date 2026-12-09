"""DHU 抢课助手 —— 单一入口 Qt 应用

Ver3.4.2：
  * 三标签：配置 / 选课 / 抢课
  * 配置页：账号信息 + 代理设置 + LLM 配置 + 可选 Server酱通知
  * 选课页：已选课程、课程表、应读未读课程，以及「选课 Agent」
      （自然语言需求 → 自动排课 → 方案预览 → 多轮修正 → 一键选课）
  * Agent：模型映射课程名、多轮追加、点名+学分混合补足、按学分装箱、永不跨校区
  * 应读未读：上学期已选未出分的课程标「上学期已选」，Agent 自动跳过
  * 本学期开课情况：右侧内嵌课程表预览，选中教学班即预览（支持键盘）
  * 抢课页：循环设置 + 激活模式 + 任务列表 + 实时监控 + 抢课控制
  * 抢课断网自动重试（递增退避，不退出）
  * 打包版：内置 selenium 全部子模块与 selenium-manager，自动下载 EdgeDriver
  * 登录：全新 Edge 临时配置 + 无头失败自动改有头 + edgedriver.log 诊断
  * 无 Flask / 无 SSE / 无 Tkinter / 无控制台模式

运行：python main.py
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from PySide6.QtCore import QEvent, QObject, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QStyleFactory,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

import agent
import api
import llm
import notify
import parser as p
import state
from auth import login
from loader import load_config
from strategies import RestartRequired, run_task

CONFIG_PATH = os.path.join(
    os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__)),
    "config.json")


def resource_path(*parts: str) -> str:
    """打包后从 PyInstaller 解包目录取资源，源码运行时从项目目录取。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(
        os.path.abspath(__file__))
    return os.path.join(base, *parts)

MAX_RELOGIN_ATTEMPTS = 5

# 学期显示名 → term_id 映射，20262027a=88 起，每学期+1，a=秋，s=春
TERMS: dict[str, int] = {}
_tid = 88
for _y in range(2026, 2034):
    TERMS[f"{_y}{_y + 1}a"] = _tid
    _tid += 1
    TERMS[f"{_y}{_y + 1}s"] = _tid
    _tid += 1
TERM_LABELS = list(TERMS.keys())
TERM_BY_ID = {v: k for k, v in TERMS.items()}

MODES = [
    ("Only_Submit", "直接抢课 (Only_Submit)", "不查名额，直接并发提交"),
    ("FQTS", "查询后抢课 (FQTS)", "先查名额，有余量再提交"),
    ("FQTDLS", "调课模式 (FQTDLS)", "退旧课后选新课，失败自动回滚"),
]
MODE_VALUES = [m[0] for m in MODES]
QUERY_MODES = {"FQTS", "FQTDLS"}
MODE_LABELS = {value: label for value, label, _desc in MODES}

TASK_COLUMNS = [
    ("mode", "模式", 130),
    ("main_id", "课程代码", 100),
    ("target_ids", "目标教学班ID", 200),
    ("del_class_no", "退课班号", 100),
    ("del_raw_id", "回滚ID", 100),
]

COURSE_COLUMNS = [
    ("code", "课程代码", 100),
    ("name", "课程名称", 220),
    ("credit", "学分", 70),
    ("category", "课程类别", 110),
    ("class_no", "组班", 70),
    ("teacher", "任课教师", 120),
    ("campus", "校区", 90),
    ("status", "状态", 100),
]

# 节次 → 时间（松江校区和延安路校区）
PERIODS = [
    ("第一节", "8:15-9:00"), ("第二节", "9:00-9:45"),
    ("第三节", "10:05-10:50"), ("第四节", "10:50-11:35"),
    ("第五节", "13:00-13:45"), ("第六节", "13:45-14:30"),
    ("第七节", "14:50-15:35"), ("第八节", "15:35-16:20"),
    ("第九节", "16:20-17:05"),
    ("第十节", "18:00-18:45"), ("第十一节", "18:45-19:30"),
    ("第十二节", "19:50-20:35"), ("第十三节", "20:35-21:20"),
]
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
CELL_COLORS = ["#dbeafe", "#dcfce7", "#fef3c7", "#fae8ff", "#ffe4e6", "#cffafe",
               "#e0e7ff", "#fef9c3", "#d1fae5", "#fee2e2", "#e9d5ff", "#ccfbf1"]

STATUS_LABELS = {
    "idle": "空闲",
    "running": "运行中",
    "waiting": "等待确认",
    "success": "成功",
    "error": "异常",
    "blocked": "已阻塞",
}
STATUS_COLORS = {
    "idle": "#5f6368",
    "running": "#9d5d00",
    "waiting": "#0067c0",
    "success": "#107c10",
    "error": "#c42b1c",
    "blocked": "#c42b1c",
}
LOG_COLORS = {
    "info": "#202124",
    "success": "#107c10",
    "warn": "#9d5d00",
    "error": "#c42b1c",
}

PRIMARY_BUTTON_QSS = """
QPushButton {
    background-color: #0067c0;
    color: #ffffff;
    border: none;
    border-radius: 6px;
    padding: 9px 22px;
    font-weight: 600;
}
QPushButton:hover { background-color: #1877c9; }
QPushButton:pressed { background-color: #005ba4; }
QPushButton:disabled { background-color: #c8c8c8; color: #f2f2f2; }
"""


def apply_theme(app: QApplication) -> None:
    """Windows 11 原生样式 + 强制浅色配色；不设置全局 QSS。"""
    available = set(QStyleFactory.keys())
    for name in ("windows11", "windowsvista"):
        if name in available:
            app.setStyle(name)
            break
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setFont(QFont("Microsoft YaHei UI", 10))


def _hint(text: str = "", wrap: bool = True) -> QLabel:
    label = QLabel(text)
    pal = label.palette()
    pal.setColor(QPalette.ColorRole.WindowText, pal.color(QPalette.ColorRole.PlaceholderText))
    label.setPalette(pal)
    font = QFont(label.font())
    size = font.pointSizeF()
    if size > 0:
        font.setPointSizeF(max(8.0, size - 1.0))
    label.setFont(font)
    label.setWordWrap(wrap)
    return label


def _set_color(label: QLabel, color: str | None) -> None:
    label.setStyleSheet(f"color: {color}; background: transparent;" if color else "")


def _big(label: QLabel, delta: float = 2.0, bold: bool = True) -> QLabel:
    font = QFont(label.font())
    size = font.pointSizeF()
    if size > 0:
        font.setPointSizeF(size + delta)
    font.setBold(bold)
    label.setFont(font)
    return label


def semester_label(semester: str) -> str:
    """'20262027a' -> '2026-2027学年 第 1 学期'"""
    if len(semester) >= 9 and semester[:8].isdigit():
        return f"{semester[:4]}-{semester[4:8]}学年 第 {1 if semester[8] == 'a' else 2} 学期"
    return semester or "—"


# =============================================================================
# 配置页：账号信息 + 代理设置
# =============================================================================
class LLMProbe(QObject):
    """在后台线程探测 LLM 连通性并读取模型列表，结果通过信号回到主线程。"""

    done = Signal(dict)

    def __init__(self, base_url: str, api_key: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.api_key = api_key

    def run(self) -> None:
        try:
            result = llm.list_models(self.base_url, self.api_key)
            self.done.emit({"ok": True, **result})
        except Exception as exc:
            self.done.emit({"ok": False, "error": str(exc)})


# =============================================================================
# 后台查询：本学期开课情况
# =============================================================================
class OfferScanner(QObject):
    """后台并发查询各课程的「本学期开课情况」。

    结果通过信号回到主线程；未开课 = getCourseTimeTableInfo 的 content 为空。
    """

    row_ready = Signal(str, str, object)   # (课程代码, "offered"/"closed"/"error", 教学班列表)
    progress = Signal(int, int)            # (已完成, 总数)
    finished = Signal(int, int)            # (成功数, 失败数)

    def __init__(self, fetcher, term_id: int, codes: list[str],
                 max_workers: int = 4) -> None:
        super().__init__()
        self._fetcher = fetcher
        self._term_id = int(term_id)
        self._codes = list(dict.fromkeys(str(c) for c in codes if c))
        self._max_workers = max(1, int(max_workers))
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def _fetch_one(self, code: str) -> tuple[str, list]:
        try:
            classes = self._fetcher(code, self._term_id)
        except Exception:
            return "error", []
        if classes is None:
            return "error", []
        return ("offered" if classes else "closed"), list(classes)

    def run(self) -> None:
        total = len(self._codes)
        if total == 0:
            self.finished.emit(0, 0)
            return

        done = ok = failed = 0
        pool = ThreadPoolExecutor(max_workers=self._max_workers)
        try:
            futures = {pool.submit(self._fetch_one, code): code for code in self._codes}
            for future in as_completed(futures):
                if self._stop.is_set():
                    break
                code = futures[future]
                try:
                    state, classes = future.result()
                except Exception:
                    state, classes = "error", []
                done += 1
                if state == "error":
                    failed += 1
                else:
                    ok += 1
                self.row_ready.emit(code, state, classes)
                self.progress.emit(done, total)
        except Exception:
            pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            self.finished.emit(ok, failed)


class ConfigPage(QWidget):
    dirty_changed = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._dirty = False
        self._loading = False
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        body = QHBoxLayout()
        body.setSpacing(14)
        body.addWidget(self._build_credentials(), 3)
        body.addWidget(self._build_proxy(), 2)
        root.addLayout(body)
        root.addWidget(self._build_llm())
        root.addWidget(self._build_notify())
        root.addStretch(1)

    def _build_credentials(self) -> QGroupBox:
        box = QGroupBox("账号信息")
        form = QFormLayout(box)
        form.setContentsMargins(14, 16, 14, 14)
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.username_edit = QLineEdit()
        self.username_edit.setPlaceholderText("学号")
        self.username_edit.setMinimumHeight(32)
        self.username_edit.textChanged.connect(self._mark_dirty)

        self.password_edit = QLineEdit()
        self.password_edit.setPlaceholderText("密码")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setMinimumHeight(32)
        self.password_edit.textChanged.connect(self._mark_dirty)

        term_row = QHBoxLayout()
        term_row.setSpacing(8)
        self.term_combo = QComboBox()
        self.term_combo.addItems(TERM_LABELS)
        self.term_combo.setMinimumHeight(32)
        self.term_combo.currentTextChanged.connect(self._update_term_hint)
        self.term_combo.currentIndexChanged.connect(self._mark_dirty)
        self.term_id_label = _hint("")
        term_row.addWidget(self.term_combo, 1)
        term_row.addWidget(self.term_id_label)

        form.addRow("学号", self.username_edit)
        form.addRow("密码", self.password_edit)
        form.addRow("学期", term_row)

        self.campus_combo = QComboBox()
        self.campus_combo.addItem("松江校区", p.CAMPUS_SONGJIANG)
        self.campus_combo.addItem("延安路校区", p.CAMPUS_YANAN)
        self.campus_combo.setMinimumHeight(32)
        self.campus_combo.currentIndexChanged.connect(self._mark_dirty)
        form.addRow("校区", self.campus_combo)
        return box

    def _build_proxy(self) -> QGroupBox:
        box = QGroupBox("代理设置")
        form = QFormLayout(box)
        form.setContentsMargins(14, 16, 14, 14)
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.proxy_enabled = QCheckBox("启用代理")
        self.proxy_enabled.toggled.connect(self._sync_proxy_enabled)
        self.proxy_enabled.toggled.connect(self._mark_dirty)

        self.proxy_host = QLineEdit("localhost")
        self.proxy_host.setMinimumHeight(32)
        self.proxy_host.textChanged.connect(self._mark_dirty)

        self.proxy_port = QLineEdit("8888")
        self.proxy_port.setMinimumHeight(32)
        self.proxy_port.setMaximumWidth(96)
        self.proxy_port.textChanged.connect(self._mark_dirty)

        form.addRow(self.proxy_enabled)
        form.addRow("代理地址", self.proxy_host)
        form.addRow("端口", self.proxy_port)
        return box

    def _build_llm(self) -> QGroupBox:
        box = QGroupBox("LLM（选课 Agent）")
        v = QVBoxLayout(box)
        v.setContentsMargins(14, 16, 14, 14)
        v.setSpacing(10)

        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.llm_base_edit = QLineEdit()
        self.llm_base_edit.setPlaceholderText("https://api.example.com（结尾的 /v1 可省略，会自动探测）")
        self.llm_base_edit.setMinimumHeight(32)
        self.llm_base_edit.textChanged.connect(self._mark_dirty)

        self.llm_key_edit = QLineEdit()
        self.llm_key_edit.setPlaceholderText("sk-...")
        self.llm_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.llm_key_edit.setMinimumHeight(32)
        self.llm_key_edit.textChanged.connect(self._mark_dirty)

        form.addRow("baseURL", self.llm_base_edit)
        form.addRow("API Key", self.llm_key_edit)
        v.addLayout(form)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.llm_probe_btn = QPushButton("检测连通性并读取可用模型")
        self.llm_probe_btn.setMinimumHeight(34)
        self.llm_probe_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.llm_probe_btn.clicked.connect(self._probe_llm)
        row.addWidget(self.llm_probe_btn)

        row.addWidget(QLabel("可用模型"))
        self.llm_model_combo = QComboBox()
        self.llm_model_combo.setMinimumHeight(32)
        self.llm_model_combo.setMinimumWidth(240)
        self.llm_model_combo.setEnabled(False)
        self.llm_model_combo.currentIndexChanged.connect(self._on_model_changed)
        row.addWidget(self.llm_model_combo, 1)

        self.llm_status = _hint("未检测")
        row.addWidget(self.llm_status)
        v.addLayout(row)
        return box

    def _build_notify(self) -> QGroupBox:
        box = QGroupBox("通知（Server酱，可选）")
        form = QFormLayout(box)
        form.setContentsMargins(14, 16, 14, 14)
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.notify_enabled = QCheckBox("抢课成功 / 连接失败 3 次时推送到微信")
        self.notify_enabled.toggled.connect(self._mark_dirty)
        self.notify_enabled.toggled.connect(self._sync_notify)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.notify_key = QLineEdit()
        self.notify_key.setPlaceholderText("SendKey（sct.ftqq.com 获取；留空则不发通知）")
        self.notify_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.notify_key.setMinimumHeight(32)
        self.notify_key.textChanged.connect(self._mark_dirty)
        self.notify_key.textChanged.connect(self._sync_notify)
        row.addWidget(self.notify_key, 1)

        self.notify_test_btn = QPushButton("发送测试")
        self.notify_test_btn.setMinimumHeight(32)
        self.notify_test_btn.setMinimumWidth(100)
        self.notify_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.notify_test_btn.clicked.connect(self._test_notify)
        row.addWidget(self.notify_test_btn)

        self.notify_status = _hint("")
        form.addRow(self.notify_enabled)
        form.addRow("SendKey", row)
        form.addRow("", self.notify_status)
        return box

    def _sync_notify(self, *_args) -> None:
        key = self.notify_key.text().strip()
        self.notify_test_btn.setEnabled(bool(key))
        if not key:
            self.notify_status.setText("未配置 —— 不发送通知，抢课照常运行")
            _set_color(self.notify_status, STATUS_COLORS["idle"])
        elif not self.notify_enabled.isChecked():
            self.notify_status.setText("已填写，但未启用")
            _set_color(self.notify_status, STATUS_COLORS["idle"])
        else:
            self.notify_status.setText("已启用，保存配置后生效")
            _set_color(self.notify_status, STATUS_COLORS["success"])

    def _test_notify(self) -> None:
        key = self.notify_key.text().strip()
        if not key:
            QMessageBox.information(self, "提示", "请先填写 SendKey。")
            return
        self.notify_status.setText("发送中…")
        _set_color(self.notify_status, STATUS_COLORS["running"])
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            ok, message = notify.serverchan_push(
                key, "DHU 抢课助手测试", "这是一条测试通知，收到说明配置正确。")
        finally:
            QApplication.restoreOverrideCursor()
        self.notify_status.setText(("测试成功：" if ok else "测试失败：") + message)
        _set_color(self.notify_status,
                   STATUS_COLORS["success" if ok else "error"])

    def _on_model_changed(self, _index: int) -> None:
        self._mark_dirty()

    def _probe_llm(self) -> None:
        base_url = self.llm_base_edit.text().strip()
        api_key = self.llm_key_edit.text().strip()
        if not base_url:
            QMessageBox.information(self, "提示", "请先填写 baseURL。")
            return
        if not api_key:
            QMessageBox.information(self, "提示", "请先填写 API Key。")
            return

        self.llm_probe_btn.setEnabled(False)
        self.llm_status.setText("检测中…")
        _set_color(self.llm_status, STATUS_COLORS["running"])

        self._llm_probe = LLMProbe(base_url, api_key)
        self._llm_probe.done.connect(self._on_probe_done)
        threading.Thread(target=self._llm_probe.run, daemon=True).start()

    def _on_probe_done(self, result: dict) -> None:
        self.llm_probe_btn.setEnabled(True)
        if not result.get("ok"):
            message = str(result.get("error", "未知错误"))
            self.llm_status.setText("失败")
            _set_color(self.llm_status, STATUS_COLORS["error"])
            QMessageBox.warning(self, "检测失败", message)
            return

        models = list(result.get("models") or [])
        resolved = str(result.get("base_url", ""))
        if resolved and resolved != llm.normalize_base_url(self.llm_base_edit.text()):
            # 回填探测到的真实 baseURL（含 /v1）
            self.llm_base_edit.setText(resolved)

        current = self.llm_model_combo.currentText()
        self.llm_model_combo.blockSignals(True)
        self.llm_model_combo.clear()
        self.llm_model_combo.addItems(models)
        if current in models:
            # 原来选中的模型仍可用则保留，否则置空等用户重新选择
            self.llm_model_combo.setCurrentText(current)
        else:
            self.llm_model_combo.setCurrentIndex(-1)
        self.llm_model_combo.blockSignals(False)
        self.llm_model_combo.setEnabled(True)

        self.llm_status.setText(f"连通，{len(models)} 个模型")
        _set_color(self.llm_status, STATUS_COLORS["success"])
        self._mark_dirty()

    # ---------------- 脏标记 ----------------
    def _mark_dirty(self, *_args) -> None:
        if self._loading:
            return
        if not self._dirty:
            self._dirty = True
            self.dirty_changed.emit(True)

    def _clear_dirty(self) -> None:
        if self._dirty:
            self._dirty = False
            self.dirty_changed.emit(False)

    def is_dirty(self) -> bool:
        return self._dirty

    def _update_term_hint(self) -> None:
        self.term_id_label.setText(f"term_id={TERMS.get(self.term_combo.currentText(), 86)}")

    def _sync_proxy_enabled(self, checked: bool) -> None:
        self.proxy_host.setEnabled(checked)
        self.proxy_port.setEnabled(checked)

    # ---------------- 数据 ----------------
    def load(self, data: dict) -> None:
        self._loading = True
        try:
            self.username_edit.setText(data.get("username", ""))
            self.password_edit.setText(data.get("password", ""))
            self.term_combo.setCurrentText(TERM_BY_ID.get(data.get("term_id", 86), TERM_LABELS[0]))
            campus = data.get("campus") or p.CAMPUS_SONGJIANG
            index = self.campus_combo.findData(campus)
            self.campus_combo.setCurrentIndex(index if index >= 0 else 0)
            proxy = data.get("proxy") or {}
            self.proxy_enabled.setChecked(proxy.get("enabled", True))
            self.proxy_host.setText(proxy.get("host", "localhost"))
            self.proxy_port.setText(str(proxy.get("port", 8888)))
            llm_cfg = data.get("llm") or {}
            self.llm_base_edit.setText(llm_cfg.get("base_url", ""))
            self.llm_key_edit.setText(llm_cfg.get("api_key", ""))
            model = str(llm_cfg.get("model", "") or "")
            self.llm_model_combo.blockSignals(True)
            self.llm_model_combo.clear()
            if model:
                self.llm_model_combo.addItem(model)
            self.llm_model_combo.setCurrentText(model)
            self.llm_model_combo.blockSignals(False)
            self.llm_model_combo.setEnabled(bool(model))
            self.llm_status.setText("已保存模型，可重新检测" if model else "未检测")
            notify_cfg = data.get("notify") or {}
            self.notify_enabled.setChecked(bool(notify_cfg.get("enabled")))
            self.notify_key.setText(str(notify_cfg.get("sendkey", "")))
        finally:
            self._loading = False
        self._update_term_hint()
        self._sync_proxy_enabled(self.proxy_enabled.isChecked())
        self._sync_notify()
        self._clear_dirty()

    def values(self) -> dict:
        return {
            "username": self.username_edit.text().strip(),
            "password": self.password_edit.text(),
            "term_id": TERMS.get(self.term_combo.currentText(), 86),
            "campus": self.campus_value(),
            "proxy": {
                "enabled": self.proxy_enabled.isChecked(),
                "host": self.proxy_host.text().strip(),
                "port": int(self.proxy_port.text().strip() or 8888),
            },
            "llm": self.llm_values(),
            "notify": {
                "enabled": self.notify_enabled.isChecked(),
                "sendkey": self.notify_key.text().strip(),
            },
        }

    def llm_values(self) -> dict:
        return {
            "base_url": self.llm_base_edit.text().strip(),
            "api_key": self.llm_key_edit.text(),
            "model": self.llm_model_combo.currentText().strip(),
        }

    def campus_value(self) -> str:
        return self.campus_combo.currentData() or p.CAMPUS_SONGJIANG


# =============================================================================
# 任务编辑对话框
# =============================================================================
class TaskDialog(QDialog):
    FIELDS = [
        ("main_id", "课程代码 (mainID)", "FQTS / FQTDLS 必填"),
        ("target_ids", "目标教学班ID", "多个用逗号分隔"),
        ("del_class_no", "退课班号 (classNo)", "FQTDLS 模式必填"),
        ("del_raw_id", "回滚ID (Raw)", "FQTDLS 模式必填"),
    ]

    def __init__(self, parent=None, mode: str = "Only_Submit", existing: dict | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑任务" if existing else "添加任务")
        self.setModal(True)
        self.setMinimumWidth(600)
        data = existing or {}
        self._task: dict | None = None

        form = QFormLayout(self)
        form.setContentsMargins(20, 20, 20, 16)
        form.setSpacing(12)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumHeight(32)
        for value, label, _desc in MODES:
            self.mode_combo.addItem(label, value)
        current = data.get("mode", mode)
        self.mode_combo.setCurrentIndex(MODE_VALUES.index(current) if current in MODE_VALUES else 0)
        form.addRow("模式", self.mode_combo)

        self.edits: dict[str, QLineEdit] = {}
        for key, label, hint in self.FIELDS:
            value = ", ".join(data.get(key) or []) if key == "target_ids" else data.get(key, "")
            edit = QLineEdit(value)
            edit.setMinimumHeight(32)
            row = QHBoxLayout()
            row.setSpacing(10)
            row.addWidget(edit, 1)
            row.addWidget(_hint(hint))
            self.edits[key] = edit
            form.addRow(label, row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_btn.setText("确定")
        ok_btn.setDefault(True)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._confirm)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _confirm(self) -> None:
        raw_ids = [x.strip() for x in self.edits["target_ids"].text().split(",") if x.strip()]
        if not raw_ids:
            QMessageBox.showerror("错误", "目标教学班ID不能为空", parent=self)
            return
        self._task = {
            "mode": self.mode_combo.currentData(),
            "main_id": self.edits["main_id"].text().strip(),
            "target_ids": raw_ids,
            "del_class_no": self.edits["del_class_no"].text().strip(),
            "del_raw_id": self.edits["del_raw_id"].text().strip(),
        }
        self.accept()

    def result_task(self) -> dict | None:
        return self._task


# =============================================================================
# 抢课页：循环设置 + 激活模式 + 任务列表 + 实时监控 + 控制
# =============================================================================
class GrabPage(QWidget):
    dirty_changed = Signal(bool)
    start_requested = Signal()
    stop_requested = Signal()
    continue_requested = Signal()
    save_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.tasks: list[dict] = []
        self._dirty = False
        self._loading = False
        self._last_log_id = 0
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(14)
        left = QVBoxLayout()
        left.setSpacing(12)
        left.addWidget(self._build_loop())
        left.addWidget(self._build_modes())
        left.addStretch(1)
        left_wrap = QWidget()
        left_wrap.setLayout(left)
        left_wrap.setFixedWidth(400)
        top.addWidget(left_wrap)
        top.addWidget(self._build_task_list(), 1)
        root.addLayout(top, 3)

        root.addLayout(self._build_cards())

        log_box = QGroupBox("实时日志")
        log_layout = QVBoxLayout(log_box)
        log_layout.setContentsMargins(14, 16, 14, 14)
        self.log_list = QListWidget()
        self.log_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.log_list.setUniformItemSizes(True)
        font = QFont(self.log_list.font())
        size = font.pointSizeF()
        if size > 0:
            font.setPointSizeF(max(8.0, size - 0.5))
        self.log_list.setFont(font)
        log_layout.addWidget(self.log_list)
        root.addWidget(log_box, 2)

        bar = QHBoxLayout()
        bar.addStretch(1)
        self.save_config_btn = QPushButton("保存配置")
        self.continue_btn = QPushButton("继续下一轮")
        self.start_btn = QPushButton("开始抢课")
        self.start_btn.setStyleSheet(PRIMARY_BUTTON_QSS)
        self.stop_btn = QPushButton("停止")
        for btn, width in ((self.save_config_btn, 120), (self.continue_btn, 120),
                           (self.start_btn, 150), (self.stop_btn, 100)):
            btn.setMinimumHeight(38)
            btn.setMinimumWidth(width)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            bar.addWidget(btn)
        self.save_config_btn.clicked.connect(self.save_requested.emit)
        self.continue_btn.clicked.connect(self.continue_requested.emit)
        self.start_btn.clicked.connect(self.start_requested.emit)
        self.stop_btn.clicked.connect(self.stop_requested.emit)
        root.addLayout(bar)

    def _build_loop(self) -> QGroupBox:
        box = QGroupBox("循环设置")
        form = QFormLayout(box)
        form.setContentsMargins(14, 16, 14, 14)
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.interval_edit = QLineEdit("3")
        self.interval_edit.setMinimumHeight(32)
        self.interval_edit.setMaximumWidth(90)
        self.interval_edit.textChanged.connect(self._mark_dirty)
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(self.interval_edit)
        row.addWidget(_hint("秒（FQTS / FQTDLS 生效）", wrap=False))
        row.addStretch(1)
        form.addRow("轮询间隔", row)
        return box

    def _build_modes(self) -> QGroupBox:
        box = QGroupBox("激活模式")
        v = QVBoxLayout(box)
        v.setContentsMargins(14, 16, 14, 14)
        v.setSpacing(6)
        self.mode_group = QButtonGroup(self)
        for i, (_value, label, _desc) in enumerate(MODES):
            rb = QRadioButton(label)
            rb.setMinimumHeight(26)
            rb.setChecked(i == 0)
            self.mode_group.addButton(rb, i)
            v.addWidget(rb)
        self.mode_group.buttonToggled.connect(self._on_mode_toggled)
        self.mode_desc = _hint("")
        v.addSpacing(2)
        v.addWidget(self.mode_desc)
        v.addStretch(1)
        return box

    def _build_task_list(self) -> QGroupBox:
        box = QGroupBox("任务列表")
        v = QVBoxLayout(box)
        v.setContentsMargins(14, 16, 14, 14)
        v.setSpacing(10)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        for text, slot in (("添加任务", self._add_task),
                           ("编辑选中", self._edit_task),
                           ("删除选中", self._del_task)):
            btn = QPushButton(text)
            btn.setMinimumHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(slot)
            toolbar.addWidget(btn)
        toolbar.addStretch(1)
        v.addLayout(toolbar)

        self.table = QTableWidget(0, len(TASK_COLUMNS))
        self.table.setHorizontalHeaderLabels([c[1] for c in TASK_COLUMNS])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setStretchLastSection(False)
        for i, (_key, _title, width) in enumerate(TASK_COLUMNS):
            self.table.setColumnWidth(i, width)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.doubleClicked.connect(self._edit_task)
        v.addWidget(self.table)
        return box

    def _build_cards(self) -> QHBoxLayout:
        cards = QHBoxLayout()
        cards.setSpacing(12)
        self.card_mode, self.value_mode = self._make_card("激活模式")
        self.card_status, self.value_status = self._make_card("当前状态")
        self.card_result, self.value_result = self._make_card("选课结果")
        self.card_round, self.value_round = self._make_card("已完成轮次")
        self.card_query, self.value_query = self._make_card("查询次数")
        for card in (self.card_mode, self.card_status, self.card_result,
                     self.card_round, self.card_query):
            cards.addWidget(card, 1)
        return cards

    def _make_card(self, title: str) -> tuple[QGroupBox, QLabel]:
        box = QGroupBox(title)
        v = QVBoxLayout(box)
        v.setContentsMargins(12, 16, 12, 12)
        value = _big(QLabel("—"))
        v.addWidget(value)
        return box, value

    # ---------------- 脏标记 ----------------
    def _mark_dirty(self, *_args) -> None:
        if self._loading:
            return
        if not self._dirty:
            self._dirty = True
            self.dirty_changed.emit(True)

    def _clear_dirty(self) -> None:
        if self._dirty:
            self._dirty = False
            self.dirty_changed.emit(False)

    def is_dirty(self) -> bool:
        return self._dirty

    # ---------------- 模式 ----------------
    def _current_mode(self) -> str:
        idx = self.mode_group.checkedId()
        return MODE_VALUES[idx] if 0 <= idx < len(MODE_VALUES) else MODE_VALUES[0]

    def _set_mode(self, mode: str) -> None:
        idx = MODE_VALUES.index(mode) if mode in MODE_VALUES else 0
        button = self.mode_group.button(idx)
        if button is not None:
            button.setChecked(True)

    def _on_mode_toggled(self, _button, checked: bool) -> None:
        if checked:
            self._on_mode_changed()
            self._mark_dirty()

    def _on_mode_changed(self) -> None:
        current = self._current_mode()
        for value, _label, desc in MODES:
            if value == current:
                self.mode_desc.setText(desc)
                break

    # ---------------- 任务 ----------------
    def _refresh_table(self) -> None:
        self.table.setRowCount(len(self.tasks))
        for r, t in enumerate(self.tasks):
            values = [
                t.get("mode", ""),
                t.get("main_id", ""),
                ", ".join(t.get("target_ids") or []),
                t.get("del_class_no", ""),
                t.get("del_raw_id", ""),
            ]
            for c, val in enumerate(values):
                item = QTableWidgetItem(str(val))
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                self.table.setItem(r, c, item)

    def _add_task(self) -> None:
        dlg = TaskDialog(self, self._current_mode())
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_task():
            self.tasks.append(dlg.result_task())
            self._refresh_table()
            self._mark_dirty()

    def _edit_task(self, *_args) -> None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self.tasks):
            return
        current = self.tasks[row]
        dlg = TaskDialog(self, current.get("mode", self._current_mode()), existing=current)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_task():
            self.tasks[row] = dlg.result_task()
            self._refresh_table()
            self._mark_dirty()

    def _del_task(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先选中一行任务。")
            return
        self.tasks.pop(row)
        self._refresh_table()
        self._mark_dirty()

    # ---------------- 数据 ----------------
    def load(self, data: dict) -> None:
        self._loading = True
        try:
            self._set_mode(data.get("active_mode", "Only_Submit"))
            self.interval_edit.setText(str(data.get("loop_interval", 3)))
            self.tasks = data.get("tasks") or []
        finally:
            self._loading = False
        self._on_mode_changed()
        self._refresh_table()
        self._clear_dirty()

    def values(self) -> dict:
        return {
            "active_mode": self._current_mode(),
            "loop_interval": float(self.interval_edit.text().strip() or 3),
            "tasks": self.tasks,
        }

    # ---------------- 监控 ----------------
    def clear_logs(self) -> None:
        self.log_list.clear()
        self._last_log_id = 0

    def refresh(self, snap: dict) -> None:
        mode = snap.get("active_mode") or ""
        self.value_mode.setText(MODE_LABELS.get(mode, mode or "—"))

        status = snap.get("status", "idle")
        self.value_status.setText(STATUS_LABELS.get(status, status))
        _set_color(self.value_status, STATUS_COLORS.get(status, "#202124"))

        success = bool(snap.get("success"))
        if success:
            text, color = "✓ 选课成功", STATUS_COLORS["success"]
        elif status in ("running", "waiting"):
            text, color = "进行中…", STATUS_COLORS["running"]
        elif status in ("error", "blocked"):
            text, color = "未成功", STATUS_COLORS["error"]
        else:
            text, color = "—", None
        self.value_result.setText(text)
        _set_color(self.value_result, color)

        self.value_round.setText(str(snap.get("round", 0)))
        self.value_query.setText(str(snap.get("query_count", 0)))
        self.card_query.setVisible(mode in QUERY_MODES)

        added = False
        for entry in snap.get("logs", []):
            entry_id = entry.get("id", 0)
            if entry_id <= self._last_log_id:
                continue
            self._last_log_id = entry_id
            item = QListWidgetItem(f'{entry.get("time", "")}  {entry.get("msg", "")}')
            item.setForeground(QColor(LOG_COLORS.get(entry.get("level", "info"), "#202124")))
            self.log_list.addItem(item)
            added = True
            if self.log_list.count() > 400:
                self.log_list.takeItem(0)
        if added:
            self.log_list.scrollToBottom()


# =============================================================================
# 选课页：当前已选课程 + 课程表（只读展示）
# =============================================================================
class CoursePage(QWidget):
    refresh_requested = Signal()
    timetable_requested = Signal()
    pending_requested = Signal()
    agent_requested = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._agent_state = None
        self._agent_running = False
        self._campus = p.CAMPUS_SONGJIANG
        self._build()
        self.update_from_state(state.get_state())
        self.set_agent_config("", "", "")

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(16)
        info = QVBoxLayout()
        info.setSpacing(2)
        self.semester_label = _hint("选课学期：—")
        self.total_label = _big(QLabel("当前已选课程总学分：—"), 4.0)
        info.addWidget(self.semester_label)
        info.addWidget(self.total_label)
        head.addLayout(info)
        head.addStretch(1)

        self.timetable_btn = QPushButton("查看当前课程表")
        self.timetable_btn.setMinimumHeight(38)
        self.timetable_btn.setMinimumWidth(160)
        self.timetable_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.timetable_btn.setStyleSheet(PRIMARY_BUTTON_QSS)
        self.timetable_btn.clicked.connect(self.timetable_requested.emit)
        head.addWidget(self.timetable_btn)

        self.pending_btn = QPushButton("查看应读未读课程")
        self.pending_btn.setMinimumHeight(38)
        self.pending_btn.setMinimumWidth(170)
        self.pending_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pending_btn.setStyleSheet(PRIMARY_BUTTON_QSS)
        self.pending_btn.clicked.connect(self.pending_requested.emit)
        head.addWidget(self.pending_btn)

        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setMinimumHeight(38)
        self.refresh_btn.setMinimumWidth(100)
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.clicked.connect(self.refresh_requested.emit)
        head.addWidget(self.refresh_btn)
        root.addLayout(head)

        self.status_label = _hint("")
        root.addWidget(self.status_label)

        box = QGroupBox("当前已选课程")
        v = QVBoxLayout(box)
        v.setContentsMargins(14, 16, 14, 14)
        self.table = QTableWidget(0, len(COURSE_COLUMNS))
        self.table.setHorizontalHeaderLabels([c[1] for c in COURSE_COLUMNS])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setStretchLastSection(False)
        for i, (_key, _title, width) in enumerate(COURSE_COLUMNS):
            self.table.setColumnWidth(i, width)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        v.addWidget(self.table)
        root.addWidget(box, 1)

        root.addWidget(self._build_agent())

    def _build_agent(self) -> QGroupBox:
        box = QGroupBox("选课 Agent")
        v = QVBoxLayout(box)
        v.setContentsMargins(14, 16, 14, 14)
        v.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(10)
        self.agent_status = _hint("")
        head.addWidget(self.agent_status, 1)
        self.agent_model_label = _hint("")
        head.addWidget(self.agent_model_label)
        v.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.agent_input = QLineEdit()
        self.agent_input.setMinimumHeight(32)
        self.agent_input.setPlaceholderText(
            "例如：选高数、大物，别排周一，学分别超 20；"
            "不在应读未读里的课请直接写 6 位课程代码")
        row.addWidget(self.agent_input, 1)
        self.agent_run_btn = QPushButton("开始分析")
        self.agent_run_btn.setMinimumHeight(34)
        self.agent_run_btn.setMinimumWidth(120)
        self.agent_run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.agent_run_btn.clicked.connect(self._emit_agent_request)
        row.addWidget(self.agent_run_btn)
        v.addLayout(row)
        return box

    def set_agent_config(self, base_url: str, api_key: str, model: str) -> None:
        """按 LLM 配置的完整程度启用/禁用 Agent。"""
        ready = bool(base_url and api_key and model)
        signature = (ready, base_url, api_key, model)
        if signature == self._agent_state:
            return
        self._agent_state = signature
        self.agent_input.setEnabled(ready and not self._agent_running)
        self.agent_run_btn.setEnabled(ready and not self._agent_running)
        if ready:
            self.agent_status.setText("已就绪")
            _set_color(self.agent_status, STATUS_COLORS["success"])
            self.agent_model_label.setText(f"模型：{model}")
        else:
            missing = []
            if not base_url:
                missing.append("baseURL")
            if not api_key:
                missing.append("API Key")
            if not model:
                missing.append("模型")
            self.agent_status.setText(
                "Agent 已禁用 —— 「配置」页缺少：" + "、".join(missing))
            _set_color(self.agent_status, STATUS_COLORS["error"])
            self.agent_model_label.setText("")

    def _emit_agent_request(self) -> None:
        text = self.agent_input.text().strip()
        if not text:
            QMessageBox.information(self, "提示", "请先输入选课要求。")
            return
        self.agent_requested.emit(text)

    def set_agent_running(self, running: bool, text: str = "") -> None:
        self._agent_running = running
        ready = bool(self._agent_state and self._agent_state[0])
        self.agent_input.setEnabled(ready and not running)
        self.agent_run_btn.setEnabled(ready and not running)
        if text:
            self.agent_status.setText(text)
            _set_color(self.agent_status,
                       STATUS_COLORS["running"] if running else STATUS_COLORS["success"])

    def set_campus(self, campus: str) -> None:
        self._campus = campus or p.CAMPUS_SONGJIANG

    def update_from_state(self, snap: dict) -> None:
        pending = snap.get("pending") or {}
        self.pending_btn.setEnabled(bool(pending.get("groups")))
        rec = snap.get("selected")
        if not rec:
            self.semester_label.setText("选课学期：—")
            self.total_label.setText("当前已选课程总学分：—")
            self.status_label.setText("点击「开始运行」登录并获取当前已选课程。")
            self.table.setRowCount(0)
            self.timetable_btn.setEnabled(False)
            return

        status = rec.get("status")
        if status == "loading":
            self.status_label.setText("正在获取…")
            self.timetable_btn.setEnabled(False)
            return
        if status == "error":
            self.status_label.setText("获取失败：" + str(rec.get("error", "")))
            self.timetable_btn.setEnabled(False)
            return

        semester = rec.get("semester", "")
        self.semester_label.setText(
            f"选课学期：{rec.get('semester_label') or semester_label(semester)}"
            f"　｜　获取时间：{rec.get('fetched_at', '—')}")
        accepted_credit = rec.get(
            "accepted_credit", rec.get("report_credit", 0))
        pending_credit = rec.get("pending_total_credit", 0)
        total_text = f"当前已选课程总学分：已录取 {float(accepted_credit):g}"
        if pending_credit:
            total_text += f" + 已选未录取 {float(pending_credit):g}"
        self.total_label.setText(total_text)

        courses = rec.get("courses") or []
        self.table.setRowCount(len(courses))
        cross_names = []
        for r, c in enumerate(courses):
            camps = p.course_campuses(c)
            cross = p.is_cross_campus(camps, self._campus)
            if cross:
                cross_names.append(c.get("name", ""))
            campus_text = "、".join(sorted(camps)) or "—"
            cells = [c.get("code", ""), ("⚠ " if cross else "") + str(c.get("name", "")),
                     f"{float(c.get('credit', 0)):g}", c.get("category", ""),
                     c.get("class_no", ""), c.get("teacher", ""),
                     ("⚠ " if cross else "") + campus_text,
                     c.get("status") or ("已录取" if c.get("accepted", True)
                                         else "已选未录取")]
            pending = not c.get("accepted", True)
            for col, val in enumerate(cells):
                item = QTableWidgetItem(str(val))
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                if cross:
                    item.setBackground(QColor("#fff4e5"))
                    item.setToolTip("跨校区课程，谨慎选择")
                if pending:
                    item.setForeground(QColor("#0f7b0f"))
                    if col == len(cells) - 1:
                        item.setToolTip("已选但未录取，课程表中用绿框标记")
                self.table.setItem(r, col, item)
        conflicts = [c["name"] for c in courses if c.get("conflict")]
        accepted_count = sum(1 for c in courses if c.get("accepted", True))
        pending_count = len(courses) - accepted_count
        note = f"共 {len(courses)} 门课程（已录取 {accepted_count} + 已选未录取 {pending_count}）。"
        if conflicts:
            note += "　⚠ 时间冲突：" + "、".join(conflicts)
        if cross_names:
            note += "　⚠ 跨校区：" + "、".join(cross_names)
        self.status_label.setText(note)
        self.timetable_btn.setEnabled(bool(courses))



# =============================================================================
# 课程表网格：13 节 × 7 天（当前课程表 / 方案预览共用）
# =============================================================================
class _TimetableBorderDelegate(QStyledItemDelegate):
    """给预览格画蓝框、冲突格画红框、未录取课程画绿框，不改变背景和文字。"""

    def __init__(self, conflict_cells=None, preview_cells=None,
                 pending_cells=None, parent=None) -> None:
        super().__init__(parent)
        self._conflict = set(conflict_cells or [])
        self._preview = set(preview_cells or [])
        self._pending = set(pending_cells or [])

    def paint(self, painter, option, index) -> None:
        super().paint(painter, option, index)
        cell = (index.row(), index.column())
        conflict = cell in self._conflict
        preview = cell in self._preview
        pending = cell in self._pending
        if not (conflict or preview or pending):
            return
        painter.save()
        if conflict:
            self._draw(painter, option.rect, "#d92d20", 2)
        elif pending and preview:
            # 既是已选未录取、又是当前单击预览：外绿内蓝
            self._draw(painter, option.rect, "#0f7b0f", 3)
            self._draw(painter, option.rect.adjusted(2, 2, -2, -2),
                       "#1d4ed8", 1)
        elif pending:
            self._draw(painter, option.rect, "#0f7b0f", 2)
        else:
            self._draw(painter, option.rect, "#1d4ed8", 2)
        painter.restore()

    @staticmethod
    def _draw(painter, rect, color: str, width: int) -> None:
        pen = QPen(QColor(color))
        pen.setWidth(width)
        painter.setPen(pen)
        painter.drawRect(rect.adjusted(1, 1, -2, -2))


def pending_cells_for(courses: list) -> set:
    """未录取课程占用的 (row, col) 集合，用于画绿框。"""
    cells: set = set()
    for course in courses or []:
        if course.get("accepted", True):
            continue
        for slot in course.get("slots") or []:
            for day, period in slot.get("periods") or []:
                cells.add((period - 1, day + 1))
    return cells


def make_timetable_table(entries: list, home: str = "",
                         conflict_cells=None, preview_cells=None,
                         pending_cells=None,
                         column_width: int = 152,
                         stretch_columns: bool = False,
                         compact: bool = False) -> QTableWidget:
    """entries: [(course, color)]；course = {code, name, teacher, slots:[{weeks,room,periods}]}

    home 为当前校区；跨校区课程会在格子里标出对方校区。
    conflict_cells / preview_cells / pending_cells: 需要画红框 / 蓝框 / 绿框的
    (row, col) 集合。
    """
    grid: dict = {}
    for course, color in entries:
        for slot in course.get("slots") or []:
            for day, period in slot.get("periods") or []:
                grid.setdefault((period, day), []).append((course, slot, color))

    table = QTableWidget(len(PERIODS), len(WEEKDAYS) + 1)
    table.setObjectName("timetable")
    table.setHorizontalHeaderLabels(["节次"] + WEEKDAYS)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.setWordWrap(True)
    table.setAlternatingRowColors(False)
    table.horizontalHeader().setHighlightSections(False)
    cell_font = QFont(table.font())
    cell_size = cell_font.pointSizeF()
    if cell_size > 0:
        cell_font.setPointSizeF(
            max(7.0, cell_size - 2.0) if compact
            else max(8.0, cell_size - 0.5))
    table.setFont(cell_font)
    table.horizontalHeader().setFont(cell_font)

    for r, (name, span) in enumerate(PERIODS):
        item = QTableWidgetItem(f"{name}\n{span}")
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        table.setItem(r, 0, item)
        table.setRowHeight(r, 40 if compact else 66)

    for (period, day), cells in grid.items():
        blocks = []
        for course, slot, _color in cells:
            lines = [course.get("name") or course.get("code", "")]
            teacher = str(course.get("teacher") or "")
            if teacher:
                lines.append(teacher)
            if p.is_cross_campus(p.course_campuses(course), home):
                other = (p.CAMPUS_YANAN if home == p.CAMPUS_SONGJIANG
                         else p.CAMPUS_SONGJIANG)
                lines.append("⚠ " + other)
            tail = " ".join(x for x in (slot.get("weeks"), slot.get("room")) if x)
            if tail:
                lines.append(tail)
            blocks.append("\n".join(lines))
        item = QTableWidgetItem("\n\n".join(blocks))
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        color = cells[0][2]
        if color:
            item.setBackground(QColor(color))
        table.setItem(period - 1, day + 1, item)

    # 同一格叠加多门课时，把行高撑开，避免后面的预览块被裁掉
    row_blocks: dict = {}
    for (period, _day), cells in grid.items():
        row_blocks[period] = max(row_blocks.get(period, 0), len(cells))
    unit = 42 if compact else 104
    for r in range(len(PERIODS)):
        if compact:
            table.setRowHeight(
                r, 40 + 20 * max(0, row_blocks.get(r + 1, 1) - 1))
        else:
            table.setRowHeight(
                r, max(66, unit * max(1, row_blocks.get(r + 1, 0))))
    table._row_blocks = row_blocks

    table.setColumnWidth(0, max(64, column_width - 42) if compact
                         else max(78, column_width - 42))
    if stretch_columns:
        for col in range(1, len(WEEKDAYS) + 1):
            table.horizontalHeader().setSectionResizeMode(
                col, QHeaderView.ResizeMode.Stretch)
    else:
        for col in range(1, len(WEEKDAYS) + 1):
            table.setColumnWidth(col, column_width)
    if compact:
        # 行高按内容设定；面板拉伸时由 PreviewTimetablePanel 均摊剩余高度
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.verticalHeader().setMinimumSectionSize(34)

    if conflict_cells or preview_cells or pending_cells:
        table.setItemDelegate(
            _TimetableBorderDelegate(conflict_cells, preview_cells,
                                     pending_cells, table))
    return table


class TimetableDialog(QDialog):
    def __init__(self, parent=None, selected: dict | None = None,
                 campus: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("当前课程表")
        self.setModal(True)
        selected = selected or {}
        courses = selected.get("courses") or []
        accepted = [c for c in courses if c.get("accepted", True)]
        pending = [c for c in courses if not c.get("accepted", True)]
        accepted_credit = selected.get(
            "accepted_credit", sum(float(c.get("credit", 0)) for c in accepted))
        pending_credit = selected.get(
            "pending_total_credit", sum(float(c.get("credit", 0)) for c in pending))

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        sheet = QWidget(self)
        sheet.setObjectName("timetableSheet")
        sheet.setStyleSheet("QWidget#timetableSheet { background: #ffffff; }")
        sheet_layout = QVBoxLayout(sheet)
        sheet_layout.setContentsMargins(12, 12, 12, 8)
        sheet_layout.setSpacing(8)
        self._sheet = sheet

        title_text = (f"共 {len(courses)} 门课（已录取 {len(accepted)} 门"
                      f" + 已选未录取 {len(pending)} 门）｜学分 {accepted_credit:g}")
        if pending:
            title_text += f" + {pending_credit:g}"
        title = QLabel(title_text)
        _big(title, 1.0)
        sheet_layout.addWidget(title)

        entries = [(course, CELL_COLORS[i % len(CELL_COLORS)])
                   for i, course in enumerate(courses)]
        sheet_layout.addWidget(make_timetable_table(
            entries, campus, pending_cells=pending_cells_for(courses)), 1)

        no_time = [c["name"] for c in courses if not c.get("slots")]
        note = "实习/实践类课程没有固定上课时间，不显示在表中。"
        if no_time:
            note = "无固定上课时间：" + "、".join(no_time)
        cross = [c.get("name", "") for c in courses
                 if p.is_cross_campus(p.course_campuses(c), campus)]
        if cross:
            note += "　｜　⚠ 跨校区课程（谨慎选择）：" + "、".join(cross)
        sheet_layout.addWidget(_hint(note))
        root.addWidget(sheet, 1)

        bar = QHBoxLayout()
        bar.addStretch(1)
        save_btn = QPushButton("保存为图片")
        save_btn.setMinimumHeight(34)
        save_btn.setMinimumWidth(130)
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._save_image_dialog)
        bar.addWidget(save_btn)
        close_btn = QPushButton("关闭")
        close_btn.setMinimumHeight(34)
        close_btn.setMinimumWidth(110)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        bar.addWidget(close_btn)
        root.addLayout(bar)

        self.resize(1280, 880)

    def _save_image_dialog(self) -> None:
        folder = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.PicturesLocation) or os.getcwd()
        default = os.path.join(
            folder, f"课程表_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")
        path, _selected_filter = QFileDialog.getSaveFileName(
            self, "保存课程表为图片", default, "PNG 图片 (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        self._save_image(path)

    def _save_image(self, path: str) -> bool:
        table = self._sheet.findChild(QTableWidget, "timetable")
        saved = None
        saved_sheet_size = self._sheet.size()
        try:
            if table is not None:
                saved = (table.minimumSize(), table.maximumSize(), table.size(),
                         table.verticalScrollBarPolicy(),
                         table.horizontalScrollBarPolicy())
                table.setVerticalScrollBarPolicy(
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                table.setHorizontalScrollBarPolicy(
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                width = sum(table.columnWidth(c)
                            for c in range(table.columnCount()))
                height = (table.horizontalHeader().height()
                          + sum(table.rowHeight(r)
                                for r in range(table.rowCount()))
                          + 2 * table.frameWidth() + 4)
                table.setFixedSize(width + 4, height)
                self._sheet.adjustSize()
                self._sheet.layout().activate()
            pixmap = self._sheet.grab()
            if pixmap.isNull() or not pixmap.save(path, "PNG"):
                raise RuntimeError("图片写入失败")
        except Exception as exc:
            QMessageBox.critical(
                self, "保存失败",
                f"无法保存课程表图片：{type(exc).__name__}: {exc}")
            return False
        finally:
            if saved is not None and table is not None:
                table.setMinimumSize(saved[0])
                table.setMaximumSize(saved[1])
                table.resize(saved[2])
                table.setVerticalScrollBarPolicy(saved[3])
                table.setHorizontalScrollBarPolicy(saved[4])
                self._sheet.resize(saved_sheet_size)
                self._sheet.layout().activate()
        QMessageBox.information(self, "已保存", f"课程表图片已保存到：\n{path}")
        return True


class PreviewTimetablePanel(QWidget):
    """当前已选课程表 + 单击教学班的预览；冲突格子画红框。"""

    def __init__(self, parent=None, selected: dict | None = None,
                 campus: str = "") -> None:
        super().__init__(parent)
        self._selected = list((selected or {}).get("courses") or [])
        self._campus = campus
        self._table = None
        self._fitting = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        accepted = sum(1 for c in self._selected if c.get("accepted", True))
        pending = len(self._selected) - accepted
        title_text = f"当前已选 {len(self._selected)} 门"
        if pending:
            title_text += f"（已录取 {accepted} / 已选未录取 {pending}）"
        self._title = QLabel(title_text)
        _big(self._title, 0.95)
        root.addWidget(self._title)

        self._table_box = QVBoxLayout()
        self._table_box.setContentsMargins(0, 0, 0, 0)
        root.addLayout(self._table_box, 1)

        self._info = _hint("单击左侧「本学期开课情况」中的教学班即可预览")
        root.addWidget(self._info)

        self._conflicts = QLabel("")
        self._conflicts.setWordWrap(True)
        _set_color(self._conflicts, "#c42b1c")
        self._conflicts.hide()
        root.addWidget(self._conflicts)

        self._render(None, None)
        self.setMinimumWidth(780)
        self.setMinimumHeight(560)

    def preview(self, course: dict, cls: dict) -> None:
        self._render(course, cls)

    def _render(self, course, cls) -> None:
        if self._table is not None:
            self._table.setParent(None)
            self._table.deleteLater()
            self._table = None

        entries = [(item, CELL_COLORS[i % len(CELL_COLORS)])
                   for i, item in enumerate(self._selected)]
        pending_cells = pending_cells_for(self._selected)
        conflict_cells: set = set()
        preview_cells: set = set()
        conflict_lines: list = []
        seen_conflicts: set = set()
        if course and cls:
            slots = []
            for slot in cls.get("slots") or []:
                periods = slot.get("periods") or p.parse_class_time(
                    str(slot.get("time") or ""))
                slots.append({**slot, "periods": periods})
            preview = {
                "code": course.get("code", ""),
                "name": course.get("name", ""),
                "teacher": str(cls.get("teacher") or ""),
                "slots": slots,
            }
            entries.append((preview, "#dbeafe"))
            for slot in preview["slots"]:
                for day, period in slot.get("periods") or []:
                    preview_cells.add((period - 1, day + 1))
                    for chosen in self._selected:
                        for other in chosen.get("slots") or []:
                            if (day, period) not in (other.get("periods") or []):
                                continue
                            if not p.weeks_overlap(slot.get("weeks"), other.get("weeks")):
                                continue
                            conflict_cells.add((period - 1, day + 1))
                            key = (chosen.get("code"), other.get("time"),
                                   other.get("weeks"), other.get("room"))
                            if key in seen_conflicts:
                                continue
                            seen_conflicts.add(key)
                            conflict_lines.append(
                                self._conflict_line(chosen, other, day, period))
            accepted = sum(1 for c in self._selected if c.get("accepted", True))
            pending = len(self._selected) - accepted
            suffix = (f"（已录取 {accepted} / 已选未录取 {pending}）"
                      if pending else "")
            self._title.setText(
                f"预览：{preview['name']}（{preview['code']}）　｜　"
                f"当前已选 {len(self._selected)} 门{suffix}")
            bits = [f"教学班 {cls.get('class_no', '')}",
                    f"教师 {cls.get('teacher') or '—'}"]
            if p.class_is_full(cls):
                bits.append("已满")
            rooms = [s.get("room") for s in preview["slots"]]
            camps = {c for c in (p.room_campus(r) for r in rooms) if c}
            if p.is_cross_campus(camps, self._campus):
                bits.append("⚠ 跨校区")
            self._info.setText("　｜　".join(bits) + "（单击其他教学班切换预览）")
            unique = list(dict.fromkeys(conflict_lines))
            if unique:
                _set_color(self._conflicts, "#c42b1c")
                self._conflicts.setText("时间冲突：" + "；".join(unique))
                self._conflicts.show()
            else:
                _set_color(self._conflicts, "#0f7b0f")
                self._conflicts.setText("无时间冲突")
                self._conflicts.show()
        else:
            accepted = sum(1 for c in self._selected if c.get("accepted", True))
            pending = len(self._selected) - accepted
            suffix = (f"（已录取 {accepted} / 已选未录取 {pending}）"
                      if pending else "")
            self._title.setText(f"当前已选 {len(self._selected)} 门{suffix}")
            self._info.setText("选中左侧「本学期开课情况」中的教学班即可预览")
            self._conflicts.hide()

        table = make_timetable_table(entries, self._campus,
                                     conflict_cells, preview_cells,
                                     pending_cells,
                                     column_width=104, stretch_columns=True,
                                     compact=True)
        self._table_box.addWidget(table, 1)
        self._table = table
        table.viewport().installEventFilter(self)
        self._table_box.update()
        self._fit_rows()
        QTimer.singleShot(0, self._fit_rows)

    def eventFilter(self, obj, event) -> bool:
        if (self._table is not None and obj is self._table.viewport()
                and event.type() == QEvent.Type.Resize):
            self._fit_rows()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_rows()

    def _fit_rows(self) -> None:
        """把表格剩余高度均摊到 13 行，撑满面板、不留下空白。"""
        table = self._table
        if table is None or table.viewport().height() <= 0 or self._fitting:
            return
        self._fitting = True
        try:
            rows = table.rowCount()
            blocks = getattr(table, "_row_blocks", {}) or {}
            base = [40 + 20 * max(0, blocks.get(r + 1, 1) - 1)
                    for r in range(rows)]
            available = table.viewport().height()
            if available <= sum(base):
                heights = base
            else:
                weights = [1.0 + 0.5 * max(0, blocks.get(r + 1, 1) - 1)
                           for r in range(rows)]
                total_weight = sum(weights) or 1.0
                extra = available - sum(base)
                heights = [int(b + extra * w / total_weight)
                           for b, w in zip(base, weights)]
                heights[-1] += available - sum(heights)
            for row, height in enumerate(heights):
                table.setRowHeight(row, max(34, height))
        finally:
            self._fitting = False

    @staticmethod
    def _conflict_line(course: dict, slot: dict, day: int, period: int) -> str:
        when = str(slot.get("time") or "") or f"{WEEKDAYS[day]} {period}节"
        parts = [when]
        if slot.get("weeks"):
            parts.append(str(slot["weeks"]))
        if slot.get("room"):
            parts.append(str(slot["room"]))
        teacher = str(course.get("teacher") or "")
        if teacher:
            parts.append(teacher)
        return f"《{course.get('name') or course.get('code', '')}》" + " ".join(parts)


class PlanTimetableDialog(QDialog):
    """预选课程表：灰色为当前已选，彩色为本次方案。"""

    def __init__(self, parent=None, selected=None, planned=None,
                 campus: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("预选课程表")
        self.setModal(True)
        selected = list(selected or [])
        planned = list(planned or [])

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        title = QLabel(f"方案 {len(planned)} 门　｜　灰色为已选 {len(selected)} 门")
        _big(title, 1.0)
        root.addWidget(title)

        entries = [(course, "#f1f3f5") for course in selected]
        entries += [
            ({"code": item["code"], "name": item.get("name") or item["code"],
              "teacher": (item.get("section") or {}).get("teacher", ""),
              "slots": (item.get("section") or {}).get("slots") or []},
             CELL_COLORS[i % len(CELL_COLORS)])
            for i, item in enumerate(planned)
        ]
        root.addWidget(make_timetable_table(
            entries, campus, pending_cells=pending_cells_for(selected)), 1)

        notes = []
        cross = [c.get("name", "") for c in planned
                 if p.is_cross_campus(
                     p.course_campuses({"slots": (c.get("section") or {}).get("slots") or []}),
                     campus)]
        if cross:
            notes.append("⚠ 跨校区：" + "、".join(cross))
        full = [c.get("name", "") for c in planned
                if (c.get("section") or {}).get("full")]
        if full:
            notes.append("已满（确认后加入抢课）：" + "、".join(full))
        root.addWidget(_hint("；".join(notes) if notes
                             else "灰色为当前已选课程，彩色为本次方案。"))

        bar = QHBoxLayout()
        bar.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.setMinimumHeight(34)
        close_btn.setMinimumWidth(110)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        bar.addWidget(close_btn)
        root.addLayout(bar)

        self.resize(1180, 760)


class PlanDialog(QDialog):
    """选课方案预览：课表 + 课程清单 + 反馈修正 + 确认选课。"""

    revise_requested = Signal(str)
    confirm_requested = Signal(dict)

    def __init__(self, parent=None, plan: dict | None = None,
                 selected_courses=None, campus: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("选课方案预览")
        self.setModal(True)
        self._plan = plan or {}
        self._selected = list(selected_courses or [])
        self._campus = campus
        self._busy = False
        self._can_confirm = False
        self._revise_text = "重新排课"

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        self.title = QLabel("")
        _big(self.title, 1.0)
        root.addWidget(self.title)

        self.body = QVBoxLayout()
        self.body.setSpacing(8)
        root.addLayout(self.body, 1)

        self.chat = QListWidget()
        self.chat.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.chat.setMaximumHeight(110)
        root.addWidget(self.chat)

        feedback_row = QHBoxLayout()
        feedback_row.setSpacing(8)
        self.feedback_edit = QLineEdit()
        self.feedback_edit.setMinimumHeight(32)
        self.feedback_edit.setPlaceholderText(
            "回答提问或写修正意见，例如：凑 18 学分 / 选 230071 / 把高数换到周三")
        feedback_row.addWidget(self.feedback_edit, 1)
        self.revise_btn = QPushButton("重新排课")
        self.revise_btn.setMinimumHeight(34)
        self.revise_btn.setMinimumWidth(120)
        self.revise_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.revise_btn.clicked.connect(self._emit_revise)
        feedback_row.addWidget(self.revise_btn)
        root.addLayout(feedback_row)

        bar = QHBoxLayout()
        self.preview_btn = QPushButton("预览预选课程")
        self.preview_btn.setMinimumHeight(36)
        self.preview_btn.setMinimumWidth(150)
        self.preview_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_btn.clicked.connect(self._preview_timetable)
        bar.addWidget(self.preview_btn)
        bar.addStretch(1)
        self.confirm_btn = QPushButton("确认方案")
        self.confirm_btn.setMinimumHeight(36)
        self.confirm_btn.setMinimumWidth(140)
        self.confirm_btn.setStyleSheet(PRIMARY_BUTTON_QSS)
        self.confirm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_btn.clicked.connect(self._emit_confirm)
        bar.addWidget(self.confirm_btn)
        close_btn = QPushButton("关闭")
        close_btn.setMinimumHeight(36)
        close_btn.setMinimumWidth(110)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.reject)
        bar.addWidget(close_btn)
        root.addLayout(bar)

        self.resize(1080, 800)
        self.set_plan(self._plan)

    # ---------------- 对话 ----------------
    def add_message(self, role: str, text: str) -> None:
        item = QListWidgetItem(("你：" if role == "user" else "Agent：") + str(text))
        item.setForeground(QColor("#5f6368" if role == "user"
                                  else STATUS_COLORS["success"]))
        self.chat.addItem(item)
        self.chat.scrollToBottom()

    def begin(self, request: str) -> None:
        """新一轮请求开始：清空方案区，只留进度提示。"""
        self.add_message("user", request)
        self.title.setText("选课 Agent")
        self._clear_body()
        label = QLabel("正在解析需求…")
        label.setWordWrap(True)
        self.body.addWidget(label)
        self._can_confirm = False
        self._busy = True
        self._update_buttons()

    def finish(self) -> None:
        self._can_confirm = False
        self._update_buttons()

    # ---------------- 渲染 ----------------
    def set_plan(self, plan: dict) -> None:
        self._plan = plan or {}
        self._clear_body()
        courses = self._plan.get("courses") or []

        if not self._plan.get("ok"):
            need_input = bool(self._plan.get("need_input"))
            self._revise_text = "回答并继续" if need_input else "重新排课"
            self.title.setText("需要补充信息" if need_input else "未生成方案")
            message = self._plan.get("message") or self._plan.get("error") or "未知原因"
            label = QLabel(str(message))
            label.setWordWrap(True)
            self.body.addWidget(label)
            if need_input:
                self.body.addWidget(_hint("在下方输入回答，点「重新排课」继续。"))
            self._can_confirm = False
            self._update_buttons()
            return

        full_count = self._plan.get("full_count", 0)
        self._revise_text = "重新排课"
        self.title.setText(
            f"方案：{len(courses)} 门课程　｜　{self._plan.get('credits', 0)} 学分"
            + (f"　｜　{full_count} 门已满，确认后加入抢课" if full_count else ""))
        self._can_confirm = bool(courses)

        explanation = (self._plan.get("explanation") or "").strip()
        if explanation:
            note = QLabel(explanation)
            note.setWordWrap(True)
            note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            note.setStyleSheet(
                "QLabel { background: #f7f8fa; border: 1px solid #e3e6ea;"
                " border-radius: 6px; padding: 8px; color: #3c4043; }")
            self.body.addWidget(note)

        if courses:
            self.body.addWidget(self._detail_table(courses))

        notes = []
        if self._selected:
            notes.append(f"灰色为当前已选 {len(self._selected)} 门课程")
        failures = self._plan.get("failures") or []
        if failures:
            notes.append("未排入：" + "；".join(
                f"{f.get('name')}（{f.get('reason')}）" for f in failures))
        unresolved = self._plan.get("unresolved") or []
        if unresolved:
            notes.append("未识别：" + "、".join(unresolved)
                         + "（请补充名称或 6 位课程代码）")
        skipped = self._plan.get("skipped") or []
        if skipped:
            notes.append("已跳过：" + "、".join(skipped))
        if notes:
            self.body.addWidget(_hint("\n".join(notes)))
        self._update_buttons()

    def _detail_table(self, courses: list) -> QTableWidget:
        columns = ["课程", "代码", "学分", "教学班", "教师", "时间", "状态"]
        table = QTableWidget(len(courses), len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.horizontalHeader().setHighlightSections(False)
        table.horizontalHeader().setStretchLastSection(False)
        table.setMaximumHeight(min(56 + 30 * len(courses), 240))

        for r, item in enumerate(courses):
            section = item.get("section") or {}
            slots = section.get("slots") or []
            when = " / ".join(" ".join(x for x in (s.get("weeks"), s.get("time"), s.get("room")) if x)
                              for s in slots) or "无固定时间"
            full = bool(section.get("full"))
            cells = [item.get("name") or item["code"], item["code"],
                     f"{float(item.get('credit') or 0):g}",
                     str(section.get("seq") or section.get("class_no") or ""),
                     section.get("teacher", ""), when,
                     "已满" if full else "待提交"]
            for col, value in enumerate(cells):
                cell = QTableWidgetItem(str(value))
                cell.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                if col in (2, 3, 6):
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if col == 6 and full:
                    cell.setBackground(QColor("#fde7e9"))
                table.setItem(r, col, cell)
            table.setRowHeight(r, 28)

        for i, width in enumerate((150, 80, 60, 80, 90, 220, 80)):
            table.setColumnWidth(i, width)
        table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        return table

    def _clear_body(self) -> None:
        while self.body.count():
            item = self.body.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    # ---------------- 交互 ----------------
    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._update_buttons()

    def _update_buttons(self) -> None:
        self.feedback_edit.setEnabled(not self._busy)
        self.revise_btn.setEnabled(not self._busy)
        self.revise_btn.setText("处理中…" if self._busy else self._revise_text)
        self.confirm_btn.setEnabled(self._can_confirm and not self._busy)
        self.preview_btn.setEnabled(self._can_confirm and not self._busy)

    def _emit_revise(self) -> None:
        if self._busy:
            return
        text = self.feedback_edit.text().strip()
        if not text:
            QMessageBox.information(self, "提示", "请先输入回答或修正意见。")
            return
        self.revise_requested.emit(text)

    def _emit_confirm(self) -> None:
        if self._busy or not self._can_confirm:
            return
        self.confirm_requested.emit(dict(self._plan))

    def _preview_timetable(self) -> None:
        plan = self._plan or {}
        courses = plan.get("courses") or []
        if not plan.get("ok") or not courses:
            return
        PlanTimetableDialog(self, self._selected, courses, self._campus).exec()


class PendingCoursesDialog(QDialog):
    """培养方案中应读但尚未修读的课程，按课程类别分组。"""

    def __init__(self, parent=None, pending: dict | None = None,
                 selected_codes=None, fetcher=None, submitter=None,
                 offer_cache: dict | None = None,
                 offer_lock=None, campus: str = "", grab_adder=None,
                 selected=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("应读未读课程")
        self.setModal(True)
        pending = pending or {}
        groups = pending.get("groups") or []
        self._campus = campus
        self._grab_adder = grab_adder
        self._selected_codes = {str(x) for x in (selected_codes or [])}
        self._selected = selected or {}
        self.selection_changed = False
        self._previous_codes = {str(x) for x in (pending.get("previous_codes") or [])}
        self._fetcher = fetcher
        self._submitter = submitter
        self._term_id = pending.get("term_id")
        self._semester_label = pending.get("semester_label", "")
        self._row_courses: dict = {}
        self._row_items: dict[str, list[QTableWidgetItem]] = {}
        self._status_items: dict[str, QTableWidgetItem] = {}
        self._offer_cache = offer_cache if offer_cache is not None else {}
        self._offer_lock = offer_lock or threading.Lock()
        self._closed_codes: set[str] = set()
        self._failed_codes: set[str] = set()
        self._scan_codes: list[str] = []
        self._scan_total = 0
        self._scan_done = 0
        self._scan_started = False
        self._scan_finished = False
        self._closing = False
        self._scanner: OfferScanner | None = None
        self._scan_thread: threading.Thread | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        sel_count = sum(1 for g in groups for c in (g.get("courses") or [])
                        if str(c.get("code")) in self._selected_codes)
        title = QLabel(f"共 {pending.get('count', 0)} 门未读课程　｜　"
                       f"合计 {pending.get('total_credit', 0)} 学分"
                       + (f"　｜　其中 {sel_count} 门本学期已选（黄色）" if sel_count else ""))
        _big(title, 1.0)
        root.addWidget(title)
        root.addWidget(_hint("提示：双击任意课程，查看该课程本学期的开课情况（所有教学班与上课时间）。"
                             "首次打开会在后台检查本学期开课情况（约几十秒），"
                             "不开课的课程会以浅红底色标出；"
                             "上学期已选但未出分的课程会标为「上学期已选」。"))
        self.scan_label = _hint("")
        root.addWidget(self.scan_label)

        columns = ["课程代码", "课程名称", "学分", "计划学期", "状态"]
        rows: list = []
        for g in groups:
            rows.append(("group", g))
            for c in g.get("courses") or []:
                rows.append(("course", c))

        table = QTableWidget(len(rows), len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setHighlightSections(False)
        header.setStretchLastSection(False)

        can_scan = self._fetcher is not None and bool(self._term_id)
        for r, (kind, obj) in enumerate(rows):
            if kind == "group":
                table.setSpan(r, 0, 1, len(columns))
                text = f"{obj['category']}　—　{obj['count']} 门 / {obj['credit']} 学分"
                if obj.get("required") is not None:
                    text += (f"　｜　要求 {float(obj['required']):g} 学分"
                             f" / 已修 {float(obj.get('earned', 0)):g} 学分")
                item = QTableWidgetItem(text)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                font = QFont(item.font())
                font.setBold(True)
                item.setFont(font)
                item.setBackground(QColor("#eef2f7"))
                table.setItem(r, 0, item)
                table.setRowHeight(r, 32)
            else:
                code = str(obj.get("code", ""))
                is_selected = code in self._selected_codes
                is_previous = code in self._previous_codes
                cached = self._cache_get(code)
                if is_selected:
                    status = "已选"
                    status_color = None
                    row_bg = "#fff3b0"
                elif is_previous:
                    status = "上学期已选"
                    status_color = STATUS_COLORS["idle"]
                    row_bg = "#e8f0fe"
                elif cached is None:
                    can_check = can_scan and bool(code)
                    status = "查询中…" if can_check else ""
                    status_color = STATUS_COLORS["idle"] if can_check else None
                    row_bg = None
                elif cached:
                    if p.is_cross_campus(p.classes_campuses(cached), self._campus):
                        status = "⚠ 跨校区"
                        status_color = STATUS_COLORS["running"]
                        row_bg = "#fff4e5"
                    else:
                        status = ""
                        status_color = None
                        row_bg = None
                else:
                    status = "本学期不开课"
                    status_color = None
                    row_bg = "#fde7e9"
                    self._closed_codes.add(code)

                cells = [obj.get("code", ""), obj.get("name", ""),
                         f"{float(obj.get('credit', 0)):g}", obj.get("plan", ""),
                         status]
                items: list[QTableWidgetItem] = []
                for col, val in enumerate(cells):
                    item = QTableWidgetItem(str(val))
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if col in (2, 4):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if row_bg:
                        item.setBackground(QColor(row_bg))
                    if col == 4:
                        if status_color:
                            item.setForeground(QColor(status_color))
                        item.setToolTip("双击查看本学期开课情况"
                                        + ("；跨校区课程，谨慎选择"
                                           if status == "⚠ 跨校区" else ""))
                    table.setItem(r, col, item)
                    items.append(item)
                table.setRowHeight(r, 30)
                self._row_courses[r] = obj
                self._row_items[code] = items
                self._status_items[code] = items[4]
                if (code and not is_selected and not is_previous
                        and cached is None and can_scan):
                    self._scan_codes.append(code)

        table.setColumnWidth(0, 110)
        table.setColumnWidth(1, 380)
        table.setColumnWidth(2, 70)
        table.setColumnWidth(3, 150)
        table.setColumnWidth(4, 130)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.itemDoubleClicked.connect(self._on_double_click)
        table.setToolTip("双击查看本学期开课情况")
        root.addWidget(table, 1)

        bar = QHBoxLayout()
        bar.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.setMinimumHeight(34)
        close_btn.setMinimumWidth(110)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        bar.addWidget(close_btn)
        root.addLayout(bar)

        self.resize(920, 740)
        self._update_scan_label()
        self.finished.connect(self._on_dialog_finished)
        if self._scan_codes:
            QTimer.singleShot(0, self._start_offer_scan)

    def _cache_get(self, code: str):
        if not self._term_id:
            return None
        key = (int(self._term_id), str(code))
        with self._offer_lock:
            return self._offer_cache.get(key)

    def _update_scan_label(self) -> None:
        if self._scan_started and not self._scan_finished:
            self.scan_label.setText(
                f"正在检查本学期开课情况… {self._scan_done}/{self._scan_total}")
            return
        if self._scan_finished:
            parts = []
            if self._closed_codes:
                parts.append(f"{len(self._closed_codes)} 门本学期不开课（浅红底色）")
            if self._failed_codes:
                parts.append(f"{len(self._failed_codes)} 门查询失败，双击可重试")
            self.scan_label.setText("检查完成：" + ("；".join(parts) if parts
                                                    else "本学期应读未读课程均可开课"))
        elif self._closed_codes:
            self.scan_label.setText(f"其中 {len(self._closed_codes)} 门本学期不开课（浅红底色）")
        else:
            self.scan_label.setText("")

    def _start_offer_scan(self) -> None:
        if self._closing or self._scan_started or not self._scan_codes:
            return
        self._scan_started = True
        self._scan_codes = list(dict.fromkeys(self._scan_codes))
        self._scan_total = len(self._scan_codes)
        self._scanner = OfferScanner(self._fetcher, self._term_id, self._scan_codes)
        self._scanner.row_ready.connect(self._on_offer_ready)
        self._scanner.progress.connect(self._on_offer_progress)
        self._scanner.finished.connect(self._on_offer_finished)
        self._scan_thread = threading.Thread(target=self._scanner.run, daemon=True)
        self._scan_thread.start()
        self._update_scan_label()

    def _apply_offer_style(self, code: str, text: str, color: str | None,
                           background: str | None) -> None:
        if code in self._selected_codes:
            return
        status_item = self._status_items.get(code)
        items = self._row_items.get(code)
        if status_item is None or not items:
            return
        status_item.setText(text)
        if color:
            status_item.setForeground(QColor(color))
        else:
            status_item.setData(Qt.ItemDataRole.ForegroundRole, None)
        for item in items:
            if background:
                item.setBackground(QColor(background))
            else:
                item.setData(Qt.ItemDataRole.BackgroundRole, None)

    def _on_offer_ready(self, code: str, state: str, classes) -> None:
        if code in self._selected_codes:
            return
        if state == "error":
            self._failed_codes.add(code)
            self._apply_offer_style(code, "查询失败", STATUS_COLORS["running"], None)
        elif classes:
            self._failed_codes.discard(code)
            if p.is_cross_campus(p.classes_campuses(classes), self._campus):
                self._apply_offer_style(code, "⚠ 跨校区",
                                        STATUS_COLORS["running"], "#fff4e5")
            else:
                self._apply_offer_style(code, "", None, None)
        else:
            self._failed_codes.discard(code)
            self._closed_codes.add(code)
            self._apply_offer_style(code, "本学期不开课", None, "#fde7e9")
        self._update_scan_label()

    def _on_offer_progress(self, done: int, total: int) -> None:
        self._scan_done = done
        self._update_scan_label()

    def _on_offer_finished(self, _ok: int, _failed: int) -> None:
        self._scan_finished = True
        self._update_scan_label()

    def _stop_offer_scan(self) -> None:
        if self._scanner is not None:
            self._scanner.stop()

    def _on_dialog_finished(self, _result: int) -> None:
        self._closing = True
        self._stop_offer_scan()

    def closeEvent(self, event) -> None:
        self._closing = True
        self._stop_offer_scan()
        super().closeEvent(event)

    def _on_double_click(self, item) -> None:
        course = self._row_courses.get(item.row())
        if not course:
            return
        code = str(course.get("code", ""))
        classes = self._cache_get(code)
        if classes is None:
            if self._fetcher is None:
                QMessageBox.information(self, "提示", "尚未登录，请先点「开始运行」获取数据。")
                return
            if not self._term_id:
                QMessageBox.information(self, "提示", "缺少选课学期编号，请先点「开始运行」。")
                return
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                classes = self._fetcher(code, int(self._term_id))
            except Exception as exc:
                QMessageBox.critical(self, "获取失败", str(exc))
                return
            finally:
                QApplication.restoreOverrideCursor()
            self._on_offer_ready(code, "closed" if not classes else "offered", classes)
        dlg = CourseClassesDialog(self, course, classes, self._semester_label,
                                  self._submitter, grab_adder=self._grab_adder,
                                  selected=self._selected, campus=self._campus)
        dlg.exec()
        if dlg.selection_changed:
            self.selection_changed = True
            self.accept()


class GrabModeDialog(QDialog):
    """教学班已满：选择抢课方式，加入抢课任务。"""

    def __init__(self, parent=None, course_name: str = "", class_no: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("加入抢课")
        self.setModal(True)
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)

        root.addWidget(QLabel(f"{course_name}　教学班 {class_no} 已满，请选择抢课方式："))
        self._group = QButtonGroup(self)
        for i, (value, label, desc) in enumerate(MODES):
            radio = QRadioButton(label)
            radio.setToolTip(desc)
            self._group.addButton(radio, i)
            root.addWidget(radio)
            if value == "FQTS":
                radio.setChecked(True)
        root.addWidget(_hint("加入后到「抢课」页开始抢课；调课模式还需补全退课班号与回滚ID。"))

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_btn.setText("确认")
        ok_btn.setDefault(True)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def mode(self) -> str:
        index = self._group.checkedId()
        return MODE_VALUES[index] if 0 <= index < len(MODE_VALUES) else MODE_VALUES[1]


class CourseClassesDialog(QDialog):
    """某门课本学期的开课情况：所有教学班与上课时间；不开课时显示「无」。"""

    def __init__(self, parent=None, course: dict | None = None,
                 classes: list | None = None, semester: str = "",
                 submitter=None, grab_adder=None, selected=None,
                 campus: str = "") -> None:
        super().__init__(parent)
        course = course or {}
        classes = classes or []
        self._course = course
        self._submitter = submitter
        self._grab_adder = grab_adder
        self._selected = selected or {}
        self._campus = campus
        self._preview = None
        self.selection_changed = False
        self._row_classes: dict = {}
        self.setWindowTitle("本学期开课情况")
        self.setModal(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        title = QLabel(f"{course.get('name', '')}（{course.get('code', '')}）"
                       f"　｜　学分 {float(course.get('credit', 0)):g}")
        _big(title, 1.0)
        root.addWidget(title)
        root.addWidget(_hint(f"计划学期：{course.get('plan', '—')}"
                             + (f"　｜　{semester}" if semester else "")))

        content = QHBoxLayout()
        content.setSpacing(12)
        left = QVBoxLayout()
        left.setSpacing(8)

        if not classes:
            msg = QLabel("无 —— 本学期不开课")
            msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
            _big(msg, 3.0)
            _set_color(msg, "#c42b1c")
            left.addWidget(msg, 1)
        else:
            columns = ["教学班代码", "序号", "校区", "任课教师",
                       "已录/名额", "上课周次", "上课时间", "上课地点"]
            table = QTableWidget(len(classes), len(columns))
            table.setHorizontalHeaderLabels(columns)
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            table.setShowGrid(False)
            table.setAlternatingRowColors(True)
            table.horizontalHeader().setHighlightSections(False)
            table.horizontalHeader().setStretchLastSection(False)

            for r, c in enumerate(classes):
                slots = c.get("slots") or []
                def join(key):
                    if not slots:
                        return "—"
                    return "\n".join(s.get(key, "") for s in slots)
                full = p.class_is_full(c)
                cells = [c.get("class_no", ""), c.get("seq", ""), c.get("campus", ""),
                         c.get("teacher", ""),
                         f"{c.get('enrolled', '')}/{c.get('capacity', '')}"
                         + ("（已满）" if full else ""),
                         join("weeks"), join("time"), join("room")]
                for col, val in enumerate(cells):
                    item = QTableWidgetItem(str(val))
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if col in (1, 4):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if full and col == 4:
                        item.setBackground(QColor("#fde7e9"))
                        item.setToolTip("已满：双击将改为加入抢课任务，不提交选课")
                    table.setItem(r, col, item)
                table.setRowHeight(r, max(30, 22 * max(1, len(slots))))
                self._row_classes[r] = c

            for i, width in enumerate((95, 50, 90, 100, 110, 95, 130, 130)):
                table.setColumnWidth(i, width)
            table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
            table.itemDoubleClicked.connect(self._on_double_click)
            table.currentCellChanged.connect(self._on_current_changed)
            table.setToolTip("选中教学班即在右侧课程表预览（支持键盘上下键）；双击发送选课请求（已满则转抢课）")
            left.addWidget(table, 1)
            left.addWidget(_hint(
                f"共 {len(classes)} 个教学班。选中教学班即在右侧课程表预览"
                "（单击或键盘上下键，冲突格子红框）；双击未满的教学班直接选课；"
                "双击已满的教学班则不提交，改为选择抢课方式并加入抢课任务。"))

        self._preview = PreviewTimetablePanel(self, self._selected, self._campus)
        content.addLayout(left, 3)
        content.addWidget(self._preview, 2)
        root.addLayout(content, 1)

        bar = QHBoxLayout()
        bar.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.setMinimumHeight(34)
        close_btn.setMinimumWidth(110)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        bar.addWidget(close_btn)
        root.addLayout(bar)

        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.resize(min(1720, max(1200, area.width() - 60)),
                        min(900, max(700, area.height() - 60)))
        else:
            self.resize(1720, 900)

    def _on_current_changed(self, row: int, column: int,
                            previous_row: int, previous_column: int) -> None:
        cls = self._row_classes.get(row)
        if not cls:
            return
        self._preview.preview(self._course, cls)

    def _ask_grab(self, cls: dict) -> None:
        """已满教学班：不提交选课，改为选择抢课方式并加入抢课任务。"""
        if self._grab_adder is None:
            QMessageBox.information(self, "提示", "当前无法加入抢课任务。")
            return
        class_no = str(cls.get("class_no", "")).strip()
        if not class_no:
            QMessageBox.warning(self, "无法加入", "该教学班缺少选课序号（cttId）。")
            return
        course = self._course
        dialog = GrabModeDialog(self, str(course.get("name", "")), class_no)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        task = {
            "mode": dialog.mode(),
            "main_id": str(course.get("code", "")),
            "target_ids": [class_no],
            "del_class_no": "",
            "del_raw_id": "",
        }
        try:
            added, message = self._grab_adder(task)
        except Exception as exc:
            QMessageBox.critical(self, "加入失败", str(exc))
            return
        QMessageBox.information(self, "已加入抢课" if added else "提示", message)

    def _on_double_click(self, item) -> None:
        cls = self._row_classes.get(item.row())
        if not cls:
            return
        if p.class_is_full(cls):
            self._ask_grab(cls)
            return
        if self._submitter is None:
            QMessageBox.information(self, "提示", "尚未登录，请先点「开始运行」获取数据。")
            return

        class_no = str(cls.get("class_no", "")).strip()
        if not class_no:
            QMessageBox.warning(self, "无法选课", "该教学班缺少选课序号（cttId）。")
            return

        name = self._course.get("name", "")
        code = self._course.get("code", "")
        slots = cls.get("slots") or []
        detail = "\n".join(
            ("  " + " ".join(x for x in (s.get("weeks"), s.get("time"), s.get("room")) if x)).strip()
            for s in slots
        ) or "  （无固定时间）"

        answer = QMessageBox.question(
            self, "确认选课",
            f"确定要提交选课请求吗？\n\n"
            f"课程：{name}（{code}）\n"
            f"教学班：{class_no}　序号 {cls.get('seq', '')}\n"
            f"教师：{cls.get('teacher', '')}\n"
            f"时间地点：\n{detail}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = self._submitter(class_no)
        except Exception as exc:
            QMessageBox.critical(self, "选课失败",
                                 f"请求异常：{type(exc).__name__}: {exc}")
            return
        finally:
            QApplication.restoreOverrideCursor()

        if isinstance(result, dict) and result.get("success"):
            self.selection_changed = True
            QMessageBox.information(
                self, "选课成功",
                f"{name}（{code}）\n教学班 {class_no} 选课成功。\n\n"
                "已自动刷新已选课程。")
            self.accept()
            return

        reason = "未知原因（服务端未返回说明）"
        if isinstance(result, dict):
            for key in ("msg", "message", "errMsg", "error", "info"):
                if result.get(key):
                    reason = str(result[key])
                    break
            else:
                reason = str(result)
        elif result is not None:
            reason = str(result)
        QMessageBox.warning(self, "选课失败",
                            f"课程：{name}（{code}）\n教学班：{class_no}\n\n原因：{reason}")


# =============================================================================
# 工作线程：fetch（登录+抓取课程） / grab（抢课循环）
# =============================================================================
# =============================================================================
# 选课 Agent：需求解析 → 现场抓取 → 排课
# =============================================================================
class AgentRunner(QObject):
    finished = Signal(dict)

    def __init__(self, llm_cfg: dict, request: str, previous: dict | None,
                 feedback: str, fetcher, catalog: list, groups: list,
                 selected_codes: set, occupied: set,
                 home_campus: str = "", previous_plan: list | None = None) -> None:
        super().__init__()
        self.llm_cfg = llm_cfg
        self.request = request
        self.previous = previous
        self.feedback = feedback
        self.fetcher = fetcher
        self.catalog = catalog
        self.groups = groups
        self.selected_codes = selected_codes
        self.occupied = occupied
        self.home_campus = home_campus
        self.previous_plan = list(previous_plan or [])

    def run(self) -> None:
        try:
            constraints = agent.parse_requirements(
                self.llm_cfg, self.request, self.previous, self.feedback,
                self.previous_plan)
            # 防串轮：有学分/门数目标时，本轮消息没提到的上一轮点名课不参与
            turn_text = str(self.feedback or self.request or "")
            if ((constraints.get("max_credit") or constraints.get("course_count"))
                    and constraints.get("courses")):
                stale = {str(t) for t in (self.previous or {}).get("courses") or []}
                constraints["courses"] = [
                    t for t in constraints["courses"]
                    if str(t) not in stale or agent._mentioned(str(t), turn_text)]
            try:
                mapping = agent.map_courses(
                    self.llm_cfg, constraints, self.catalog)
            except Exception:
                mapping = {}
            resolved = agent.resolve_courses(
                constraints, self.catalog, self.selected_codes, mapping)
            items = list(resolved["items"])
            named = bool(constraints.get("courses"))
            credit_goal = constraints.get("max_credit")
            count_goal = constraints.get("course_count")
            auto = bool(credit_goal or count_goal)
            if named and not items and not resolved["unresolved"]:
                named = False
            constraints["exclude_codes"] = resolved.get("exclude_codes") or []
            previous = list(self.previous_plan or [])
            keep_previous = bool(previous) and not constraints.get("reset")
            previous_codes = {str(c.get("code")) for c in previous if c.get("code")}
            named_codes = {str(i["code"]) for i in items}
            prev_only = ([c for c in previous
                          if str(c.get("code")) not in named_codes
                          and not agent._is_excluded(
                              {"code": c.get("code"),
                               "name": c.get("name") or ""},
                              constraints.get("exclude"),
                              constraints["exclude_codes"])]
                         if keep_previous else [])
            prev_credits = round(sum(float(c.get("credit") or 0) for c in prev_only), 2)
            base_credits = round(
                sum(float(i.get("credit") or 0) for i in items) + prev_credits, 2)
            base_count = len(items) + len(prev_only)

            if auto and (items or not named):
                budget = (round(float(credit_goal) - base_credits, 2)
                          if credit_goal else None)
                need = (int(count_goal) - base_count if count_goal else None)
                if (budget is None or budget > 0
                        or (need is not None and need > 0)):
                    more = agent.auto_fill(
                        self.groups, budget if (budget or 0) > 0 else None,
                        set(self.selected_codes) | previous_codes | named_codes,
                        need, constraints.get("exclude"),
                        constraints["exclude_codes"])
                    if more:
                        items = items + more
                        resolved["items"] = items

            if keep_previous:
                known = {str(i["code"]) for i in items}
                for course in previous:
                    code = str(course.get("code") or "")
                    if not code or code in known:
                        continue
                    if agent._is_excluded(
                            {"code": code, "name": course.get("name") or ""},
                            constraints.get("exclude"),
                            constraints["exclude_codes"]):
                        continue
                    items.append({"code": code,
                                  "name": course.get("name") or code,
                                  "credit": course.get("credit"),
                                  "source": "previous"})
                    known.add(code)
                resolved["items"] = items

            if not items:
                hint = "、".join(resolved["unresolved"])
                question = constraints.get("question")
                if named:
                    message = (f"没找到你点名的课程：{hint or '（空）'}。"
                               "请换成更准确的名称或 6 位课程代码；"
                               "也可以直接说「按必修随便选」，我按缺口补足。")
                elif question:
                    message = question
                    if hint:
                        message += f"（未识别：{hint}）"
                elif hint:
                    message = (f"没有可排的课程。未识别的课程：{hint}；"
                               "请补充名称或 6 位课程代码，或给出学分目标。")
                else:
                    message = ("没有可排的课程。请告诉我要选哪些课（课程名或 6 位课程代码）、"
                               "要凑多少学分，或者直接说「随便选一门」。")
                self.finished.emit({"ok": False, "need_input": True,
                                    "message": message, "constraints": constraints})
                return

            details, failed = agent.fetch_details(
                [item["code"] for item in items], self.fetcher)
            prepared = self._prepare(items, details, failed)
            plan = agent.schedule(prepared, self.occupied, constraints,
                                  self.home_campus)
            if auto:
                plan, prepared = self._top_up(plan, prepared, constraints)
            plan["aliases"] = self._aliases(mapping)
            plan["explanation"] = agent.explain(
                constraints, plan, auto,
                resolved["unresolved"], resolved["skipped"])

            plan.update({
                "ok": True,
                "constraints": constraints,
                "unresolved": resolved["unresolved"],
                "skipped": resolved["skipped"],
            })
            self.finished.emit(plan)
        except Exception as exc:
            self.finished.emit({"ok": False, "error": str(exc)})

    def _aliases(self, mapping: dict) -> dict:
        """把「模型识别出的别名 → 课程名」整理出来，供方案说明展示。"""
        result = {}
        by_code = {str(c.get("code")): str(c.get("name") or "")
                   for c in self.catalog or []}
        for token, code in ((mapping or {}).get("courses") or {}).items():
            name = by_code.get(str(code)) if code else ""
            if name:
                result[token] = name
        return result

    @staticmethod
    def _prepare(items: list, details: dict, failed: dict) -> list:
        prepared = []
        for item in items:
            detail = details.get(item["code"])
            if detail is None:
                prepared.append({**item, "detail": {},
                                 "fetch_error": failed.get(item["code"], "")})
            else:
                prepared.append({**item, "detail": detail})
        return prepared

    def _top_up(self, plan: dict, prepared: list, constraints: dict):
        """补足时不断换下一批课，直到达标、没有更多课，或达到尝试上限。"""
        credit_goal = constraints.get("max_credit")
        count_goal = constraints.get("course_count")
        tried = {item["code"] for item in prepared}
        attempts = 0
        for _ in range(12):
            budget = (round(float(credit_goal) - float(plan.get("credits") or 0), 2)
                      if credit_goal else None)
            need = (int(count_goal) - len(plan.get("courses") or [])
                    if count_goal else None)
            if budget is not None and budget <= 0:
                break
            if need is not None and need <= 0:
                break
            if budget is None and need is None:
                break
            if attempts >= 80:
                break
            more = agent.auto_fill(self.groups, budget,
                                   set(self.selected_codes) | tried, need,
                                   constraints.get("exclude"),
                                   constraints.get("exclude_codes"))
            if not more:
                break
            attempts += len(more)
            tried.update(item["code"] for item in more)
            details, failed = agent.fetch_details(
                [item["code"] for item in more], self.fetcher)
            prepared = prepared + self._prepare(more, details, failed)
            plan = agent.schedule(prepared, self.occupied, constraints,
                                  self.home_campus)
        return plan, prepared


class EnrollRunner(QObject):
    """按方案逐个提交选课；已满的留给 FQTS 抢课任务。"""

    finished = Signal(dict)

    def __init__(self, plan: dict, submitter) -> None:
        super().__init__()
        self.plan = plan or {}
        self.submitter = submitter

    def run(self) -> None:
        ok, failed, full = [], [], []
        for item in self.plan.get("courses") or []:
            section = item.get("section") or {}
            code = str(item.get("code") or "")
            name = item.get("name") or code
            class_no = str(section.get("class_no") or "")
            if not class_no:
                failed.append({"code": code, "name": name, "reason": "缺少教学班编号"})
                continue
            if section.get("full"):
                full.append({"code": code, "name": name, "class_no": class_no})
                continue
            try:
                result = self.submitter(class_no)
            except Exception as exc:
                failed.append({"code": code, "name": name, "reason": str(exc)})
                continue
            if isinstance(result, dict) and result.get("success"):
                ok.append({"code": code, "name": name, "class_no": class_no})
            else:
                reason = _result_reason(result)
                if _looks_full(reason):
                    full.append({"code": code, "name": name, "class_no": class_no})
                else:
                    failed.append({"code": code, "name": name, "reason": reason})
        self.finished.emit({"ok": ok, "failed": failed, "full": full})


def _result_reason(result) -> str:
    if isinstance(result, dict):
        for key in ("msg", "message", "errMsg", "error", "info"):
            if result.get(key):
                return str(result[key])
        return str(result)
    return str(result)


def _looks_full(reason: str) -> bool:
    text = str(reason or "")
    return any(word in text for word in ("名额", "已满", "满员", "人数上限", "上限"))


class Worker(threading.Thread):
    NET_BACKOFF = (30, 60, 120, 240, 480, 600)

    def __init__(self, phase: str, session: dict | None = None) -> None:
        super().__init__(daemon=True, name="dhu-" + phase)
        self.phase = phase
        self.session: dict = dict(session or {})
        self.stop_event = threading.Event()
        self.continue_event = threading.Event()
        self.notify_cfg: dict = {}

    def request_stop(self) -> None:
        self.stop_event.set()
        self.continue_event.set()

    def request_continue(self) -> None:
        self.continue_event.set()

    def _notify_user(self, title: str, body: str = "", level: str = "info") -> None:
        """Server酱推送（可选）；未配置时只写日志，不影响抢课。"""
        state.push_log(level, title + (f"：{body}" if body else ""))
        cfg = self.notify_cfg or {}
        if not (cfg.get("enabled") and cfg.get("sendkey")):
            return
        ok, message = notify.serverchan_push(cfg["sendkey"], title, body)
        if not ok:
            state.push_log("warn", f"Server酱通知发送失败：{message}")

    def _login_with_retry(self, username: str, password: str, reason: str,
                          attempts: int | None = None,
                          notify_fail: bool = True) -> bool:
        total = int(attempts or MAX_RELOGIN_ATTEMPTS)
        for attempt in range(1, total + 1):
            if self.stop_event.is_set():
                return False
            try:
                submit_h, query_h, public_h = login(username, password)
                self.session.update({"submit": submit_h, "query": query_h, "public": public_h})
                state.push_log("info", f"{reason}成功（第 {attempt} 次尝试）")
                return True
            except Exception as exc:
                state.push_log("warn", f"{reason}失败（{attempt}/{total}）：{exc}")
                if attempt < total and not self.stop_event.wait(2.0):
                    continue
                if self.stop_event.is_set():
                    return False
        if notify_fail:
            self._notify_user(f"连续 {total} 次{reason}失败，请人工处理", level="error")
        return False

    def _ensure_session(self, username: str, password: str, reason: str) -> bool:
        if self.session.get("query"):
            state.push_log("info", "复用已有登录会话")
            return True
        return self._login_with_retry(username, password, reason)

    def _sleep(self, seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if self.stop_event.wait(0.1):
                return True
        return False

    def run(self) -> None:
        try:
            (username, password, term_id, active_mode, proxy_enabled,
             proxy_host, proxy_port, loop_interval, tasks, notify_cfg) = load_config(CONFIG_PATH)
            self.notify_cfg = notify_cfg or {}
        except Exception as exc:
            state.push_log("error", f"读取 config.json 失败：{exc}")
            if self.phase == "fetch":
                state.update(selected={"status": "error", "error": f"读取配置失败：{exc}"},
                             pending={"status": "error", "error": f"读取配置失败：{exc}"})
            else:
                state.update(status="error")
            return

        api.init_proxy(proxy_enabled, proxy_host, proxy_port)

        if self.phase == "fetch":
            self._run_fetch(username, password, term_id)
        else:
            self._run_grab(username, password, term_id, active_mode, loop_interval, tasks)

    def _run_fetch(self, username: str, password: str, term_id: int) -> None:
        semester = TERM_BY_ID.get(term_id, "")
        state.update(selected={"status": "loading"}, pending={"status": "loading"})
        state.push_log("info", f"正在获取 {semester_label(semester)} 的已选课程与应读未读课程…")

        if not self._ensure_session(username, password, "登录"):
            state.update(selected={"status": "error", "error": "登录失败"},
                         pending={"status": "error", "error": "登录失败"})
            return

        # 1) 当前已选课程
        try:
            data = api.fetch_selected_courses(self.session["query"])
        except Exception as exc:
            state.push_log("error", f"获取已选课程失败：{exc}")
            state.update(selected={"status": "error", "error": f"{type(exc).__name__}: {exc}"})
            # 会话可能已失效：清空，让界面解锁「开始运行」以便重新登录
            self.session.clear()
        else:
            payload = p.parse_selected_courses(data, semester)
            payload["status"] = "ok"
            payload["semester_label"] = semester_label(semester)
            payload["fetched_at"] = datetime.now().strftime("%H:%M:%S")
            state.update(selected=payload)
            conflicts = [c["name"] for c in payload["courses"] if c.get("conflict")]
            state.push_log("success",
                           f"当前已选课程：{len(payload['courses'])} 门，总学分 {payload['total_credit']}"
                           + ("；⚠ 存在时间冲突" if conflicts else ""))

        # 2) 应读未读课程（培养方案中尚未出分的课程）
        try:
            ts_data = api.fetch_ts_courses(username, semester, self.session["query"])
        except Exception as exc:
            state.push_log("error", f"获取应读未读课程失败：{exc}")
            state.update(pending={"status": "error", "error": f"{type(exc).__name__}: {exc}"})
        else:
            pending = p.parse_pending_courses(ts_data, TERM_BY_ID.get(term_id, ""))
            pending["status"] = "ok"
            pending["term_id"] = term_id
            pending["semester_label"] = semester_label(semester)
            state.update(pending=pending)
            state.push_log("success",
                           f"应读未读课程：{pending['count']} 门，合计 {pending['total_credit']} 学分")

    def _wait_backoff(self, failures: int) -> bool:
        """按失败次数递增等待；返回 True 表示收到停止请求。"""
        if failures < 3:
            return self._sleep(2.0)
        wait = self.NET_BACKOFF[min(failures - 3, len(self.NET_BACKOFF) - 1)]
        state.push_log("info", f"连续 {failures} 次连不上，{wait} 秒后重试（不会退出）")
        return self._sleep(wait)

    def _alert_network(self, failures: int, exc) -> None:
        self._notify_user(
            "抢课中断：连不上选课系统",
            f"- 时间：{datetime.now():%Y-%m-%d %H:%M:%S}\n"
            f"- 连续失败：{failures} 次\n"
            f"- 最近错误：{exc}\n"
            f"- 已自动重试（30/60/120/240/480/600 秒），不会退出",
            level="warn")

    def _alert_success(self) -> None:
        info = state.get_state().get("last_success") or {}
        code = str(info.get("main_id") or "")
        name = self._course_name(code) or code or "课程"
        class_no = str(info.get("class_no") or "")
        self._notify_user(
            f"抢课成功：{name}",
            f"- 课程：{name}（{code}）\n- 教学班：{class_no}\n"
            f"- 时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
            level="success")

    @staticmethod
    def _course_name(code: str) -> str:
        pending = state.get_state().get("pending") or {}
        for group in pending.get("groups") or []:
            for course in group.get("courses") or []:
                if str(course.get("code")) == str(code):
                    return str(course.get("name") or "")
        return ""

    def _run_grab(self, username: str, password: str, term_id: int,
                  active_mode: str, loop_interval: float, tasks: list) -> None:
        state.update(active_mode=active_mode, status="running", success=False,
                     round=0, query_count=0, notify="", last_success=None)
        state.push_log("info", f"抢课启动：模式 {active_mode}，任务 {len(tasks)} 个，间隔 {loop_interval}s")

        active_tasks = [t for t in tasks if t.mode == active_mode]
        if not active_tasks:
            state.push_log("warn", f"没有与激活模式 {active_mode} 匹配的任务，已停止")
            state.update(status="idle")
            return

        failures = 0
        alerted = False

        try:
            while not self.stop_event.is_set():
                state.update(status="running")

                if not self.session.get("query"):
                    if not self._login_with_retry(username, password, "登录",
                                                  attempts=1, notify_fail=False):
                        failures += 1
                        state.push_log("warn", f"连接失败（{failures}）：登录未成功")
                        if failures >= 3 and not alerted:
                            self._alert_network(failures, "登录失败")
                            alerted = True
                        if self._wait_backoff(failures):
                            break
                        continue
                    failures = 0
                    alerted = False

                submit_h = self.session["submit"]
                query_h = self.session["query"]
                public_h = self.session["public"]

                try:
                    for task in active_tasks:
                        if self.stop_event.is_set():
                            break
                        run_task(task, submit_h, query_h, public_h, term_id)
                except api.NetworkDown as exc:
                    failures += 1
                    state.push_log("warn", f"连接失败（{failures}）：{exc}")
                    if failures >= 3 and not alerted:
                        self._alert_network(failures, exc)
                        alerted = True
                    if self._wait_backoff(failures):
                        break
                    continue
                except RestartRequired:
                    state.push_log("warn", "触发重新登录（进程内）")
                    self.session.pop("query", None)
                    continue
                except Exception as exc:
                    state.push_log("error", f"运行异常，已停止：{type(exc).__name__}: {exc}")
                    state.update(status="error")
                    return

                failures = 0
                alerted = False

                if self.stop_event.is_set():
                    break

                current = state.get_state()
                state.update(round=current["round"] + 1)
                if current["success"]:
                    self._alert_success()
                    break

                if active_mode == "Only_Submit":
                    self.continue_event.clear()
                    state.update(status="waiting")
                    state.push_log("info", "已完成一轮，等待点击「继续下一轮」")
                    self.continue_event.wait()
                    if self.stop_event.is_set():
                        break
                elif self._sleep(loop_interval):
                    break
        except Exception as exc:
            state.push_log("error", f"运行异常，已停止：{type(exc).__name__}: {exc}")
            state.update(status="error")
            return

        if state.get_state()["success"]:
            state.update(status="success")
        else:
            state.update(status="idle")
            if not self.stop_event.is_set():
                state.push_log("info", "已结束")


# =============================================================================
# 主窗口
# =============================================================================
class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("DHU 抢课助手")
        self.worker: Worker | None = None
        self.session: dict = {}
        self._offer_cache: dict = {}
        self._offer_lock = threading.Lock()
        self._detail_cache: dict = {}
        self._agent_request = ""
        self._agent_previous: dict | None = None
        self._agent_previous_plan: list = []
        self._plan: dict | None = None
        self._plan_dialog: PlanDialog | None = None
        self._agent_running = False

        self.config_page = ConfigPage()
        self.course_page = CoursePage()
        self.grab_page = GrabPage()

        self.tabs = QTabWidget()
        self.tabs.addTab(self.config_page, "配置")
        self.tabs.addTab(self.course_page, "选课")
        self.tabs.addTab(self.grab_page, "抢课")

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        bar = QWidget()
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(18, 10, 18, 12)
        bar_layout.setSpacing(10)
        self.dirty_label = _hint("")
        bar_layout.addWidget(self.dirty_label)
        bar_layout.addStretch(1)

        self.save_btn = QPushButton("保存配置")
        self.run_btn = QPushButton("开始运行")
        self.run_btn.setStyleSheet(PRIMARY_BUTTON_QSS)
        self.relogin_btn = QPushButton("重新登录")
        for btn, width in ((self.save_btn, 120), (self.relogin_btn, 120), (self.run_btn, 160)):
            btn.setMinimumHeight(38)
            btn.setMinimumWidth(width)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            bar_layout.addWidget(btn)
        self.save_btn.clicked.connect(self._save)
        self.relogin_btn.clicked.connect(self._relogin)
        self.run_btn.clicked.connect(self._start_run)
        root.addWidget(bar)
        self.bar = bar

        for page in (self.config_page, self.grab_page):
            page.dirty_changed.connect(self._on_dirty_changed)
        self.course_page.refresh_requested.connect(self._refresh_courses)
        self.course_page.timetable_requested.connect(self._show_timetable)
        self.course_page.pending_requested.connect(self._show_pending)
        self.course_page.agent_requested.connect(self._start_agent)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.grab_page.start_requested.connect(self._start_grab)
        self.grab_page.stop_requested.connect(self._stop)
        self.grab_page.continue_requested.connect(self._continue)
        self.grab_page.save_requested.connect(self._save)

        self.statusBar().showMessage(f"配置文件：{CONFIG_PATH}")

        self._load_from_disk()

        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        self.resize(1180, 800)
        self.setMinimumSize(1040, 720)
        self._on_tab_changed(0)
        self._tick()

    # ---------------- 配置读写 ----------------
    def _load_from_disk(self) -> None:
        data = {}
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        self.config_page.load(data)
        self.grab_page.load(data)
        self._on_dirty_changed(False)

    def _to_config_dict(self) -> dict:
        cfg = self.config_page.values()
        grab = self.grab_page.values()
        # 保持与历史 config.json 完全一致的键顺序
        return {
            "username": cfg["username"],
            "password": cfg["password"],
            "term_id": cfg["term_id"],
            "campus": cfg["campus"],
            "active_mode": grab["active_mode"],
            "loop_interval": grab["loop_interval"],
            "proxy": cfg["proxy"],
            "tasks": grab["tasks"],
            "llm": cfg.get("llm") or {},
            "notify": cfg.get("notify") or {},
        }

    def _save(self) -> bool:
        try:
            data = self._to_config_dict()
        except ValueError:
            QMessageBox.critical(self, "输入错误", "轮询间隔必须是数字，端口必须是整数。")
            return False
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return False
        self.config_page._clear_dirty()
        self.grab_page._clear_dirty()
        self._on_dirty_changed(False)
        self.statusBar().showMessage(f"已保存到 {CONFIG_PATH}", 4000)
        return True

    def _is_dirty(self) -> bool:
        return self.config_page.is_dirty() or self.grab_page.is_dirty()

    def _on_dirty_changed(self, _dirty: bool) -> None:
        dirty = self._is_dirty()
        self.dirty_label.setText("● 配置已修改，未保存" if dirty else "")
        _set_color(self.dirty_label, STATUS_COLORS["running"] if dirty else None)

    def _confirm_save_if_dirty(self) -> bool:
        if not self._is_dirty():
            return True
        answer = QMessageBox.question(
            self, "配置已修改",
            "配置有未保存的修改。是否先保存再继续？",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Save and not self._save():
            return False
        self._load_from_disk()
        return True

    # ---------------- 标签切换 ----------------
    def _on_tab_changed(self, _index: int) -> None:
        """「保存配置 / 开始运行」只在「配置」页显示。"""
        self.bar.setVisible(self.tabs.currentWidget() is self.config_page)

    def _show_timetable(self) -> None:
        selected = state.get_state().get("selected") or {}
        if not selected.get("courses"):
            QMessageBox.information(self, "提示", "还没有已选课程数据，请先点「开始运行」获取。")
            return
        TimetableDialog(self, selected, self.config_page.campus_value()).exec()

    def _show_pending(self) -> None:
        snap = state.get_state()
        pending = snap.get("pending") or {}
        if not pending.get("groups"):
            QMessageBox.information(self, "提示", "还没有应读未读课程数据，请先点「开始运行」获取。")
            return
        selected = snap.get("selected") or {}
        codes = {str(c.get("code")) for c in (selected.get("courses") or [])}
        dlg = PendingCoursesDialog(self, pending, codes,
                                   fetcher=self._fetch_course_classes,
                                   submitter=self._submit_class,
                                   offer_cache=self._offer_cache,
                                   offer_lock=self._offer_lock,
                                   campus=self.config_page.campus_value(),
                                   grab_adder=self._add_grab_task,
                                   selected=selected)
        dlg.exec()
        if dlg.selection_changed:
            QTimer.singleShot(0, self._refresh_courses)

    def _clear_offer_cache(self) -> None:
        with self._offer_lock:
            self._offer_cache.clear()
            self._detail_cache.clear()

    def _fetch_course_classes(self, course_code: str, term_id: int) -> list:
        """双击课程 / 后台预检时调用：取该课程本学期的所有教学班与时间。"""
        key = (int(term_id), str(course_code))
        with self._offer_lock:
            cached = self._offer_cache.get(key)
        if cached is not None:
            return list(cached)

        headers = self.session.get("public") or self.session.get("query")
        if not headers:
            raise RuntimeError("尚未登录，请先点「开始运行」获取数据。")
        data = api.fetch_course_classes(course_code, term_id, headers)
        if isinstance(data, dict) and data.get("success") is False:
            msg = data.get("msg") or data.get("message") or "接口返回失败"
            raise RuntimeError(str(msg))
        classes = p.parse_course_classes(data)
        with self._offer_lock:
            self._offer_cache[key] = classes
        return list(classes)

    def _submit_class(self, class_no: str) -> dict:
        """双击教学班时调用：发送选课请求（scSubmit）。"""
        headers = self.session.get("submit")
        if not headers:
            raise RuntimeError("尚未登录，请先点「开始运行」获取数据。")
        return api.submit(f"cttId={class_no}&needMaterial=false", headers)

    def _add_grab_task(self, task: dict) -> tuple[bool, str]:
        """把一条抢课任务加入「抢课」页并保存（抢课线程从磁盘读任务）。"""
        mode = str(task.get("mode") or "")
        key = (mode, task.get("main_id"), tuple(task.get("target_ids") or []))
        existing = {(t.get("mode"), t.get("main_id"), tuple(t.get("target_ids") or []))
                    for t in self.grab_page.tasks}
        if key in existing:
            return False, "该任务已存在，未重复添加。"
        self.grab_page.tasks.append(task)
        self.grab_page._refresh_table()
        self.grab_page._mark_dirty()
        saved = self._save()

        lines = [f"已加入抢课任务：{MODE_LABELS.get(mode, mode)}",
                 f"课程 {task.get('main_id', '')}　"
                 f"教学班 {', '.join(task.get('target_ids') or [])}"]
        current = self.grab_page._current_mode()
        if current != mode:
            lines.append(f"当前激活模式是 {MODE_LABELS.get(current, current)}，"
                         f"需切到 {MODE_LABELS.get(mode, mode)} 才会执行该任务。")
        if mode == "FQTDLS":
            lines.append("调课模式还需在「抢课」页编辑该任务，补全退课班号与回滚ID。")
        if not saved:
            lines.append("配置保存失败，请到「抢课」页手动保存。")
        return True, "\n".join(lines)

    # ---------------- 选课 Agent ----------------
    def _fetch_course_detail(self, course_code: str) -> dict:
        """按课程代码现场抓取本学期开课明细（任意课程，不限应读未读）。"""
        code = str(course_code)
        with self._offer_lock:
            cached = self._detail_cache.get(code)
        if cached is not None:
            return cached
        headers = self.session.get("query") or self.session.get("submit")
        if not headers:
            raise RuntimeError("尚未登录，请先点「开始运行」获取数据。")
        data = api.fetch_course_detail(code, headers)
        if isinstance(data, dict) and data.get("success") is False:
            msg = data.get("msg") or data.get("message") or "接口返回失败"
            raise RuntimeError(str(msg))
        detail = p.parse_course_detail(data)
        if not detail.get("sections"):
            raise RuntimeError("本学期不开课或查询不到该课程")
        with self._offer_lock:
            self._detail_cache[code] = detail
        return detail

    def _catalog(self) -> tuple[list, list, set, set]:
        """应读未读目录 + 已选课程代码 + 已选课程占用的时间格。"""
        snap = state.get_state()
        pending = snap.get("pending") or {}
        selected = snap.get("selected") or {}
        catalog, seen = [], set()
        for group in pending.get("groups") or []:
            for course in group.get("courses") or []:
                code = str(course.get("code") or "")
                if not code or code in seen:
                    continue
                seen.add(code)
                catalog.append(dict(course, category=group.get("category", "")))
        selected_courses = selected.get("courses") or []
        codes = {str(c.get("code")) for c in selected_courses}
        codes |= {str(c) for c in pending.get("previous_codes") or []}
        occupied = agent.occupied_from_selected(selected_courses)
        return catalog, pending.get("groups") or [], codes, occupied

    def _start_agent(self, request: str, feedback: str = "") -> None:
        if self._agent_running:
            return
        if self._busy():
            QMessageBox.information(self, "提示", "抢课/抓取正在运行，请先停止。")
            return
        if not self.session.get("query"):
            QMessageBox.information(self, "提示", "请先点「开始运行」完成登录。")
            return
        llm_cfg = self.config_page.llm_values()
        if not all((llm_cfg["base_url"], llm_cfg["api_key"], llm_cfg["model"])):
            QMessageBox.information(
                self, "提示", "请先在「配置」页填好 LLM 的 baseURL / API Key / 模型。")
            return
        snap = state.get_state()
        if not (snap.get("pending") or {}).get("groups"):
            QMessageBox.information(
                self, "提示", "还没有应读未读课程数据，请先点「开始运行」获取。")
            return

        catalog, groups, selected_codes, occupied = self._catalog()
        if not feedback:
            if request != self._agent_request:
                self._agent_previous = None
                self._agent_previous_plan = []
            self._agent_request = request

        dialog = self._ensure_plan_dialog()
        dialog.begin(feedback or request)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

        self._agent_running = True
        self.course_page.set_agent_running(True, "分析中…")
        runner = AgentRunner(llm_cfg, self._agent_request,
                             self._agent_previous, feedback,
                             self._fetch_course_detail, catalog, groups,
                             selected_codes, occupied,
                             self.config_page.campus_value(),
                             self._agent_previous_plan)
        runner.finished.connect(self._on_agent_done)
        threading.Thread(target=runner.run, daemon=True).start()

    def _on_agent_done(self, plan: dict) -> None:
        self._agent_running = False
        self.course_page.set_agent_running(False, "已就绪")
        dialog = self._ensure_plan_dialog()
        dialog.set_busy(False)

        if plan.get("ok"):
            self._plan = plan
            self._agent_previous = plan.get("constraints")
            courses = plan.get("courses") or []
            previous = list(self._agent_previous_plan or [])
            prev_codes = {str(c.get("code")) for c in previous}
            now_codes = {str(c.get("code")) for c in courses}
            summary = (f"方案：{len(courses)} 门 / "
                       f"{plan.get('credits', 0)} 学分")
            gap = next((line for line in str(plan.get("explanation") or "").splitlines()
                        if line.startswith("未达成：")), "")
            if gap:
                summary += "；" + gap
            added = [c.get("name") or c.get("code") for c in courses
                     if str(c.get("code")) not in prev_codes]
            removed = [c.get("name") or c.get("code") for c in previous
                       if str(c.get("code")) not in now_codes]
            if added:
                summary += "；新增 " + "、".join(added)
            if removed:
                summary += "；去掉 " + "、".join(removed)
            self._agent_previous_plan = [
                {"code": c.get("code"), "name": c.get("name"),
                 "credit": c.get("credit")} for c in courses]
            dialog.add_message("agent", summary)
        else:
            self._plan = None
            if plan.get("constraints"):
                self._agent_previous = plan["constraints"]
            message = plan.get("message") or plan.get("error") or "未生成方案"
            dialog.add_message("agent", message)
        self._show_plan_dialog(plan)

    def _ensure_plan_dialog(self) -> PlanDialog:
        if self._plan_dialog is None:
            dialog = PlanDialog(self, {"ok": False, "message": ""},
                                self._selected_courses(),
                                self.config_page.campus_value())
            dialog.revise_requested.connect(self._on_plan_revise)
            dialog.confirm_requested.connect(self._on_plan_confirm)
            dialog.finished.connect(self._on_plan_dialog_closed)
            self._plan_dialog = dialog
        return self._plan_dialog

    def _show_plan_dialog(self, plan: dict) -> None:
        dialog = self._ensure_plan_dialog()
        dialog.set_plan(plan)
        if not dialog.isVisible():
            dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _on_plan_dialog_closed(self, _result: int) -> None:
        self._plan_dialog = None

    def _selected_courses(self) -> list:
        return list((state.get_state().get("selected") or {}).get("courses") or [])

    def _on_plan_revise(self, feedback: str) -> None:
        self._start_agent(self._agent_request, feedback)

    def _on_plan_confirm(self, plan: dict) -> None:
        if self._agent_running or self._busy():
            return
        courses = plan.get("courses") or []
        if not courses:
            return
        if not self.session.get("submit"):
            QMessageBox.information(self, "提示", "请先点「开始运行」完成登录。")
            return
        answer = QMessageBox.question(
            self, "确认选课",
            f"将提交 {len(courses)} 门课程的选课请求，确定吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        dialog = self._plan_dialog
        if dialog is not None:
            dialog.add_message("user", "确认方案")
            dialog.add_message("agent", "正在提交选课…")
            dialog.set_busy(True)
        runner = EnrollRunner(plan, self._submit_class)
        runner.finished.connect(self._on_enroll_done)
        threading.Thread(target=runner.run, daemon=True).start()

    def _on_enroll_done(self, result: dict) -> None:
        dialog = self._plan_dialog
        if dialog is not None:
            dialog.set_busy(False)
            dialog.finish()

        ok = result.get("ok") or []
        failed = result.get("failed") or []
        full = result.get("full") or []

        added = 0
        saved_ok = True
        if full:
            existing = {(t.get("mode"), t.get("main_id"), tuple(t.get("target_ids") or []))
                        for t in self.grab_page.tasks}
            for item in full:
                task = {"mode": "FQTS", "main_id": item["code"],
                        "target_ids": [item["class_no"]],
                        "del_class_no": "", "del_raw_id": ""}
                key = (task["mode"], task["main_id"], tuple(task["target_ids"]))
                if key in existing:
                    continue
                self.grab_page.tasks.append(task)
                existing.add(key)
                added += 1
            if added:
                self.grab_page._set_mode("FQTS")
                self.grab_page._refresh_table()
                self.grab_page._mark_dirty()
                saved_ok = self._save()
                self.tabs.setCurrentWidget(self.grab_page)

        for item in ok:
            if dialog is not None:
                dialog.add_message("agent", f"选课成功：{item['name']}（{item['code']}）")
        for item in failed:
            if dialog is not None:
                dialog.add_message(
                    "agent", f"选课失败：{item['name']}（{item['code']}）— {item['reason']}")
        for item in full:
            if dialog is not None:
                dialog.add_message("agent", f"已满，加入抢课：{item['name']}（{item['code']}）")

        lines = [f"成功 {len(ok)} 门，失败 {len(failed)} 门，已满 {len(full)} 门"]
        if added:
            lines.append(f"已新增 {added} 个 FQTS 抢课任务"
                         + ("（已保存），请到「抢课」页点「开始抢课」。" if saved_ok
                            else "，但配置保存失败，请手动点「保存配置」。"))
        if failed:
            lines.append("失败详情：" + "；".join(
                f"{i['name']}（{i['reason']}）" for i in failed))
        if dialog is not None:
            dialog.add_message("agent", "；".join(lines))

    # ---------------- 状态刷新 ----------------
    def _tick(self) -> None:
        running = self.worker is not None and self.worker.is_alive()
        if self.worker is not None:
            if self.worker.session.get("query"):
                # 运行中也要同步会话，这样登录一旦成功，界面立刻能反映「已登录」
                self.session = dict(self.worker.session)
            elif not running:
                # 会话已失效（例如抓取失败后被清空），解锁以便重新登录
                self.session = {}

        snap = state.get_state()
        self.grab_page.refresh(snap)
        self.course_page.set_campus(self.config_page.campus_value())
        self.course_page.update_from_state(snap)
        llm_cfg = self.config_page.llm_values()
        self.course_page.set_agent_config(llm_cfg["base_url"], llm_cfg["api_key"], llm_cfg["model"])

        # 已登录：文案改为「已登录」并一直置灰（不允许重复登录）
        logged_in = bool(self.session.get("query"))
        self.run_btn.setText("已登录" if logged_in else "开始运行")
        self.run_btn.setEnabled(not running and not logged_in)
        self.relogin_btn.setEnabled(logged_in and not running)
        self.save_btn.setEnabled(not running)
        self.grab_page.start_btn.setEnabled(not running)
        self.grab_page.stop_btn.setEnabled(running)
        self.grab_page.continue_btn.setEnabled(running and snap.get("status") == "waiting")

        if running:
            phase = "获取课程中" if (self.worker and self.worker.phase == "fetch") else "抢课运行中"
            # 抓取阶段用户停留在「选课」页，看不到「抢课」页的日志，把最新一条显示到状态栏
            logs = snap.get("logs") or []
            latest = str(logs[-1].get("msg", "")) if logs else "正在登录…"
            self.statusBar().showMessage(f"{phase}… {latest}　｜　{CONFIG_PATH}")
        elif snap.get("status") == "blocked":
            self.statusBar().showMessage(f"已阻塞：{snap.get('notify', '')}")
        else:
            self.statusBar().showMessage(f"配置文件：{CONFIG_PATH}")

    # ---------------- 动作 ----------------
    def _busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _start_run(self) -> None:
        if self._busy() or not self._confirm_save_if_dirty():
            return
        self._clear_offer_cache()
        self.session = {}
        self.tabs.setCurrentWidget(self.course_page)
        self._launch("fetch")

    def _relogin(self) -> None:
        """丢弃当前登录会话，重新登录并刷新数据。"""
        if self._busy() or not self._confirm_save_if_dirty():
            return
        state.push_log("info", "重新登录：已丢弃旧会话")
        self._clear_offer_cache()
        self.session = {}
        self.tabs.setCurrentWidget(self.course_page)
        self._launch("fetch")

    def _refresh_courses(self) -> None:
        if self._busy():
            return
        if self._is_dirty() and not self._confirm_save_if_dirty():
            return
        self._clear_offer_cache()
        self._launch("fetch")

    def _start_grab(self) -> None:
        if self._busy() or not self._confirm_save_if_dirty():
            return
        self.grab_page.clear_logs()
        state.reset(active_mode=self.grab_page._current_mode())
        self.tabs.setCurrentWidget(self.grab_page)
        self._launch("grab")

    def _launch(self, phase: str) -> None:
        self.worker = Worker(phase, self.session)
        self.worker.start()
        self._tick()

    def _stop(self) -> None:
        if self._busy():
            state.push_log("warn", "收到停止请求，正在结束…")
            self.worker.request_stop()
        self._tick()

    def _continue(self) -> None:
        if self._busy():
            self.worker.request_continue()

    def closeEvent(self, event) -> None:
        if self._busy():
            answer = QMessageBox.question(
                self, "仍在运行",
                "任务仍在运行中，确定要退出吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.worker.request_stop()
        event.accept()


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("DHU 抢课助手")
    app.setWindowIcon(QIcon(resource_path("icon", "icon.png")))
    apply_theme(app)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
