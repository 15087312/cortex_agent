"""输入框 — 用户输入 + 历史 + 命令检测 + 安全审批模式 (多行)"""

from typing import Optional

from textual import events
from textual.message import Message
from textual.widgets import TextArea

from ..state import AppState


class PromptInput(TextArea):
    """带历史记录、命令检测和安全审批模式的多行输入框"""

    class Submitted(Message):
        """提交消息 — 由 action_submit 发出"""
# @link:block FnCliTuiWidgetsPromptInputInit_285f96 = Structure
        def __init__(self, text: str):
            super().__init__()
            self.text = text

# @link:block FnCliTuiWidgetsPromptInputInit_41f80d = Structure
    def __init__(self, state: AppState):
        super().__init__(
            text="",
            placeholder="输入消息… (Enter 发送, Shift+Enter/Ctrl+J 换行, / 命令, Ctrl+C 退出)",
        )
        self._state = state
        self._history_index = -1
        self._approval_mode = False
        self._original_placeholder = "输入消息… (Enter 发送, Shift+Enter/Ctrl+J 换行, / 命令, Ctrl+C 退出)"

# @link:block FnCliTuiWidgetsPromptInputOnMount_b135ea = Structure
    def on_mount(self):
        self.border_title = "输入"
        self._resize_to_content()

# @link:block FnCliTuiWidgetsPromptInputOnKey_9ffd33 = Structure
    async def _on_key(self, event: events.Key) -> None:
        # 让屏幕级命令建议优先消费上下/Tab/Esc/Enter
        try:
            sug = self.screen._suggestions if hasattr(self.screen, "_suggestions") else None
        except Exception:
            sug = None
        if sug is not None and "visible" in getattr(sug, "classes", ()) and event.key in ("up", "down", "tab", "escape", "enter"):
            return
        if event.key in ("ctrl+j", "shift+enter", "alt+enter"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            self._resize_to_content()
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            text = self.text.strip()
            if text:
                self.post_message(self.Submitted(text))
            return
        await super()._on_key(event)
        self._resize_to_content()

# @link:block FnCliTuiWidgetsPromptInputResizeToContent_78e7fa = Structure
    def _resize_to_content(self):
        n = self.document.line_count
        h = min(max(n + 1, 3), 10)
        self.styles.height = h

# @link:block FnCliTuiWidgetsPromptInputSetApprovalMode_460a7e = Structure
    def set_approval_mode(self, enabled: bool):
        """切换安全审批模式 — 改变输入框视觉状态"""
        self._approval_mode = enabled
        if enabled:
            self.placeholder = "输入 y 批准 / n 拒绝 / 自定义理由，或 Ctrl+A/D"
            self.border_title = "🔒 安全审批"
            self.add_class("approval-mode")
        else:
            self.placeholder = self._original_placeholder
            self.border_title = "输入"
            self.remove_class("approval-mode")

# @link:block FnCliTuiWidgetsPromptInputHistoryBack_a7f01e = Structure
    def history_back(self) -> Optional[str]:
        """回退到上一条历史，返回历史文本或 None"""
        if not self._state.input_history:
            return None
        if self._history_index == -1:
            self._history_index = len(self._state.input_history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        return self._state.input_history[self._history_index]

# @link:block FnCliTuiWidgetsPromptInputHistoryForward_14e007 = Structure
    def history_forward(self):
        """前进到下一条历史，返回历史文本或空串或 None"""
        if not self._state.input_history or self._history_index == -1:
            return None
        self._history_index += 1
        if self._history_index >= len(self._state.input_history):
            self._history_index = -1
            return ""
        return self._state.input_history[self._history_index]

# @link:block FnCliTuiWidgetsPromptInputResetHistory_c1f29c = Structure
    def reset_history(self):
        """重置历史索引"""
        self._history_index = -1
