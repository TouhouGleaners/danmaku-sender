"""发射器页队列面板：工具栏、任务表格、空状态引导、拖拽导入与右键菜单。"""

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, Qt, Signal, Slot
from PySide6.QtGui import QDropEvent, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QMenu,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from danmaku_sender.types.models.common import RelativePosition
from danmaku_sender.types.models.queue import Task, TaskStatus
from danmaku_sender.ui.framework.drag_drop import DropOverlay, xml_files_from_drop
from danmaku_sender.ui.framework.empty_state import EmptyStateHint
from danmaku_sender.ui.framework.icons import SvgIcon

from .queue_table import ProgressBarDelegate, QueueTableModel, QueueTableView


class QueuePanel(QGroupBox):
    """发送队列面板：管理任务表格交互、拖放导入、右键菜单及工具栏操作。

    Attributes:
        model (QueueTableModel): 队列表格数据模型。
        addRequested (Signal): 请求新建任务。
        deleteTasksRequested (Signal): 请求批量删除任务，信号参数为待删任务标识列表。
        resetQueueRequested (Signal): 请求重置队列。
        clearAllRequested (Signal): 请求清空队列。
        exportAllUnsentRequested (Signal): 请求导出全部任务的未发送弹幕。
        taskDetailRequested (Signal): 请求查看或编辑任务详情，信号参数为选中的 ``Task``。
        editDanmakusRequested (Signal): 请求编辑任务弹幕，信号参数为选中的 ``Task``。
        moveTaskRequested (Signal): 请求上下移动任务，信号参数为 ``(task_id, RelativePosition)``。
        insertTaskRequested (Signal): 请求在参考任务旁插入新任务，信号参数为 ``(task_id, RelativePosition)``。
        resetProgressRequested (Signal): 请求清零任务续传游标，信号参数为任务标识。
        exportSingleUnsentRequested (Signal): 请求导出单个任务的未发送弹幕，信号参数为任务标识。
        removeTaskRequested (Signal): 请求移除单个任务，信号参数为任务标识。
        reorderRequested (Signal): 请求按新顺序重排队列，信号参数为任务标识列表。
        filesDroppedOnRow (Signal): 外部 XML 文件拖放至可编辑任务行，信号参数为 ``(row, Task, list[Path])``。
        filesDroppedOnEmpty (Signal): 外部 XML 文件拖放至空白区或表头，信号参数为文件路径列表。
    """

    addRequested = Signal()
    deleteTasksRequested = Signal(list)
    resetQueueRequested = Signal()
    clearAllRequested = Signal()
    exportAllUnsentRequested = Signal()
    taskDetailRequested = Signal(object)
    editDanmakusRequested = Signal(object)
    moveTaskRequested = Signal(str, object)
    insertTaskRequested = Signal(str, object)
    resetProgressRequested = Signal(str)
    exportSingleUnsentRequested = Signal(str)
    removeTaskRequested = Signal(str)
    reorderRequested = Signal(list)
    filesDroppedOnRow = Signal(int, object, list)
    filesDroppedOnEmpty = Signal(list)

    def __init__(
        self,
        is_active: Callable[[], bool],
        has_unsent: Callable[[str], bool],
        parent: QWidget | None = None,
    ) -> None:
        """初始化发送队列面板。

        Args:
            is_active (Callable[[], bool]): 查询队列是否处于活动发送状态的回调，用于禁用编辑与拖放。
            has_unsent (Callable[[str], bool]): 按任务标识判断是否存在待导出未发送弹幕的回调。
            parent (QWidget | None): 父控件。
        """
        super().__init__("发送队列", parent)
        self._is_active = is_active
        self._has_unsent = has_unsent

        self.model = QueueTableModel()
        self.model.on_reorder = self.reorderRequested.emit

        self._table = QueueTableView()
        self._setup_table()

        layout = QVBoxLayout(self)
        layout.addLayout(self._create_toolbar())
        layout.addWidget(self._table)

        action_btn = QPushButton(SvgIcon.NOTE_ADD, "新建任务")
        action_btn.clicked.connect(self.addRequested.emit)
        self._empty_hint = EmptyStateHint(
            self._table,
            title="队列为空",
            description="点击下方按钮新建任务，或拖入 XML 文件创建任务",
            action=action_btn,
        )
        self._drop_overlay = DropOverlay(
            self._table,
            title="松开以新建任务",
            hint="",
        )

    def _setup_table(self) -> None:
        """初始化队列表格的列宽策略、代理、拖拽与事件监听。"""
        table = self._table
        table.setModel(self.model)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        # 多选支持批量删除；多选拖拽由 QueueTableView.startDrag 拦下
        table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)

        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(2, 150)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(5, 120)

        self._progress_delegate = ProgressBarDelegate(table)
        table.setItemDelegateForColumn(5, self._progress_delegate)

        # 拖拽排序
        table.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        table.setDragDropOverwriteMode(False)

        # 右键菜单
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._on_queue_context_menu)

        # 拖放外部文件到表格行
        table.setAcceptDrops(True)
        table.setStyleSheet("QTableView::item:selected { background: #3daee9; color: white; }")
        table.installEventFilter(self)
        # InternalMove 会把 acceptDrops 开到 viewport，拖拽事件可能落在任一对象上
        table.viewport().installEventFilter(self)

        table.doubleClicked.connect(self._on_queue_double_clicked)
        QShortcut(QKeySequence.StandardKey.Delete, table, self._emit_delete_selected)

    def _create_toolbar(self) -> QHBoxLayout:
        """构建队列工具栏：新建按钮居左，维护操作按钮居右。

        Returns:
            QHBoxLayout: 工具栏水平布局。
        """
        toolbar = QHBoxLayout()

        self._btn_add = self._make_tool_button("新建任务", SvgIcon.NOTE_ADD, primary=True)
        self._btn_delete = self._make_tool_button("删除选中", SvgIcon.DELETE)
        self._btn_reset_queue = self._make_tool_button("重置队列", SvgIcon.RESTART_ALT)
        self._btn_clear_all = self._make_tool_button("清空队列", SvgIcon.DELETE_SWEEP)
        self._btn_export_unsent = self._make_tool_button("导出未发送", SvgIcon.FILE_SAVE)
        self._btn_export_unsent.setToolTip("导出所有任务里未发送成功的弹幕，每个任务一个 XML")
        self._btn_export_unsent.setEnabled(False)

        self._btn_add.clicked.connect(self.addRequested.emit)
        self._btn_delete.clicked.connect(self._emit_delete_selected)
        self._btn_reset_queue.clicked.connect(self.resetQueueRequested.emit)
        self._btn_clear_all.clicked.connect(self.clearAllRequested.emit)
        self._btn_export_unsent.clicked.connect(self.exportAllUnsentRequested.emit)

        toolbar.addWidget(self._btn_add)
        toolbar.addStretch()
        toolbar.addWidget(self._btn_delete)
        toolbar.addWidget(self._btn_export_unsent)
        toolbar.addWidget(self._btn_reset_queue)
        toolbar.addWidget(self._btn_clear_all)
        return toolbar

    @staticmethod
    def _make_tool_button(text: str, icon: QIcon, *, primary: bool = False) -> QToolButton:
        """创建工具栏按钮。

        Args:
            text (str): 按钮文本。
            icon (QIcon): 按钮图标。
            primary (bool): 是否作为主操作样式展示。

        Returns:
            QToolButton: 配置完成的工具按钮。
        """
        btn = QToolButton()
        btn.setIcon(icon)
        btn.setText(text)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        if primary:
            btn.setProperty("primary", "true")
        else:
            btn.setAutoRaise(True)
        return btn

    def set_tasks(self, tasks: list[Task]) -> None:
        """将队列任务列表同步至表格模型。

        Args:
            tasks (list[Task]): 待展示的任务列表。
        """
        self.model.set_tasks(tasks)

    def update_task(self, task: Task) -> None:
        """替换表格行内持有的不可变 Task 引用并触发刷新。

        Args:
            task (Task): 更新后的任务实例。
        """
        self.model.update_task(task)

    def set_running(self, running: bool) -> None:
        """按运行状态切换维护按钮可用性并同步表格模型。

        Args:
            running (bool): 队列是否正在运行。
        """
        self._btn_add.setEnabled(not running)
        self._btn_delete.setEnabled(not running)
        self._btn_reset_queue.setEnabled(not running)
        self._btn_clear_all.setEnabled(not running)
        self.model.queue_running = running

    def set_export_unsent_enabled(self, enabled: bool) -> None:
        """设置“导出未发送”工具栏按钮的可用状态。

        Args:
            enabled (bool): 是否启用导出入口。
        """
        self._btn_export_unsent.setEnabled(enabled)

    @Slot()
    def _emit_delete_selected(self) -> None:
        """收集当前选中的任务标识并发出批量删除请求。"""
        if self._is_active():
            return
        rows = sorted({i.row() for i in self._table.selectedIndexes()}, reverse=True)
        task_ids: list[str] = []
        for row in rows:
            task = self.model.get_task_at(row)
            if task is not None:
                task_ids.append(task.task_id)
        if task_ids:
            self.deleteTasksRequested.emit(task_ids)

    @Slot(QModelIndex)
    def _on_queue_double_clicked(self, index: QModelIndex) -> None:
        """双击任务行时发出查看详情请求。

        Args:
            index (QModelIndex): 被双击的单元格索引。
        """
        task = self.model.get_task_at(index.row())
        if task is not None:
            self.taskDetailRequested.emit(task)

    @Slot(QPoint)
    def _on_queue_context_menu(self, pos: QPoint) -> None:
        """在指定位置弹出任务行右键菜单。

        Args:
            pos (QPoint): 表格坐标系下的右键点击位置。
        """
        index = self._table.indexAt(pos)
        if not index.isValid():
            return

        task = self.model.get_task_at(index.row())
        if task is None:
            return

        menu = QMenu(self)
        idle = not self._is_active()
        # 编辑/移动只对未定稿的任务有意义；删除放宽到所有非发送中状态
        is_editable = idle and task.status.is_editable
        can_remove = idle and task.status is not TaskStatus.RUNNING
        # 重置进度给「想从头再发」的游标：已完成的任务没有再发的语境
        can_reset_progress = idle and task.cursor > 0 and task.status is not TaskStatus.COMPLETED

        menu.addAction(
            SvgIcon.TUNE, "查看详情/编辑配置", lambda: self.taskDetailRequested.emit(task)
        )
        menu.addAction(
            SvgIcon.EDIT_DOCUMENT, "编辑弹幕", lambda: self.editDanmakusRequested.emit(task)
        ).setEnabled(is_editable)
        menu.addSeparator()
        menu.addAction(
            SvgIcon.ARROW_UPWARD,
            "上移",
            lambda: self.moveTaskRequested.emit(task.task_id, RelativePosition.ABOVE),
        ).setEnabled(is_editable)
        menu.addAction(
            SvgIcon.ARROW_DOWNWARD,
            "下移",
            lambda: self.moveTaskRequested.emit(task.task_id, RelativePosition.BELOW),
        ).setEnabled(is_editable)
        menu.addSeparator()
        menu.addAction(
            SvgIcon.EDIT_ARROW_UP,
            "在上方插入任务",
            lambda: self.insertTaskRequested.emit(task.task_id, RelativePosition.ABOVE),
        ).setEnabled(idle)
        menu.addAction(
            SvgIcon.EDIT_ARROW_DOWN,
            "在下方插入任务",
            lambda: self.insertTaskRequested.emit(task.task_id, RelativePosition.BELOW),
        ).setEnabled(idle)
        menu.addSeparator()
        menu.addAction(
            SvgIcon.RESTART_ALT,
            "重置进度",
            lambda: self.resetProgressRequested.emit(task.task_id),
        ).setEnabled(can_reset_progress)
        menu.addAction(
            SvgIcon.FILE_SAVE,
            "导出未发送成功",
            lambda: self.exportSingleUnsentRequested.emit(task.task_id),
        ).setEnabled(self._has_unsent(task.task_id))
        menu.addAction(
            SvgIcon.DELETE,
            "删除",
            lambda: self.removeTaskRequested.emit(task.task_id),
        ).setEnabled(can_remove)

        menu.exec(self._table.mapToGlobal(pos))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """拦截拖放到队列表格及其可视区上的外部 XML 文件事件。

        Args:
            watched (QObject): 被监听的控件对象。
            event (QEvent): 到达的事件。

        Returns:
            bool: 事件已消费返回 True，否则交由父类处理。
        """
        if not isinstance(watched, QWidget):
            return super().eventFilter(watched, event)

        if watched is not self._table and watched is not self._table.viewport():
            return super().eventFilter(watched, event)

        if event.type() == QEvent.Type.DragLeave:
            self._drop_overlay.hide()
            return False

        if not isinstance(event, QDropEvent):
            return super().eventFilter(watched, event)

        match event.type():
            case QEvent.Type.DragEnter:
                return self._on_table_drag_enter(event)
            case QEvent.Type.DragMove:
                return self._on_table_drag_move(watched, event)
            case QEvent.Type.Drop:
                self._drop_overlay.hide()
                return self._on_table_drop(watched, event)

        return super().eventFilter(watched, event)

    def _drop_viewport_pos(
        self,
        receiver: QWidget,
        event: QDropEvent,
    ) -> QPoint:
        """将拖拽事件坐标换算为表格可视区局部坐标。

        拖拽事件的 position() 相对于事件接收者（表格或其可视区），
        落点由 InternalMove 模式决定，故按接收者映射到可视区。

        Args:
            receiver (QWidget): 接收该事件的控件。
            event (QDropEvent): 拖放或拖动事件。

        Returns:
            QPoint: 表格可视区坐标系下的位置。
        """
        return self._table.viewport().mapFrom(receiver, event.position().toPoint())

    def _drop_hit_task(self, receiver: QWidget, event: QDropEvent) -> tuple[int, Task] | None:
        """命中指针下的任务行；空白区或表头返回 None。

        Args:
            receiver (QWidget): 接收该事件的控件。
            event (QDropEvent): 拖放或拖动事件。

        Returns:
            tuple[int, Task] | None: 命中时返回 ``(行号, 任务实例)``，否则返回 None。
        """
        index = self._table.indexAt(self._drop_viewport_pos(receiver, event))
        if not index.isValid():
            return None
        task = self.model.get_task_at(index.row())
        if task is not None:
            return index.row(), task
        return None

    def _on_table_drag_enter(self, event: QDropEvent) -> bool:
        """处理外部文件拖入表格事件。

        Args:
            event (QDropEvent): 拖入事件。

        Returns:
            bool: 接受拖入返回 True，否则返回 False。
        """
        if self._is_active():
            return False

        if xml_files_from_drop(event):
            event.acceptProposedAction()
            return True

        return False

    def _on_table_drag_move(self, receiver: QWidget, event: QDropEvent) -> bool:
        """处理文件在表格上方拖动时的落点判定与遮罩提示。

        Args:
            receiver (QWidget): 接收该事件的控件。
            event (QDropEvent): 拖动事件。

        Returns:
            bool: 事件已处理返回 True，否则返回 False。
        """
        if self._is_active() or not xml_files_from_drop(event):
            return False

        hit = self._drop_hit_task(receiver, event)
        if hit is not None:
            row, task = hit
            if not task.status.is_editable:
                # 指到不可编辑的行上：不响应，也不退回新建
                self._table.clearSelection()
                self._drop_overlay.hide()
                event.ignore()
                return True
            self._table.selectRow(row)
            self._drop_overlay.set_message(
                "松开以重新分配弹幕",
                "将替换该任务的弹幕内容；拖到空白处或表头则新建任务",
            )
        else:
            self._table.clearSelection()
            self._drop_overlay.set_message(
                "松开以新建任务",
                "拖到空白处或表头新建任务；拖到任务行则重新分配弹幕",
            )
        self._drop_overlay.show_overlay()
        event.acceptProposedAction()
        return True

    def _on_table_drop(self, receiver: QWidget, event: QDropEvent) -> bool:
        """处理文件在表格上的松手释放事件并派发导入信号。

        Args:
            receiver (QWidget): 接收该事件的控件。
            event (QDropEvent): 释放事件。

        Returns:
            bool: 成功派发导入信号返回 True，否则返回 False。
        """
        self._table.clearSelection()
        self._table.unsetCursor()
        xml_files: list[Path] = xml_files_from_drop(event)
        if not xml_files:
            return False

        hit = self._drop_hit_task(receiver, event)
        if hit is not None:
            row, task = hit
            if not task.status.is_editable:
                return False
            self.filesDroppedOnRow.emit(row, task, xml_files)
            event.accept()
            return True

        self.filesDroppedOnEmpty.emit(xml_files)
        event.accept()
        return True
