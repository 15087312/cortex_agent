"""帮助屏幕"""

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static, Button


HELP_TEXT = """
[bold]命令帮助[/bold]

[bold]对话[/bold]
  直接输入文字与 AI 对话
  Enter             发送消息
  Shift+Enter/Ctrl+J 插入换行

[bold]命令[/bold]
  /help, /h, /?     查看帮助
  /status, /s       查看系统状态
  /session          查看会话列表并选择切换
  /history          查看对话历史
  /history edit <n>  编辑第 n 条对话（保存后下次生效）
  /memory, /mem     查看事件记忆状态
  /tools, /t        切换工具调用面板
  /debug, /d        切换调试面板
  /thinking, /th    切换思考过程显示
  /clear, /c        清空显示
  /mode <模式>      切换执行模式 (plan / edit / yolo / control)
  /config           查看或修改配置
  /stop             停止当前思考
  /exit, /q, /quit  退出

[bold]快捷键[/bold]
  Ctrl+Up / Down    浏览输入历史
  Ctrl+Y            重试上一次请求
  Ctrl+X            取消当前处理并重置
  Ctrl+A / Ctrl+D   批准 / 拒绝安全审批
  Shift+Tab         循环切换执行模式
  Esc               关闭弹窗 / 取消审批 / 停止思考

[bold]层级说明[/bold]
  🧠 总指挥 - 大模型 (统筹全局)
  📊 主管   - 监督模型 (分配任务)
  🔧 专家   - 专家模型 (执行具体工作)
"""


class HelpScreen(ModalScreen[None]):
    """帮助弹窗 — ModalScreen"""

    CSS = """
    HelpScreen {
        align: center middle;
    }

    #help-dialog {
        width: 56;
        height: auto;
        max-height: 85%;
        border: thick $primary;
        background: $surface;
        padding: 1 2;
    }

    #help-scroll {
        height: auto;
        max-height: 24;
    }
    """

# @link:block FnCliTuiScreensHelpScreenCompose_f3416a = Structure
    def compose(self) -> ComposeResult:
        with Vertical(id="help-dialog"):
            with VerticalScroll(id="help-scroll"):
                yield Static(HELP_TEXT)
            yield Button("关闭 [Esc]", variant="primary", id="close")

# @link:block FnCliTuiScreensHelpScreenOnButtonPressed_4c0e43 = Structure
    def on_button_pressed(self, event: Button.Pressed):
        self.dismiss(None)

# @link:block FnCliTuiScreensHelpScreenOnKey_d2055d = Structure
    def on_key(self, event):
        if event.key == "escape":
            self.dismiss(None)
