"""SenderPage 表格行与最新 Task 实例的同步验证。"""

import uuid

import pytest

from danmaku_sender.config import SenderConfig, Settings
from danmaku_sender.infra.persistence.history_manager import HistoryManager
from danmaku_sender.infra.persistence.queue_store import QueueStore
from danmaku_sender.state import AppState
from danmaku_sender.types.models.common import VideoTarget
from danmaku_sender.types.models.danmaku import Danmaku
from danmaku_sender.types.models.queue import (
    DanmakuPack,
    SendOptions,
    Task,
    TaskInfo,
    TaskState,
    TaskStatus,
)
from danmaku_sender.ui.views.sender.page import SenderPage


@pytest.fixture
def page(qapp, tmp_path):
    state = AppState()
    settings = Settings()
    hm = HistoryManager(tmp_path / "history.db")
    store = QueueStore(tmp_path / "queue.db")
    widget = SenderPage(state, settings, hm, store)
    yield widget
    widget.deleteLater()
    qapp.processEvents()


def _enqueue(page: SenderPage) -> str:
    """入队一条配置齐备的任务，返回 task_id。"""
    task = Task(
        task_id=uuid.uuid4().hex,
        target=VideoTarget(bvid="BV1xx411c7mD", cid=1001),
        info=TaskInfo(video_title="标题"),
        pack=DanmakuPack(items=(Danmaku(msg="a", progress=0), Danmaku(msg="b", progress=1000))),
        options=SendOptions(pacing=SenderConfig.PacingConfig().to_task_config()),
        state=TaskState(),
    )
    page.sender_controller.add_task(task)
    return task.task_id


class TestRowSync:
    def test_progress_update_swaps_row_value(self, page):
        """进度变更后，表格行内持有的应为更新后的 Task 实例。"""
        task_id = _enqueue(page)
        row = page._queue_panel.model.get_row_by_id(task_id)
        before = page._queue_panel.model.get_task_at(row)
        assert before is not None

        page.state.workspace.queue_state.update_task_progress(task_id, 3, 10)

        after = page._queue_panel.model.get_task_at(row)
        assert after is not None
        assert after is not before, "行里必须是换过的新实例"
        assert after.cursor == 3

    def test_status_update_swaps_row_value(self, page):
        task_id = _enqueue(page)
        row = page._queue_panel.model.get_row_by_id(task_id)
        before = page._queue_panel.model.get_task_at(row)
        assert before is not None

        page.state.workspace.queue_state.update_task_status(task_id, TaskStatus.RUNNING)

        after = page._queue_panel.model.get_task_at(row)
        assert after is not None
        assert after is not before, "行里必须是换过的新实例"
        assert after.status is TaskStatus.RUNNING

    def test_data_update_swaps_row_value(self, page):
        """编辑不改顺序时行里也要换新值（弹幕数等随之刷新）"""
        task_id = _enqueue(page)
        row = page._queue_panel.model.get_row_by_id(task_id)

        page.sender_controller.assign_danmakus(task_id, [Danmaku(msg="x", progress=0)])

        after = page._queue_panel.model.get_task_at(row)
        assert after is not None
        assert after.total == 1
