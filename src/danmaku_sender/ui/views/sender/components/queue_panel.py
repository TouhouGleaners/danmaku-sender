"""发射器页队列面板：工具栏、任务表格、空状态引导、拖拽导入与右键菜单。"""

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, QModelIndex, QPoint, Qt, Signal, Slot
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeySequence,
    QShortcut,
)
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
    """发送队列面板：管理任务表格交互、拖放与工具栏操作。"""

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
        """队列工具栏：主操作新建靠左，维护操作靠右。"""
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
    def _make_tool_button(text: str, icon, *, primary: bool = False) -> QToolButton:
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
        """将队列任务同步进表格模型。"""
        self.model.set_tasks(tasks)

    def update_task(self, task: Task) -> None:
        """替换表格行内的不可变 Task 引用并刷新。"""
        self.model.update_task(task)

    def set_running(self, running: bool) -> None:
        """运行中禁用维护按钮并通知表格模型。"""
        self._btn_add.setEnabled(not running)
        self._btn_delete.setEnabled(not running)
        self._btn_reset_queue.setEnabled(not running)
        self._btn_clear_all.setEnabled(not running)
        self.model.queue_running = running

    def set_export_unsent_enabled(self, enabled: bool) -> None:
        """控制「导出未发送」工具栏按钮可用状态。"""
        self._btn_export_unsent.setEnabled(enabled)

    @Slot()
    def _emit_delete_selected(self) -> None:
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
        task = self.model.get_task_at(index.row())
        if task is not None:
            self.taskDetailRequested.emit(task)

    @Slot(QPoint)
    def _on_queue_context_menu(self, pos: QPoint) -> None:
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

    def eventFilter(self, obj, event: QDragEnterEvent | QDragMoveEvent | QDropEvent) -> bool:
        """处理拖放到队列表格上的外部 XML 文件。"""
        if obj is not self._table and obj is not self._table.viewport():
            return super().eventFilter(obj, event)

        match event.type():
            case QEvent.Type.DragEnter:
                return self._on_table_drag_enter(event)
            case QEvent.Type.DragMove:
                return self._on_table_drag_move(obj, event)
            case QEvent.Type.DragLeave:
                self._drop_overlay.hide()
                return False
            case QEvent.Type.Drop:
                self._drop_overlay.hide()
                return self._on_table_drop(obj, event)

        return super().eventFilter(obj, event)

    def _drop_viewport_pos(
        self,
        receiver: QWidget,
        event: QDragEnterEvent | QDragMoveEvent | QDropEvent,
    ) -> QPoint:
        """把拖拽事件坐标换算到表格可视区坐标。

        拖拽事件的 position() 是相对接收者的（表格或其可视区），
        由 setDragDropMode(InternalMove) 决定落在哪个对象上，故按接收者映射。
        """
        return self._table.viewport().mapFrom(receiver, event.position().toPoint())

    def _drop_hit_task(self, receiver: QWidget, event) -> tuple[int, Task] | None:
        """命中行上的任务，返回 (行号, 任务)；空白处或表头返回 None。

        表头是「新建」的指定落点：行把可视区填满时没有空白可用，
        表头自己不开 acceptDrops，事件由表格代收，坐标落在可视区之外故命中不到行。
        """
        index = self._table.indexAt(self._drop_viewport_pos(receiver, event))
        if not index.isValid():
            return None
        task = self.model.get_task_at(index.row())
        if task is not None:
            return index.row(), task
        return None

    def _on_table_drag_enter(self, event: QDragEnterEvent | QDragMoveEvent | QDropEvent) -> bool:
        if self._is_active():
            return False

        if xml_files_from_drop(event):
            event.acceptProposedAction()
            return True

        return False

    def _on_table_drag_move(
        self,
        receiver: QWidget,
        event: QDragEnterEvent | QDragMoveEvent | QDropEvent,
    ) -> bool:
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

    def _on_table_drop(
        self,
        receiver: QWidget,
        event: QDragEnterEvent | QDragMoveEvent | QDropEvent,
    ) -> bool:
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
