"""工作流实时流式引擎 (Streaming Workflow Engine)

解决工作流“离散节点粒度（批处理事务状态转换）”与“实时流式（逐字 Token 与瞬态事件交互）”的冲突。
核心机制：
1. 状态流 (State Plane) 与 事件流 (Event Plane) 双轨分流
2. NodeContext 注入式事件发射器 (emit)
3. 引擎级实时异步生成器 (run_stream)，可直接对接 SSE / WebSocket
4. 原子状态合并 (State Delta Commit) 与条件边路由 (Edge Routing)
5. 回放静默 (Mute Replay) 与序列号追踪 (Event Sequencing)
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set


class EventType(str, Enum):
    # 节点生命周期
    NODE_START = "node/start"
    NODE_END = "node/end"
    NODE_ERROR = "node/error"
    
    # LLM 实时流
    LLM_THINKING_CHUNK = "llm/thinking_chunk"
    LLM_TEXT_CHUNK = "llm/text_chunk"
    
    # 工具调用生命周期与流
    TOOL_CALL = "tool/call"
    TOOL_CHUNK = "tool/chunk"
    TOOL_RESULT = "tool/result"
    
    # 流程控制
    WORKFLOW_START = "workflow/start"
    WORKFLOW_END = "workflow/end"


@dataclass
class WorkflowStreamEvent:
    """发往客户端的标准化事件帧 (对齐 dsh Typed Event 协议)"""
    seq: int
    event: str
    node_id: str
    payload: Dict[str, Any]
    timestamp: float = field(default_factory=time.time)

# @link:block FnModulesThinkingCoreWorkflowStreamingToDict_630e47 = Structure
    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "event": self.event,
            "node_id": self.node_id,
            "data": self.payload,
            "timestamp": self.timestamp,
        }

# @link:block FnModulesThinkingCoreWorkflowStreamingToSse_6cfa5b = Structure
    def to_sse(self) -> str:
        import json
        return f"event: {self.event}\ndata: {json.dumps(self.to_dict(), ensure_ascii=False)}\n\n"


class NodeContext:
    """节点运行时上下文，提供瞬态事件发射能力"""

# @link:block FnModulesThinkingCoreWorkflowStreamingInit_ef45a7 = Structure
    def __init__(
        self,
        node_id: str,
        session_id: str,
        queue: asyncio.Queue[WorkflowStreamEvent],
        seq_counter: Callable[[], int],
        is_live: bool = True,
    ) -> None:
        self.node_id = node_id
        self.session_id = session_id
        self._queue = queue
        self._seq_counter = seq_counter
        self.is_live = is_live

# @link:block FnModulesThinkingCoreWorkflowStreamingEmit_35b117 = Structure
    async def emit(self, event_type: EventType | str, payload: Dict[str, Any]) -> None:
        """发射瞬态过程事件（Token、工具进度、状态变更等）"""
        if not self.is_live:
            # 回放模式或测试静默模式下不向流中推帧
            return

        ev_name = event_type.value if isinstance(event_type, EventType) else str(event_type)
        event = WorkflowStreamEvent(
            seq=self._seq_counter(),
            event=ev_name,
            node_id=self.node_id,
            payload=payload,
        )
        await self._queue.put(event)


class StreamingNode:
    """流式工作流节点抽象基类"""
    node_id: str

# @link:block FnModulesThinkingCoreWorkflowStreamingInit_746f62 = Structure
    def __init__(self, node_id: str) -> None:
        self.node_id = node_id

# @link:block FnModulesThinkingCoreWorkflowStreamingExecute_f66fc1 = Structure
    async def execute(
        self,
        state: Dict[str, Any],
        ctx: NodeContext,
    ) -> Dict[str, Any]:
        """执行节点逻辑。
        
        过程通过 ctx.emit(...) 实时推流；
        完成后返回状态增量 (State Delta)，由引擎原子性合并到主状态。
        """
        raise NotImplementedError


class StreamingWorkflowEngine:
    """支持实时流式广播与条件图调度的执行引擎"""

    MAX_DURABLE_EVENTS = 1000

# @link:block FnModulesThinkingCoreWorkflowStreamingInit_718366 = Structure
    def __init__(self, session_id: Optional[str] = None, max_durable_events: int = MAX_DURABLE_EVENTS) -> None:
        self.session_id = session_id or str(uuid.uuid4())
        self._nodes: Dict[str, StreamingNode] = {}
        # 边定义：node_id -> 下一个 node_id，或者判断函数 (state) -> next_node_id
        self._edges: Dict[str, str | Callable[[Dict[str, Any]], Optional[str]]] = {}
        self._entry_node: Optional[str] = None
        self._current_seq = 0
        self.max_durable_events = max(1, int(max_durable_events))
        self.durable_event_log: List[WorkflowStreamEvent] = []

    def _record_event(self, event: WorkflowStreamEvent) -> None:
        self.durable_event_log.append(event)
        overflow = len(self.durable_event_log) - self.max_durable_events
        if overflow > 0:
            del self.durable_event_log[:overflow]

# @link:block FnModulesThinkingCoreWorkflowStreamingNextSeq_5be313 = Structure
    def _next_seq(self) -> int:
        self._current_seq += 1
        return self._current_seq

# @link:block FnModulesThinkingCoreWorkflowStreamingAddNode_33b968 = Structure
    def add_node(self, node: StreamingNode) -> StreamingWorkflowEngine:
        self._nodes[node.node_id] = node
        return self

# @link:block FnModulesThinkingCoreWorkflowStreamingSetEntryPoint_63d063 = Structure
    def set_entry_point(self, node_id: str) -> StreamingWorkflowEngine:
        if node_id not in self._nodes:
            raise ValueError(f"节点 {node_id} 尚未注册")
        self._entry_node = node_id
        return self

# @link:block FnModulesThinkingCoreWorkflowStreamingAddEdge_4241b7 = Structure
    def add_edge(self, from_node: str, to_node: str) -> StreamingWorkflowEngine:
        self._edges[from_node] = to_node
        return self

# @link:block FnModulesThinkingCoreWorkflowStreamingAddConditionalEdge_a9cf37 = Structure
    def add_conditional_edge(
        self,
        from_node: str,
        condition: Callable[[Dict[str, Any]], Optional[str]],
    ) -> StreamingWorkflowEngine:
        self._edges[from_node] = condition
        return self

    def _next_node(self, node_id: str, state: Dict[str, Any]) -> Optional[str]:
        edge = self._edges.get(node_id)
        return edge(state) if callable(edge) else edge

    async def run_isolated(self, initial_state: Dict[str, Any]) -> Dict[str, Any]:
        """运行相同节点与条件边，不创建后台任务，也不在事件日志保留输入、异常或终态。"""
        state = dict(initial_state)
        node_id = self._entry_node
        while node_id:
            node = self._nodes[node_id]
            ctx = NodeContext(node_id, self.session_id, asyncio.Queue(), self._next_seq, is_live=False)
            delta = await node.execute(state, ctx)
            if isinstance(delta, dict):
                state.update(delta)
            node_id = self._next_node(node_id, state)
        return state

# @link:block FnModulesThinkingCoreWorkflowStreamingRunStream_cfe710 = Structure
    async def run_stream(
        self,
        initial_state: Dict[str, Any],
        is_live: bool = True,
    ) -> AsyncGenerator[WorkflowStreamEvent, None]:
        """工作流运行主入口，作为异步生成器实时产生流式事件帧。"""
        if not self._entry_node:
            raise RuntimeError("工作流未设置入口节点 (entry_point)")

        state = dict(initial_state)
        current_node_id: Optional[str] = self._entry_node
        event_queue: asyncio.Queue[WorkflowStreamEvent] = asyncio.Queue()

        # 发射工作流启动事件
        start_event = WorkflowStreamEvent(
            seq=self._next_seq(),
            event=EventType.WORKFLOW_START.value,
            node_id="root",
            payload={"session_id": self.session_id, "entry": self._entry_node},
        )
        self._record_event(start_event)
        yield start_event

        while current_node_id and current_node_id in self._nodes:
            node = self._nodes[current_node_id]
            ctx = NodeContext(
                node_id=node.node_id,
                session_id=self.session_id,
                queue=event_queue,
                seq_counter=self._next_seq,
                is_live=is_live,
            )

            # 发送节点启动事件
            node_start_event = WorkflowStreamEvent(
                seq=self._next_seq(),
                event=EventType.NODE_START.value,
                node_id=node.node_id,
                payload={"status": "running"},
            )
            self._record_event(node_start_event)
            yield node_start_event

            # 后台运行节点执行任务，同时主协程实时泵出内部事件；提前关闭生成器时务必取消 node_task
            node_task = asyncio.create_task(node.execute(state, ctx))
            try:
                while not node_task.done() or not event_queue.empty():
                    try:
                        # 短超时轮询，避免在节点静默期间挂死
                        event = await asyncio.wait_for(event_queue.get(), timeout=0.02)
                        self._record_event(event)
                        yield event
                    except asyncio.TimeoutError:
                        continue
            finally:
                if not node_task.done():
                    node_task.cancel()

            # 获取节点执行结果（或异常处理）
            try:
                state_delta = await node_task
                if isinstance(state_delta, dict):
                    # 原子合并状态差集
                    state.update(state_delta)

                node_end_event = WorkflowStreamEvent(
                    seq=self._next_seq(),
                    event=EventType.NODE_END.value,
                    node_id=node.node_id,
                    payload={"status": "completed"},
                )
                self._record_event(node_end_event)
                yield node_end_event

            except Exception as exc:
                node_err_event = WorkflowStreamEvent(
                    seq=self._next_seq(),
                    event=EventType.NODE_ERROR.value,
                    node_id=node.node_id,
                    payload={"error": str(exc), "error_type": type(exc).__name__},
                )
                self._record_event(node_err_event)
                yield node_err_event
                break

            # 决定下一个跳转节点 (Edge Routing)
            current_node_id = self._next_node(current_node_id, state)

        # 工作流结束事件
        end_event = WorkflowStreamEvent(
            seq=self._next_seq(),
            event=EventType.WORKFLOW_END.value,
            node_id="root",
            payload={"final_state": state},
        )
        self._record_event(end_event)
        yield end_event


# 生产节点见 workflow_thinker.py（prep/inference/control/finalize）与
# workflow_react.py（inference/dispatch/execution）。演示用假节点已删除；
# 需要测试引擎本身请在测试文件里定义本地桩节点，不要在生产模块里留 mock 实现。

