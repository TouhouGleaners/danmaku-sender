import logging
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from PySide6.QtCore import Signal, Slot
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QGroupBox,
    QMessageBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from danmaku_sender.config import Settings
from danmaku_sender.controller.sender import SenderController
from danmaku_sender.infra.persistence.history_manager import HistoryManager
from danmaku_sender.infra.persistence.queue_store import QueueStore
from danmaku_sender.infra.platform import send_windows_notification
from danmaku_sender.service.danmaku_xml import DanmakuXml
from danmaku_sender.service.sender import SendingContext
from danmaku_sender.state import AppState
from danmaku_sender.types.exceptions.exceptions import QueueStorageError
from danmaku_sender.types.models.common import (
    RelativePosition,
    StartReadiness,
    UnsentDanmakusRecord,
)
from danmaku_sender.types.models.queue import Task, TaskConfig, TaskStatus
from danmaku_sender.ui.framework.notification import Notification
from danmaku_sender.ui.framework.theme import Palette
from danmaku_sender.ui.views.editor import EditorDialog
from danmaku_sender.utils.string_utils import safe_filename

from .components.action_bar import SenderActionBar
from .components.dialogs.task_builder import TaskBuilderDialog
from .components.dialogs.task_detail import TaskDetailDialog
from .components.queue_panel import QueuePanel


@dataclass
class TaskUnsent:
    """单个任务的未发送成功弹幕集合，用于导出 XML。

    Attributes:
        label (str): 导出文件名的主体标签。
        records (list[UnsentDanmakusRecord]): 未发送弹幕记录列表。
    """

    label: str
    records: list[UnsentDanmakusRecord]


@dataclass
class QueueProgress:
    """队列级进度快照。

    Attributes:
        current_task (int): 当前正在发送的任务序号（1-based）。
        total_tasks (int): 本轮队列任务总数。
        total_danmakus (int): 本轮可发送弹幕总数。
        eta (float): 预计剩余耗时（秒）。
    """

    current_task: int = 0
    total_tasks: int = 0
    total_danmakus: int = 0
    eta: float = 0.0


