"""发射器页底部操作栏：状态文本、总进度条与分体运行按钮。"""

import logging
from enum import IntEnum

from PySide6.QtCore import QDateTime, Qt, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QProgressBar, QWidget

from danmaku_sender.types.models.common import SendMode
from danmaku_sender.ui.framework.icons import SvgIcon
from danmaku_sender.ui.framework.split_button import SplitButton
from danmaku_sender.ui.framework.theme import Palette
from danmaku_sender.utils.time_utils import format_duration


class RunAction(IntEnum):
    """运行菜单中的候选动作，取值即菜单项的数据键。

    Attributes:
        SEND_AND_MONITOR: 发送并监视。
        SEND_ONLY: 仅发送。
        PAUSE: 暂停队列发送。
        RESUME: 继续队列发送。
        STOP: 终止队列发送。
    """

    SEND_AND_MONITOR = 0
    SEND_ONLY = 1
    PAUSE = 2
    RESUME = 3
    STOP = 4


_RUN_ACTION_OF: dict[SendMode, RunAction] = {
    SendMode.SEND_AND_MONITOR: RunAction.SEND_AND_MONITOR,
    SendMode.SEND_ONLY: RunAction.SEND_ONLY,
}


class SenderActionBar(QWidget):
    """发射器底部操作栏：展示发送状态、队列总进度及分体运行按钮。

    Attributes:
        startRequested (Signal): 请求启动队列发送。
        stopRequested (Signal): 请求终止队列发送。
        status_label (QLabel): 发送器状态文本标签。
        progress_bar (QProgressBar): 队列级总进度条。
    """

    startRequested = Signal()
    stopRequested = Signal()

    def __init__(self, default_mode: SendMode, parent: QWidget | None = None) -> None:
        """初始化底部操作栏。

        Args:
            default_mode (SendMode): 未运行时的默认发送模式。
            parent (QWidget | None): 父控件。
        """
        super().__init__(parent)
        self._logger = logging.getLogger(__name__)
        self._default_mode = default_mode
        self._palette: Palette | None = None
        self._running = False
        self._run_choice = self._run_default(False)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.status_label = QLabel("发送器：待命")

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)

        self._run_button = SplitButton()
        self._run_button.clicked.connect(self._on_run_primary)
        self._run_menu = QMenu(self._run_button)
        self._run_button.setMenu(self._run_menu)
        self._build_run_menu()
        self._sync_run_button(False)

        layout.addWidget(self.status_label)
        layout.addWidget(self.progress_bar, stretch=1)
        layout.addWidget(self._run_button)

    def set_default_mode(self, mode: SendMode) -> None:
        """更新未运行时的默认发送模式。

        Args:
            mode (SendMode): 默认发送模式。
        """
        self._default_mode = mode
        if not self._running:
            self._sync_run_button(False)

    def set_running(self, running: bool) -> None:
        """按队列运行状态切换分体按钮与进度条显示。

        Args:
            running (bool): 队列是否正在运行。
        """
        self._running = running
        self._sync_run_button(running)
        if running:
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat("%p%")

    def update_progress(
        self,
        current_task: int,
        total_tasks: int,
        eta: float,
        done_dm: int,
        total_dm: int,
    ) -> None:
        """更新底部总进度条（队列进度、弹幕总数及预计剩余时间）。

        Args:
            current_task (int): 当前正在发送的任务序号（1-based）。
            total_tasks (int): 本轮队列任务总数。
            eta (float): 预计剩余耗时（秒）。
            done_dm (int): 全队列已处理的弹幕数。
            total_dm (int): 本轮可发送弹幕总数。
        """
        pct = int((done_dm / total_dm) * 100) if total_dm > 0 else 0
        if total_dm > 0:
            self.progress_bar.setValue(pct)

        base = f"[队列 {current_task}/{total_tasks}] [弹幕 {done_dm}/{total_dm}] {pct}%"
        if eta > 0:
            duration = format_duration(eta)
            finish_time = QDateTime.currentDateTime().addSecs(int(eta)).toString("HH:mm:ss")
            self.progress_bar.setFormat(f"{base} (剩余 {duration} | 预计 {finish_time} 结束)")
        else:
            self.progress_bar.setFormat(base)

        self.progress_bar.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def apply_theme(self, palette: Palette) -> None:
        """主题切换后按当前调色板重设强调色。

        Args:
            palette (Palette): 当前生效的调色板。
        """
        self._palette = palette
        self._sync_run_button(self._running)

    def _build_run_menu(self) -> None:
        """装配运行菜单。

        各菜单项均为候选动作：点选仅更新主半边状态，实际执行由主半边触发。
        """
        self._run_group = QActionGroup(self._run_menu)
        self._run_group.setExclusive(True)
        self._run_choices: dict[QAction, RunAction] = {}
        self._add_run_choices(*RunAction)

        # 暂停与继续尚未启用
        for action, value in self._run_choices.items():
            if value in (RunAction.PAUSE, RunAction.RESUME):
                action.setEnabled(False)

        self._run_button.setCandidateTexts(
            [self._run_meta(value)[1] for value in RunAction]
        )
        self._run_group.triggered.connect(self._on_pick_run_action)

    def _add_run_choices(self, *values: RunAction) -> None:
        """向运行菜单注册候选动作。

        Args:
            *values (RunAction): 待注册的动作。
        """
        for value in values:
            menu_label, _, _ = self._run_meta(value)
            action = self._run_menu.addAction(menu_label)
            action.setCheckable(True)
            self._run_group.addAction(action)
            self._run_choices[action] = value

    @staticmethod
    def _run_meta(value: RunAction) -> tuple[str, str, QIcon]:
        """返回候选动作的菜单文案、主半边文案与图标。

        Args:
            value (RunAction): 候选动作。

        Returns:
            tuple[str, str, QIcon]: 菜单文案、主半边文案与图标。
        """
        match value:
            case RunAction.SEND_AND_MONITOR:
                return "发送并监视", "发送并监视", SvgIcon.START
            case RunAction.SEND_ONLY:
                return "开始发送", "开始发送", SvgIcon.START
            case RunAction.PAUSE:
                return "暂停发送", "暂停发送", SvgIcon.PAUSE
            case RunAction.RESUME:
                return "继续发送", "继续发送", SvgIcon.START
            case _:
                return "终止发送", "终止发送", SvgIcon.STOP

    @Slot(object)
    def _on_pick_run_action(self, action: QAction) -> None:
        """将选定的动作同步至主半边，但不立即执行。

        Args:
            action (QAction): 被点选的菜单项。
        """
        self._run_choice = self._run_choices[action]
        self._sync_run_button(self._running)

    @Slot()
    def _on_run_primary(self) -> None:
        """执行主半边当前选定的动作。"""
        match self._run_choice:
            case RunAction.SEND_AND_MONITOR | RunAction.SEND_ONLY:
                self.startRequested.emit()
            case RunAction.STOP:
                self.stopRequested.emit()
            case _:
                self._logger.warning("该动作尚未上线，已忽略。")

    def _sync_run_button(self, running: bool) -> None:
        """按运行状态更新主半边文案、图标及菜单可见项。

        选定的动作仅在当前状态下仍合法时保留，否则回落至该状态的默认动作。

        Args:
            running (bool): 队列是否正在运行。
        """
        valid = self._run_valid(running)
        if self._run_choice not in valid:
            self._run_choice = self._run_default(running)

        _, label, icon = self._run_meta(self._run_choice)
        self._run_button.setText(label)
        self._run_button.setIcon(icon)
        if self._palette is not None:
            self._run_button.setAccent(self._run_accent(self._palette, self._run_choice))

        for action, value in self._run_choices.items():
            action.setVisible(value in valid)
            action.setChecked(value is self._run_choice)

    def _run_default(self, running: bool) -> RunAction:
        """返回当前状态下的默认动作。

        Args:
            running (bool): 队列是否正在运行。

        Returns:
            RunAction: 该状态的默认动作；未运行时取设置页记住的发送模式。
        """
        if running:
            return RunAction.STOP
        return _RUN_ACTION_OF[self._default_mode]

    @staticmethod
    def _run_valid(running: bool) -> tuple[RunAction, ...]:
        """返回当前状态下合法的候选动作，首个为默认动作。

        Args:
            running (bool): 队列是否正在运行。

        Returns:
            tuple[RunAction, ...]: 合法动作，按菜单顺序排列。
        """
        if running:
            return (RunAction.PAUSE, RunAction.STOP)
        return (RunAction.SEND_AND_MONITOR, RunAction.SEND_ONLY)

    @staticmethod
    def _run_accent(palette: Palette, value: RunAction) -> QColor:
        """返回候选动作对应的强调色。

        Args:
            palette (Palette): 当前生效的调色板。
            value (RunAction): 候选动作。

        Returns:
            QColor: 启动用成功色、暂停与继续用警示色、终止用危险色。
        """
        match value:
            case RunAction.PAUSE | RunAction.RESUME:
                return QColor(palette.SystemFillColorCaution)
            case RunAction.STOP:
                return QColor(palette.SystemFillColorAttention)
            case _:
                return QColor(palette.SystemFillColorSuccess)