class SenderPage(QWidget):
    """弹幕发射器页面，负责任务队列编排、日志输出与运行状态同步。

    Attributes:
        progressUpdated (Signal): 队列进度更新信号，信号参数为 ``(attempted, total, eta_sec)``。
        sendStarted (Signal): 队列发送启动信号。
        sendCompleted (Signal): 队列全部任务自然完成信号。
        sendAborted (Signal): 队列中途停止或因致命错误中止信号。
    """

    progressUpdated = Signal(int, int, float)
    sendStarted = Signal()      # 启动成功
    sendCompleted = Signal()    # 跑完全部任务
    sendAborted = Signal()      # 中途止住：人工终止或致命中断

    def __init__(
        self,
        state: AppState,
        settings: Settings,
        history_manager: HistoryManager,
        queue_store: QueueStore,
    ) -> None:
        """初始化发射器页。

        Args:
            state (AppState): 状态树聚合根。
            settings (Settings): 配置容器。
            history_manager (HistoryManager): 本地账本。
            queue_store (QueueStore): 队列存储。
        """
        super().__init__()
        self.state = state
        self.settings = settings
        self.logger = logging.getLogger(__name__)
        self.sender_controller = SenderController(state, settings, history_manager, queue_store, self)

        self._queue_progress = QueueProgress()

        self._unsent_by_task: dict[str, TaskUnsent] = {}  # 本轮队列各任务的未发送成功弹幕（key = task_id）

        self._create_ui()
        self._connect_signals()

    def _create_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(10, 10, 10, 10)

        # --- 队列区 ---
        self._queue_panel = QueuePanel(
            is_active=lambda: self.state.workspace.sender_is_active,
            has_unsent=lambda task_id: task_id in self._unsent_by_task,
            parent=self,
        )
        self._refresh_table()
        main_layout.addWidget(self._queue_panel)

        # --- 日志区 ---
        log_group = QGroupBox("运行日志")
        log_layout = QVBoxLayout(log_group)
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        log_layout.addWidget(self.log_output)
        main_layout.addWidget(log_group, stretch=1)

        # --- 操作区 ---
        self._action_bar = SenderActionBar(self.settings.sender_config.mode, self)
        main_layout.addWidget(self._action_bar)

    def _connect_signals(self) -> None:
        # 队列面板
        self._queue_panel.addRequested.connect(self.new_task)
        self._queue_panel.deleteTasksRequested.connect(self._delete_tasks)
        self._queue_panel.resetQueueRequested.connect(self._reset_queue)
        self._queue_panel.clearAllRequested.connect(self._clear_all_tasks)
        self._queue_panel.exportAllUnsentRequested.connect(self._export_all_unsent)
        self._queue_panel.taskDetailRequested.connect(self._show_task_detail)
        self._queue_panel.editDanmakusRequested.connect(self._edit_danmakus)
        self._queue_panel.moveTaskRequested.connect(self._move_task)
        self._queue_panel.insertTaskRequested.connect(self.new_task)
        self._queue_panel.resetProgressRequested.connect(self._reset_progress)
        self._queue_panel.exportSingleUnsentRequested.connect(self._export_single_unsent)
        self._queue_panel.removeTaskRequested.connect(self._remove_task)
        self._queue_panel.reorderRequested.connect(self._on_queue_reorder)
        self._queue_panel.filesDroppedOnRow.connect(self._on_files_dropped_on_row)
        self._queue_panel.filesDroppedOnEmpty.connect(self._create_tasks_from_files)

        # 底部操作栏
        self._action_bar.startRequested.connect(self.start_queue)
        self._action_bar.stopRequested.connect(self._stop_queue)

        # SenderController (队列)
        self.sender_controller.queueStarted.connect(self._on_queue_started)
        self.sender_controller.queueTaskStarted.connect(self._on_queue_task_started)
        self.sender_controller.queueTaskCompleted.connect(self._on_queue_task_completed)
        self.sender_controller.queueTaskFailed.connect(self._on_queue_task_failed)
        self.sender_controller.queueCompleted.connect(self._on_queue_completed)
        self.sender_controller.queueAborted.connect(self._on_queue_aborted)
        self.sender_controller.queueReady.connect(lambda: self._update_queue_ui(running=False))

        self.sender_controller.queueProgressUpdated.connect(self._on_queue_progress)
        # 任务进度由 Controller 落账 QueueState，页面只听 taskProgressChanged

        # QueueState
        self.state.workspace.queue_state.tasksChanged.connect(self._on_queue_changed)
        self.state.workspace.queue_state.taskDataChanged.connect(self._on_queue_task_updated)
        self.state.workspace.queue_state.taskProgressChanged.connect(self._on_queue_task_progress)
        self.state.workspace.queue_state.taskStatusChanged.connect(self._on_queue_task_status_changed)

    def apply_theme(self, palette: Palette) -> None:
        """主题切换后同步操作栏强调色。

        Args:
            palette (Palette): 当前生效的调色板。
        """
        self._action_bar.apply_theme(palette)

    @Slot(str)
    def append_log(self, message: str) -> None:
        """向运行日志面板追加一条消息并滚动至末尾。

        Args:
            message (str): 格式化后的日志文本。
        """
        self.log_output.append(message)
        self.log_output.moveCursor(QTextCursor.MoveOperation.End)

    # region 队列任务操作

    @Slot(object)
    def _show_task_detail(self, task: Task) -> None:
        """打开弹窗查看或编辑任务详情与发送配置。

        Args:
            task (Task): 目标任务。
        """
        dialog = TaskDetailDialog(task, self.state, self.settings, self.state.workspace.sender_is_active, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if self.state.workspace.sender_is_active:
                self.logger.warning("发送进行中，已忽略任务详情编辑结果。")
                return
            # 通过 Controller 应用编辑结果（自动发射 taskDataChanged）
            try:
                self.sender_controller.apply_edit(task.task_id, dialog.editing)
                self.logger.info(f"已更新任务: {task.display_string}")
            except QueueStorageError:
                self._notify_store_failure()

    @Slot(object)
    def _edit_danmakus(self, task: Task) -> None:
        """打开弹幕编辑器弹窗修改指定任务的弹幕数据。

        Args:
            task (Task): 目标任务。
        """
        dialog = EditorDialog(task, self.sender_controller, self.settings, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            # 编辑器内部已通过 assign_danmakus 通知 QueueState，表格自动刷新
            self.logger.info(f"已编辑弹幕: {task.display_string} ({task.total} 条)")

    @Slot(str, object)
    def _move_task(self, task_id: str, toward: RelativePosition) -> None:
        """上下移动指定任务。

        Args:
            task_id (str): 待移动的任务标识。
            toward (RelativePosition): 移动方向，ABOVE 为上移，BELOW 为下移。
        """
        try:
            self.sender_controller.move_task(task_id, toward)
        except QueueStorageError:
            self._notify_store_failure()

    @Slot(str)
    def _reset_progress(self, task_id: str) -> None:
        """清零指定任务的发送进度游标，下次启动时从头发送。

        Args:
            task_id (str): 任务标识。
        """
        try:
            self.sender_controller.reset_progress(task_id)
            self.logger.info("已重置进度，该任务下次从第 1 条开始发")
        except QueueStorageError:
            self._notify_store_failure()

    @Slot(str)
    def _remove_task(self, task_id: str) -> None:
        """从队列中移除指定任务。

        Args:
            task_id (str): 任务标识。
        """
        try:
            self.sender_controller.remove_task(task_id)
        except QueueStorageError:
            self._notify_store_failure()

    @Slot(list)
    def _delete_tasks(self, task_ids: list[str]) -> None:
        """批量移除选中的任务（发送中的任务除外）。

        Args:
            task_ids (list[str]): 待移除的任务标识列表。
        """
        if self.state.workspace.sender_is_active:
            return
        for task_id in task_ids:
            self._remove_task(task_id)

    @Slot()
    def _clear_all_tasks(self) -> None:
        """清空队列中的全部任务（需二次确认，不可撤销）。"""
        if self.state.workspace.sender_is_active:
            return

        total = len(self.state.workspace.queue_state.tasks)
        if total == 0:
            return

        reply = QMessageBox.question(
            self,
            "清空队列",
            f"确定清空队列中的所有任务(共 {total} 个)？此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.sender_controller.clear_all()
            except QueueStorageError:
                self._notify_store_failure()

    @Slot()
    def _reset_queue(self) -> None:
        """重置队列：移除已完成任务，并将失败任务转为待发。"""
        if self.state.workspace.sender_is_active:
            return

        counts = self.state.workspace.queue_state.status_counts
        completed = counts.get(TaskStatus.COMPLETED, 0)
        failed = counts.get(TaskStatus.FAILED, 0)
        if completed == 0 and failed == 0:
            QMessageBox.information(self, "重置队列", "队列无需重置：没有已完成或失败的任务。")
            return

        lines = ["将执行以下变更："]
        if completed:
            lines.append(f"· 移除 {completed} 个已完成任务")
        if failed:
            lines.append(f"· {failed} 个失败任务转为待发（进度与错误信息清零）")

        # SKIPPED / UNCONFIGURED 不参与重置，缺配置得用户自己补
        needs_user = []
        if counts.get(TaskStatus.SKIPPED, 0):
            needs_user.append(f"{counts[TaskStatus.SKIPPED]} 个跳过任务")
        if counts.get(TaskStatus.UNCONFIGURED, 0):
            needs_user.append(f"{counts[TaskStatus.UNCONFIGURED]} 个未配置任务")
        if needs_user:
            lines += [
                "",
                "需要你处理：",
                f"· {'、'.join(needs_user)}保持原样——缺少配置，补完后才会转待发",
            ]
        lines += ["", "待发、暂停中的任务不受影响。"]

        reply = QMessageBox.question(
            self,
            "重置队列",
            "\n".join(lines),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.sender_controller.reset_queue()
                self.logger.info("队列已重置")
            except QueueStorageError:
                self._notify_store_failure()

    @Slot()
    @Slot(str, object)
    def new_task(
        self,
        ref_task_id: str | None = None,
        insert_position: RelativePosition | None = None,
    ) -> None:
        """打开新建任务对话框。

        Args:
            ref_task_id (str | None): 参考任务 ID。为 None 时，新任务追加到队尾。
            insert_position (RelativePosition | None): 新任务相对于参考任务的位置；仅在 ref_task_id 非 None 时生效。
        """
        TaskBuilderDialog(
            self.state,
            self.settings,
            self.sender_controller,
            ref_task_id=ref_task_id,
            insert_position=insert_position,
            parent=self,
        ).exec()

    # endregion
    # region 导出未发送成功

    def _prompt_export_unsent(self) -> None:
        """队列运行结束后，若存在未发送成功的弹幕，询问是否导出。"""
        if not self._unsent_by_task:
            return

        total = sum(len(unsent.records) for unsent in self._unsent_by_task.values())
        reply = QMessageBox.question(
            self,
            "导出未发送成功的弹幕",
            f"有 {total} 条未发送成功，分布在 {len(self._unsent_by_task)} 个任务。要导出吗？\n"
            f"每个任务导出一个 XML，可修改后重新导入。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._export_all_unsent()

    @Slot(str)
    def _export_single_unsent(self, task_id: str) -> None:
        """导出单个任务的未发送成功弹幕。

        Args:
            task_id (str): 任务标识。
        """
        unsent = self._unsent_by_task.get(task_id)
        if not unsent:
            return

        default_name = f"{safe_filename(unsent.label)}_Unsent.xml"
        path, _ = QFileDialog.getSaveFileName(
            self, "导出未发送成功的弹幕", default_name, "XML Files (*.xml)"
        )
        if not path:
            return

        self._write_unsent([(Path(path), unsent)])

    @Slot()
    def _export_all_unsent(self) -> None:
        """批量导出全部任务的未发送成功弹幕，每个任务输出一个 XML 文件。"""
        directory = QFileDialog.getExistingDirectory(self, "选择导出目录")
        if not directory:
            return

        base = Path(directory)
        jobs: list[tuple[Path, TaskUnsent]] = []
        used: set[str] = set()
        for unsent in self._unsent_by_task.values():
            name = f"{safe_filename(unsent.label)}_Unsent.xml"
            if name in used:
                name = f"{name[:-4]}_{len(used) + 1}.xml"
            used.add(name)
            jobs.append((base / name, unsent))
        self._write_unsent(jobs)

    def _write_unsent(self, jobs: list[tuple[Path, TaskUnsent]]) -> None:
        """提交未发送弹幕的异步 XML 导出任务。

        Args:
            jobs (list[tuple[Path, TaskUnsent]]): ``(目标文件路径, 未发送弹幕数据)`` 列表。
        """
        for path, unsent in jobs:
            self.sender_controller.export_unsent_xml(
                unsent.records,
                path,
                partial(self._on_exported, path, len(unsent.records)),
                partial(self._on_export_failed, path),
            )

    def _on_exported(self, path: Path, count: int, _result: object = None) -> None:
        """单个文件导出成功回调。

        Args:
            path (Path): 导出文件路径。
            count (int): 导出的弹幕条数。
            _result (object): 线程池任务占位返回值。
        """
        self.logger.info(f"已导出 {count} 条到 {path}")

    def _on_export_failed(self, path: Path, error: str) -> None:
        """单个文件导出失败回调。

        Args:
            path (Path): 目标文件路径。
            error (str): 错误说明。
        """
        self.logger.error(f"导出失败 {path}: {error}")
        QMessageBox.warning(self, "导出失败", f"{path.name}：{error}")

    @staticmethod
    def _unsent_label(task: Task) -> str:
        """生成导出文件名的主体部分：优先采用导入的 XML 文件名，其次使用视频标题。

        Args:
            task (Task): 任务实例。

        Returns:
            str: 导出文件名主体。
        """
        xml_path = task.pack.source_path
        return xml_path.stem if xml_path is not None else task.display_string

    # endregion
    # region 队列启动与停止

    @Slot()
    def start_queue(self) -> None:
        """启动队列发送。"""
        match self.sender_controller.queue_readiness:
            case StartReadiness.READY:
                pass
            case StartReadiness.ALREADY_RUNNING:
                return
            case StartReadiness.MISSING_CREDENTIALS:
                QMessageBox.warning(self, "凭证缺失", "请先登入账号。")
                return
            case StartReadiness.NO_RUNNABLE_TASKS:
                QMessageBox.information(self, "无法启动", "队列里没有可执行的任务。")
                return

        self._unsent_by_task.clear()
        self._queue_panel.set_export_unsent_enabled(False)
        self._queue_progress.total_danmakus = self.state.workspace.queue_state.sendable_danmaku_count
        self.sender_controller.start_queue()

    @Slot()
    def _stop_queue(self) -> None:
        """终止队列发送。"""
        if self.sender_controller.is_queue_running():
            self.sender_controller.stop_queue()
            self.logger.info("队列: 正在请求中止...")

    # endregion
    # region 拖放导入与排序

    @Slot(list)
    def _on_queue_reorder(self, task_ids: list[str]) -> None:
        """拖拽排序后按任务标识顺序同步队列状态。

        Args:
            task_ids (list[str]): 重排后的任务标识全排列。
        """
        try:
            self.sender_controller.reorder_tasks(task_ids)
        except QueueStorageError:
            self._notify_store_failure()
            self._refresh_table()

    @Slot(int, object, list)
    def _on_files_dropped_on_row(self, row: int, task: Task, xml_files: list[Path]) -> None:
        """处理拖放到指定任务行上的 XML 文件。

        单个文件直接替换该行任务的弹幕，多个文件从该行起顺序分配给后续可配置任务。

        Args:
            row (int): 命中的起始行号。
            task (Task): 命中的任务实例。
            xml_files (list[Path]): 拖入的 XML 文件路径列表。
        """
        if len(xml_files) == 1:
            problem = self._assign_file_to_task(task, xml_files[0])
            problems = [problem] if problem else []
        else:
            problems = self._assign_files_to_pending(xml_files, row)
        if problems:
            Notification.warning(title="导入失败", message="\n".join(problems))

    def _assign_files_to_pending(self, file_paths: list[Path], start_row: int = 0) -> list[str]:
        """将多个 XML 文件从指定行开始按顺序分配给可配置的任务。

        Args:
            file_paths (list[Path]): 待分配的 XML 文件路径列表。
            start_row (int): 起始搜索行号，默认从首行开始。

        Returns:
            list[str]: 分配失败的文件及其原因列表。
        """
        tasks = self.state.workspace.queue_state.tasks
        pending_from_start = [t for t in tasks[start_row:] if t.status.is_editable]
        problems: list[str] = []
        for i, file_path in enumerate(file_paths):
            if i >= len(pending_from_start):
                for surplus in file_paths[i:]:
                    problem = f"分配 {surplus} 失败：没有可配置的任务"
                    self.logger.warning(problem)
                    problems.append(problem)
                break
            problem = self._assign_file_to_task(pending_from_start[i], file_path)
            if problem:
                problems.append(problem)
        return problems

    @Slot(list)
    def _create_tasks_from_files(self, file_paths: list[Path]) -> int:
        """为每个 XML 文件创建一条未指定视频目标的任务。

        解析失败或不包含弹幕的文件跳过创建，并在右下角通知栏汇总原因。

        Args:
            file_paths (list[Path]): 待导入的 XML 文件路径列表。

        Returns:
            int: 成功创建并加入队列的任务数量。
        """
        config = self.settings.sender_config.pacing.to_task_config()
        created = 0
        problems: list[str] = []
        for file_path in file_paths:
            task, problem = self._load_danmaku_task(file_path, config)
            if task is None:
                if problem is not None:
                    problems.append(problem)
                continue
            try:
                self.sender_controller.add_task(task)
                created += 1
            except QueueStorageError as e:
                problem = f"导入 {file_path} 失败：{e}"
                self.logger.error(problem)
                problems.append(problem)

        if created:
            self.logger.info(f"已从 XML 创建 {created} 个任务，请补上视频目标后发送")
        if problems:
            Notification.warning(title="导入失败", message="\n".join(problems))
        return created

    def _assign_file_to_task(self, task: Task, file_path: Path) -> str | None:
        """将 XML 文件中的弹幕分配给指定任务。

        解析失败或文件无弹幕时保持原任务不变。

        Args:
            task (Task): 目标任务。
            file_path (Path): XML 文件路径。

        Returns:
            str | None: 失败原因；分配成功时返回 None。
        """
        config = self.settings.sender_config.pacing.to_task_config()
        loaded, problem = self._load_danmaku_task(file_path, config)
        if problem is not None or loaded is None:
            return problem

        try:
            self.sender_controller.assign_danmakus(
                task.task_id, list(loaded.danmakus), xml_path=file_path
            )
        except QueueStorageError as e:
            problem = f"导入 {file_path} 失败：{e}"
            self.logger.error(problem)
            return problem
        return None

    def _load_danmaku_task(
        self,
        file_path: Path,
        config: TaskConfig
    ) -> tuple[Task | None, str | None]:
        """从 XML 文件读取并构建任务实例。

        Args:
            file_path (Path): XML 文件路径。
            config (TaskConfig): 入队发送节奏参数。

        Returns:
            tuple[Task | None, str | None]: ``(任务实例, 错误原因)``；失败时前者为 None。
        """
        try:
            return DanmakuXml.load_task(file_path, config), None
        except Exception as e:
            problem = f"导入 {file_path} 失败：{e}"
            self.logger.error(problem)
            return None, problem

    # endregion
    # region 状态同步与控制器回调

    def _refresh_table(self) -> None:
        self._queue_panel.set_tasks(self.state.workspace.queue_state.tasks)

    def _notify_store_failure(self) -> None:
        """队列写入失败的统一提示：记异常并弹通知，本次操作不生效。"""
        self.logger.exception("队列写入失败，本次操作未生效")
        Notification.error(title="队列写入失败", message="本次操作未生效，详见运行日志")

    def _sync_task_row(self, task_id: str) -> None:
        """将最新的 Task 实例同步至表格对应行。

        Task 为不可变对象，状态或进度变更后须替换表格行内的对象引用再触发刷新。

        Args:
            task_id (str): 任务标识。
        """
        task = self.state.workspace.queue_state.get_task_by_id(task_id)
        if task is not None:
            self._queue_panel.update_task(task)

    @Slot()
    def _on_queue_changed(self) -> None:
        self._refresh_table()

    @Slot(str)
    def _on_queue_task_updated(self, task_id: str) -> None:
        """响应任务数据变更信号，刷新对应表格行。

        Args:
            task_id (str): 任务标识。
        """
        self._sync_task_row(task_id)

    @Slot(str, int, int)
    def _on_queue_task_progress(self, task_id: str, _attempted: int, _total: int) -> None:
        """响应任务进度变更信号，刷新对应表格行与底部进度条。

        Args:
            task_id (str): 任务标识。
            _attempted (int): 已处理的弹幕序号。
            _total (int): 该任务的弹幕总数。
        """
        self._sync_task_row(task_id)
        self._update_bottom_bar()

    @Slot(str, object)
    def _on_queue_task_status_changed(self, task_id: str, _status: TaskStatus) -> None:
        """响应任务状态变更信号，刷新对应表格行。

        Args:
            task_id (str): 任务标识。
            _status (TaskStatus): 更新后的任务状态。
        """
        self._sync_task_row(task_id)

    @Slot(str)
    def _on_queue_task_started(self, task_id: str) -> None:
        """响应任务开始执行信号并记录日志。

        Args:
            task_id (str): 任务标识。
        """
        task = self.state.workspace.queue_state.get_task_by_id(task_id)
        if task:
            self.logger.info(f"开始发送: {task.display_string}")

    @Slot(str, object)
    def _on_queue_task_completed(self, task_id: str, ctx: SendingContext) -> None:
        """响应单个任务完成信号，记录结果并登记未发送弹幕。

        Args:
            task_id (str): 任务标识。
            ctx (SendingContext): 本次发送执行上下文。
        """
        task = self._record_task_finish(task_id, ctx)
        if task is None:
            return
        self.logger.info(f"完成: {task.display_string} (成功 {ctx.success_count}/{ctx.total})")
        self._log_unsent(ctx)

    @Slot(str, str, object)
    def _on_queue_task_failed(self, task_id: str, error_msg: str, ctx: SendingContext) -> None:
        """响应单个任务失败信号，记录错误并登记未发送弹幕。

        Args:
            task_id (str): 任务标识。
            error_msg (str): 失败原因说明。
            ctx (SendingContext): 本次发送执行上下文。
        """
        task = self._record_task_finish(task_id, ctx)
        if task is None:
            return
        self.logger.error(f"失败: {task.display_string} - {error_msg}")
        self._log_unsent(ctx)

    def _log_unsent(self, ctx: SendingContext) -> None:
        """若本次执行存在未发送弹幕，在日志中提示可右键导出。

        Args:
            ctx (SendingContext): 本次发送执行上下文。
        """
        if ctx.unsent_records:
            self.logger.info(f"未发送成功 {len(ctx.unsent_records)} 条，右键任务可导出")

    def _record_task_finish(self, task_id: str, ctx: SendingContext) -> Task | None:
        """处理单任务结束的公共收尾：未入账警告提示与未发送弹幕登记。

        Args:
            task_id (str): 任务标识。
            ctx (SendingContext): 本次发送执行上下文。

        Returns:
            Task | None: 对应的任务实例；任务已被移除时返回 None。
        """
        if ctx.evidence_failures:
            Notification.warning(
                title=f"{len(ctx.evidence_failures)} 条弹幕已发出但未入账",
                message="再次执行本任务会重复发送这些弹幕，请在重置队列前先核对。",
            )

        task = self.state.workspace.queue_state.get_task_by_id(task_id)
        if task is None:
            return None

        if ctx.unsent_records:
            self._unsent_by_task[task_id] = TaskUnsent(
                label=self._unsent_label(task), records=list(ctx.unsent_records)
            )
            self._queue_panel.set_export_unsent_enabled(True)
        return task

    @Slot()
    def _on_queue_started(self) -> None:
        self._update_queue_ui(running=True)
        self.sendStarted.emit()

    @Slot()
    def _on_queue_completed(self) -> None:
        self._on_send_end()
        self.sendCompleted.emit()

    @Slot()
    def _on_queue_aborted(self) -> None:
        self._on_send_end()
        self.sendAborted.emit()

    def _on_send_end(self) -> None:
        """发送结束后的共用收尾：通知与未发送导出提示。"""
        self.logger.info("队列执行完毕。")
        self._send_queue_notification()
        self._prompt_export_unsent()
        # UI 解锁延迟到 queueReady 信号，避免竞态

    @Slot(int, int, float)
    def _on_queue_progress(self, current_idx: int, total: int, eta: float) -> None:
        """缓存队列级进度信息，供后续随任务进度一并刷新进度条。

        Args:
            current_idx (int): 当前任务的 0-based 索引。
            total (int): 本轮队列任务总数。
            eta (float): 预计剩余耗时（秒）。
        """
        self._queue_progress.current_task = current_idx + 1
        self._queue_progress.total_tasks = total
        self._queue_progress.eta = eta

    def _update_bottom_bar(self) -> None:
        """更新底部进度条（队列级 + 弹幕总数 + ETA）"""
        progress = self._queue_progress
        self._action_bar.update_progress(
            current_task=progress.current_task,
            total_tasks=progress.total_tasks,
            eta=progress.eta,
            done_dm=self.state.workspace.queue_state.processed_danmaku_count,
            total_dm=progress.total_danmakus,
        )

    def _send_queue_notification(self) -> None:
        queue_state = self.state.workspace.queue_state
        counts = queue_state.status_counts
        completed = counts.get(TaskStatus.COMPLETED, 0)
        failed = counts.get(TaskStatus.FAILED, 0)
        paused = counts.get(TaskStatus.PAUSED, 0)
        skipped = counts.get(TaskStatus.SKIPPED, 0)
        total = len(queue_state.tasks)
        summary = f"完成: {completed} / 失败: {failed} / 暂停: {paused} / 跳过: {skipped} / 总计: {total}"

        if paused > 0:
            send_windows_notification("弹幕队列已暂停", f"{summary}\n暂停的任务可重新启动继续发送。")
        elif skipped > 0:
            send_windows_notification("弹幕队列已中止", summary)
        elif failed > 0:
            send_windows_notification("弹幕队列发送完毕(有失败)", summary)
        else:
            send_windows_notification("弹幕队列发送完毕", summary)

    def _update_queue_ui(self, running: bool) -> None:
        """按队列运行状态切换界面按钮与操作栏状态。

        Args:
            running (bool): 队列是否正在运行。
        """
        self._queue_panel.set_running(running)
        self._action_bar.set_default_mode(self.settings.sender_config.mode)
        self._action_bar.set_running(running)

        if running:
            self.log_output.clear()

    # endregion
