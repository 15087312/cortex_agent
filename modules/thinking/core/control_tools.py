"""
连续思考控制工具和任务上下文。

这些控制属于思考循环而不是模型 runner，因为它们决定循环的生命周期、完成语义和结果路由。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from utils.logger import get_logger

logger = get_logger(__name__)


CONTINUE_THINKING_TOOL = {
    "type": "function",
    "function": {
        "name": "continue_thinking",
        "description": (
            "控制当前连续思考循环是否继续执行。只有当所有用户要求/任务验收标准已经逐条核验通过"
            "（或已如实列明客观无法完成的缺口），并且结果已可提交给上级或用户时，才将 continue 设为 false；"
            "在等待委托结果时亦可用 continue=false 暂停等待唤醒。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "continue": {
                    "type": "boolean",
                    "description": "true=继续当前思考循环，false=结束当前思考循环并返回结果",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "下一轮思考前等待秒数，范围 1-600。等待专家结果或外部数据时可适当延长。",
                },
                "reason": {
                    "type": "string",
                    "description": "继续或终止当前思考循环的原因",
                },
                "result_summary": {
                    "type": "string",
                    "description": "当 continue=false 时，写入最终回复内容（要返回给用户/委托方的实际文本，不是任务描述）",
                },
            },
            "required": ["continue"],
        },
    }
}


DELEGATE_TASK_TOOL = {
    "type": "function",
    "function": {
        "name": "delegate_task",
        "description": (
            "控制当前连续思考循环发起内部委托。该工具只登记委托请求，"
            "由 ContinuousThinker 通过 DelegationPort 分发并追踪等待状态。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "description": "专家/主管角色名称，请从系统提示中的「可委托的主管」「可委托的专家」列表选择。不要编造不存在的角色名。需要联网搜索、读取网页、读写文件、执行命令、查询记忆时用专家；需要代码审查/实现/测试/分析时用对应专家或主管。",
                },
                "task": {
                    "type": "string",
                    "description": "需要委托的具体任务描述，必须包含工具目标和关键参数，例如：搜索『暗区突围 当前玩家数量』并返回来源和摘要",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "下级思考超时（秒），范围 1-600。委托必须指定：将作为下级模型本轮思考的超时上限，超时后自动从断点重试一次，再失败则通知你。",
                },
                "workdir": {
                    "type": "string",
                    "description": "工作区绝对路径（强烈建议每次委托都显式传）。指定后，下级执行命令、读写文件、相对路径解析都默认锚定到此目录；不传则继承当前工作区，再否则继承全局 WORKSPACE_DIR，最后才落到进程 cwd。跨项目委托必须显式指定，例如 /Users/abc/PycharmProjects/agent-roleplay。",
                },
            },
            "required": ["role", "task", "wait_seconds"],
        },
    }
}

DELEGATE_PIPELINE_TOOL = {
    "type": "function",
    "function": {
        "name": "delegate_pipeline",
        "description": (
            "预约多角色串行接力工作流：前一步角色完成后不回传上级，由工作流引擎自动将前一步产出"
            "交棒给下一步角色继续工作，全部步骤完成后一次性向你汇报最终结果。"
            "总指挥可用于预约多个主管接力（如 query_supervisor -> code_supervisor），"
            "主管可用于预约多个专家接力（如 code_writer -> code_reviewer -> tester）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": "按执行顺序排列的接力步骤列表（建议 2~10 步），每步依次执行并自动继承上一步的产出结果。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {
                                "type": "string",
                                "description": "该步骤负责的主管/专家角色名（必须从当前可委托列表选择）",
                            },
                            "task": {
                                "type": "string",
                                "description": "该步骤的具体任务要求（执行时会自动附上前面步骤的产出内容）",
                            },
                            "wait_seconds": {
                                "type": "integer",
                                "description": "该步骤的下级思考超时（秒），范围 1-600，默认 120",
                            },
                        },
                        "required": ["role", "task"],
                    },
                },
                "workdir": {
                    "type": "string",
                    "description": "工作区绝对路径（可选）。整条接力链的所有步骤都默认锚定到此目录；不传则继承当前工作区。",
                },
                "on_error": {
                    "type": "string",
                    "description": "中间某步失败或超时时的策略：abort_and_report（默认，立即中止后续步骤并携带已完成结果与报错回传上级）或 continue（附带失败信息继续下一步）",
                    "enum": ["abort_and_report", "continue"],
                },
            },
            "required": ["steps"],
        },
    },
}

STOP_TASK_TOOL = {
    "type": "function",
    "function": {
        "name": "stop_task",
        "description": (
            "停止正在运行的委托任务（专家/主管）。当进度汇报显示某任务无进展、"
            "耗时过长或需要重新分派时使用。停止后资源会被回收，可重新 delegate_task。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target_model_id": {
                    "type": "string",
                    "description": "要停止的目标 model_id（从进度汇报中获取，如 expert_implementer_001）",
                },
                "reason": {
                    "type": "string",
                    "description": "停止原因，例如「5分钟无进展，重新分派」",
                },
            },
            "required": ["target_model_id", "reason"],
        },
    },
}

# 控制工具通过 tool_calls 流转到 ModelRunner，由其路由给 thinker


CREATE_AGENT_TOOL = {
    "type": "function",
    "function": {
        "name": "create_agent",
        "description": (
            "创建新的自定义角色（总指挥/主管/专家），写入 personas.yaml 持久化，重启后仍在。"
            "权限：总指挥可创建三类；主管只能创建专家；专家不可调用。"
            "创建后可直接 delegate_task(role=角色名, task=..., wait_seconds=120) 委托。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "description": "新角色唯一标识（建议中文如「数据分析专家」或英文如 data_supervisor）",
                },
                "tier": {
                    "type": "string",
                    "description": "角色层级：large(总指挥)/supervisor(主管)/expert(专家)。总指挥可传任意值；主管只能传 expert",
                    "enum": ["large", "supervisor", "expert"],
                },
                "name": {
                    "type": "string",
                    "description": "可选，显示名称；不传则用 role",
                },
                "personality": {
                    "type": "string",
                    "description": "可选，人设/人格描述",
                },
                "speaking_style": {
                    "type": "string",
                    "description": "可选，说话风格",
                },
                "expertise": {
                    "description": "可选，擅长领域（字符串或字符串数组）",
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                },
                "model_id": {
                    "type": "string",
                    "description": "可选，指定模型标识；不传则用该层默认模型",
                },
                "template_key": {
                    "type": "string",
                    "description": "可选，从内置模板继承默认值：code_supervisor/query_supervisor/creative_supervisor/code_writer/tester/ui_designer/orchestrator",
                },
                "responsibilities": {
                    "type": "string",
                    "description": "可选，职责描述，会附加到人设中",
                },
            },
            "required": ["role", "tier"],
        },
    },
}

UPDATE_PERSONA_TOOL = {
    "type": "function",
    "function": {
        "name": "update_persona",
        "description": (
            "修改指定角色的人设，写入 personas.yaml，下一轮对话即生效。"
            "权限：总指挥可改任意角色；主管可改专家和自己；专家只能改自己的角色。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "description": "目标角色名（如 orchestrator / 无道德逆向主管 / code_writer）",
                },
                "persona": {
                    "type": "string",
                    "description": "新的人设文本；传空字符串表示恢复该角色默认人设",
                },
                "system_override": {
                    "type": "string",
                    "description": "可选，完整 system prompt 覆盖；不传表示不动覆盖项",
                },
            },
            "required": ["role", "persona"],
        },
    },
}

REQUEST_SKILL_TOOL = {
    "type": "function",
    "function": {
        "name": "request_skill",
        "description": (
            "激活一个技能说明书。阅读 get_skill_detail 获取完整内容后，"
            "按照说明书的指引执行任务。"
            "使用 list_skills 查看所有可用技能。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "skill_id": {
                    "type": "string",
                    "description": "技能 ID，如 code_review, architecture_design, problem_diagnosis",
                },
            },
            "required": ["skill_id"],
        },
    },
}

STOP_SKILL_TOOL = {
    "type": "function",
    "function": {
        "name": "stop_skill",
        "description": (
            "停用当前激活的技能，恢复默认角色。"
            "当技能任务已完成、需要切换到其他技能、或不需要特定角色时使用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "停用原因，例如「代码审查已完成」",
                },
            },
            "required": [],
        },
    },
}

LIST_SKILLS_TOOL = {
    "type": "function",
    "function": {
        "name": "list_skills",
        "description": "列出所有可用技能。在不确定使用哪个技能时先调用此工具查看。",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
}

QUERY_DELEGATION_TOOL = {
    "type": "function",
    "function": {
        "name": "query_delegation",
        "description": (
            "查看某个委托进行到什么地方了：状态、目标模型、调用方、进度、已有的上下文"
            "（任务描述/结果/子委托）。上下文文本按 context_limit 截取，防止一次返回过多。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "delegation_id": {
                    "type": "string",
                    "description": "要查看的委托 id（来自 delegate_task 的结果或进度汇报）。",
                },
                "context_limit": {
                    "type": "integer",
                    "description": "返回的上下文文本截取长度（字符数），必须指定，范围 100-3000。",
                },
            },
            "required": ["delegation_id", "context_limit"],
        },
    }
}

RESUME_DELEGATION_TOOL = {
    "type": "function",
    "function": {
        "name": "resume_delegation",
        "description": (
            "继续一个委托（如因超时/中断未完成，或需要推进）。不传 return_to_model_id 时，"
            "结果默认返回原委托者（发起该委托的模型）。可传新的 task 指令让下级从已有上下文继续。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "delegation_id": {
                    "type": "string",
                    "description": "要继续的委托 id。",
                },
                "task": {
                    "type": "string",
                    "description": "新的补充指令（可选）。不传则沿用原任务，从已有上下文继续。",
                },
                "return_to_model_id": {
                    "type": "string",
                    "description": "继续委托完成后结果返回给谁（可选）。不传则默认返回原委托者。",
                },
                "wait_seconds": {
                    "type": "integer",
                     "description": "下级思考超时（秒），范围 1-600。",
                 },
             },
             "required": ["delegation_id"],
         },
     }
 }

INSPECT_DELEGATION_TOOL = {
    "type": "function",
    "function": {
        "name": "inspect_delegation",
        "description": (
            "深入查看某个委托的具体执行过程：目标专家/主管在黑板上的思考、工具执行结果、"
            "最终回复与对话记录（按 model_id 过滤）。用于了解下级究竟做了什么、进行到哪一步、"
            "是否在空转或重复调用工具。比 query_delegation 更详细（能看到过程而非仅状态摘要）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "delegation_id": {
                    "type": "string",
                    "description": "要深入查看的委托 id（来自 delegate_task 的结果或进度汇报）。",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回的思考/回复条数（默认 20，范围 1-50）。",
                },
                "max_len": {
                    "type": "integer",
                    "description": "每条内容的截取长度（字符，默认 500，范围 100-2000）。",
                },
            },
            "required": ["delegation_id"],
        },
    }
}

READ_CONTEXT_TOOL = {
    "type": "function",
    "function": {
        "name": "read_context",
        "description": (
            "读取黑板对话记忆的指定轮次范围（默认近 10 轮）。"
            "可传 round_start/round_end 自行决定读取 x 轮到 y 轮的记忆；"
            "设置后后续上下文构建默认按该范围读取。返回内容按 context_limit 截取。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "round_start": {
                    "type": "integer",
                    "description": "起始轮次（可选，默认近 10 轮起点）。",
                },
                "round_end": {
                    "type": "integer",
                    "description": "结束轮次（可选，默认最新轮）。",
                },
                "context_limit": {
                    "type": "integer",
                    "description": "返回文本截取长度（可选，默认 3000，范围 500-10000）。",
                },
            },
        },
    }
}

QUERY_TOOL_DETAILS_TOOL = {
    "type": "function",
    "function": {
        "name": "query_tool_details",
        "description": (
            "查询某个工具的完整定义（参数、描述、用法）。"
            "系统中只有常用工具附带了完整参数定义，其余工具仅列出名称。"
            "使用此工具获取非核心工具的参数详情后，才能正确调用该工具。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tool_name": {
                    "type": "string",
                    "description": "要查询的工具名称",
                },
            },
            "required": ["tool_name"],
        },
    },
}


NARROW_MY_TOOLS_TOOL = {
    "type": "function",
    "function": {
        "name": "narrow_my_tools",
        "description": (
            "收窄本轮自己可见的工具范围（自限，只能减不能加）。"
            "以用户在编排页设置的工具权限为最高标准：你列出的工具超出用户范围的部分会被自动忽略，"
            "最终生效 = 用户允许 ∩ 你申请的子集。你无法通过此工具获得原本没有的工具。"
            "适用于进入敏感任务前主动降权（如只读调研时只留读文件/搜索）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keep_only": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "本轮只保留的工具名列表（必须非空，至少保留 1 个）。",
                    "minItems": 1,
                },
                "reason": {
                    "type": "string",
                    "description": "收窄原因（可选，如“只读调研，主动去掉写工具”）。",
                },
            },
            "required": ["keep_only"],
        },
    },
}


RESET_MY_TOOLS_TOOL = {
    "type": "function",
    "function": {
        "name": "reset_my_tools",
        "description": (
            "恢复自己可见的工具范围到用户设置的默认值（取消 narrow_my_tools 的自限）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
}


REQUEST_MODE_CHANGE_TOOL = {
    "type": "function",
    "function": {
        "name": "request_mode_change",
        "description": (
            "请求切换执行模式。\n"
            "- plan/edit/yolo/control: 切换工作模式，需用户确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "请求切换模式的原因",
                },
                "suggested_mode": {
                    "type": "string",
                    "description": "建议的目标模式",
                    "enum": ["plan", "edit", "yolo", "control"],
                },
            },
            "required": ["reason", "suggested_mode"],
        },
    },
}


SET_MEMORY_FOCUS_TOOL = {
    "type": "function",
    "function": {
        "name": "set_memory_focus",
        "description": (
            "设置当前任务的记忆检索配比。按主题分配检索权重，后续每轮 prompt 中的"
            "历史事件会按此比例从各主题检索：权重决定每个主题分到的记忆条数（不是给相关性分数打折）。"
            "例如 coding=0.7, architecture=0.2, experience=0.1 会按约 7:2:1 条数注入三个主题的历史事件。"
            "mix 传空对象或 reset=true 可清除焦点，恢复普通检索。"
            "注意：焦点持续到本任务结束，会对后续每轮增加少量检索开销。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "mix": {
                    "type": "object",
                    "description": "主题及其权重，如 {\"coding\": 0.7, \"architecture\": 0.2}；权重需在 0~1 之间，最多 5 个主题，传空对象表示清除焦点",
                    "additionalProperties": {"type": "number", "minimum": 0, "maximum": 1},
                    "minProperties": 0,
                    "maxProperties": 5,
                },
                "reset": {
                    "type": "boolean",
                    "description": "可选，true 表示清除当前记忆焦点（此时 mix 可传空对象）",
                },
            },
            "required": ["mix"],
        },
    },
}


ASK_USER_INTENT_TOOL = {
    "type": "function",
    "function": {
        "name": "ask_user_intent",
        "description": (
            "向用户提问并获取选择。当你不确定用户的具体意图、偏好或选择时使用。"
            "提供你猜测的几个选项让用户选择，用户也可以输入自定义答案。"
            "例如：「你想让我重构哪个模块？」附带选项 [认证模块, 数据库层, API路由]"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "要问用户的问题",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "猜测的选项列表（2-5个），用户可以选择其中一个或输入自定义答案",
                    "minItems": 2,
                    "maxItems": 5,
                },
                "context": {
                    "type": "string",
                    "description": "可选。为什么需要问这个问题的背景说明",
                },
            },
            "required": ["question", "options"],
        },
    },
}


@dataclass
class ThinkingTaskContext:
    """一次连续思考循环的任务上下文。"""

    task_id: str
    loop_goal: str
    origin_model_id: str
    return_to_model_id: str = ""
    return_to_session_id: str = ""
    caller_tier: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ThinkingControlDecision:
    """模型对当前思考循环的控制决策。"""

    should_continue: bool = True
    wait_seconds: Optional[int] = None
    reason: str = ""
    result_summary: str = ""
    failed: bool = False
    delegations: List[Dict[str, Any]] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

# @link:block FnModulesThinkingCoreControlToolsFromPayload_9a2c09 = Structure
    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "ThinkingControlDecision":
        import math as _math

        def _parse_bool(raw: Any, default: bool) -> bool:
            if raw is None:
                return default
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, str):
                low = raw.strip().lower()
                if low in ("false", "0", "no"):
                    return False
                if low in ("true", "1", "yes"):
                    return True
            return bool(raw)

        wait_seconds = payload.get("wait_seconds")
        if wait_seconds is not None:
            try:
                if isinstance(wait_seconds, bool):
                    wait_seconds = None
                else:
                    fw = float(wait_seconds)
                    wait_seconds = max(1, min(600, int(fw))) if _math.isfinite(fw) and fw > 0 else None
            except (TypeError, ValueError, OverflowError):
                wait_seconds = None
        return cls(
            should_continue=_parse_bool(payload.get("continue", True), True),
            wait_seconds=wait_seconds,
            reason=str(payload.get("reason", "") or ""),
            result_summary=str(payload.get("result_summary", "") or ""),
            failed=_parse_bool(payload.get("failed", False), False),
            delegations=list(payload.get("delegations", []) or []),
            raw=dict(payload),
        )


SPAWN_AGENT_TOOL = {
    "type": "function",
    "function": {
        "name": "spawn_agent",
        "description": (
            "从角色模板创建 1~5 个持久化连续角色实例（自动中文序号命名，如实现专家一号、二号、三号）。"
            "每个实例拥有独立对话框与独立长期记忆，且归属当前调用者（主管只能管理自己创建的专家）。"
            "若同时传入 task，则创建后立即启动执行并挂起等待；不传 task 则仅创建待命实例。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "template_key": {
                    "type": "string",
                    "description": "角色模板名（从可委托主管/专家列表选择，如 code_writer / tester / code_supervisor）。",
                },
                "count": {
                    "type": "integer",
                    "description": "要创建的实例数量（1-5，默认 1）。",
                },
                "display_name": {
                    "type": "string",
                    "description": "可选，自定义展示名（仅 count=1 时生效；否则自动按 一号/二号/三号 命名）。",
                },
                "task": {
                    "type": "string",
                    "description": "可选，创建后立即派发的初始任务（仅 count=1 时自动执行并挂起等待）。",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "下级思考超时（秒），范围 1-600，默认 300。",
                },
                "workdir": {
                    "type": "string",
                    "description": "可选，工作区绝对路径。",
                },
                "persistence_scope": {
                    "type": "string",
                    "description": "可选：persistent（默认，跨会话窗口与换模型持久延续）或 session（仅限当前会话）。",
                    "enum": ["persistent", "session"],
                },
            },
            "required": ["template_key"],
        },
    },
}

LIST_AGENTS_TOOL = {
    "type": "function",
    "function": {
        "name": "list_agents",
        "description": (
            "查看当前调用者名下已创建的全部连续角色实例（名称、instance_id、模板、状态、最近任务与摘要、消息数、是否有断点）。"
            "只能看到自己创建的下级实例，确保树状协作边界清晰。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "template_key": {
                    "type": "string",
                    "description": "可选，按角色模板筛选。",
                },
                "include_archived": {
                    "type": "boolean",
                    "description": "可选，是否包含已归档实例（默认 false）。",
                },
                "scope": {
                    "type": "string",
                    "description": "可选：all（默认，包含跨会话持久实例）或 current_session（仅当前会话）。",
                    "enum": ["all", "current_session"],
                },
            },
        },
    },
}

TALK_TO_AGENT_TOOL = {
    "type": "function",
    "function": {
        "name": "talk_to_agent",
        "description": (
            "与自己创建的某个连续角色实例对话：可派发新任务、追问细节、纠正方向或分享心得。"
            "对话会写入该实例专属对话框，唤醒时它能看到自己之前的往来记忆与长期经验。"
            "mode='task'（默认）会在实例空闲/失败时唤醒执行并等待结果；mode='note' 仅投递心得/提醒到对方收件箱，不打断正在运行的任务。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "instance_id": {
                    "type": "string",
                    "description": "目标实例 ID（来自 spawn_agent 或 list_agents，如 impl_expert_002）。",
                },
                "message": {
                    "type": "string",
                    "description": "要发送的任务指令、追问或心得内容。",
                },
                "mode": {
                    "type": "string",
                    "description": "task=派发/对话并唤醒等待结果（默认）；note=仅留言/分享心得不强制唤醒。",
                    "enum": ["task", "note"],
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "mode='task' 时的超时上限（秒），范围 1-600，默认 300。",
                },
                "workdir": {
                    "type": "string",
                    "description": "可选，覆盖工作区绝对路径。",
                },
            },
            "required": ["instance_id", "message"],
        },
    },
}

INSPECT_AGENT_TOOL = {
    "type": "function",
    "function": {
        "name": "inspect_agent",
        "description": (
            "查看自己创建的某个角色实例的专属对话框历史、实时状态、最近任务摘要与是否保留断点。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "instance_id": {
                    "type": "string",
                    "description": "目标实例 ID（来自 spawn_agent 或 list_agents）。",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回的专属对话消息条数（默认 20，范围 1-50）。",
                },
                "max_len": {
                    "type": "integer",
                    "description": "每条消息最大字符数（默认 600，范围 100-2000）。",
                },
            },
            "required": ["instance_id"],
        },
    },
}

RESUME_AGENT_TOOL = {
    "type": "function",
    "function": {
        "name": "resume_agent",
        "description": (
            "让处于失败/中断态的自己名下实例，带着原有断点记忆（已完成工具结果）和专属对话框记忆继续执行。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "instance_id": {
                    "type": "string",
                    "description": "要续跑的实例 ID。",
                },
                "instruction": {
                    "type": "string",
                    "description": "可选，续跑时的补充指令；不传则沿用上一次任务继续。",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "超时上限（秒），范围 1-600，默认 300。",
                },
            },
            "required": ["instance_id"],
        },
    },
}


# ── 门面注册（供 security_system 取用，避免其 import 本模块）──────────────
# security_system 需要这些工具 schema 来决定「该 tier+mode 可见哪些控制工具」。
# 通过端口暴露，security_system 只依赖 infra，反向 import 边消失。
_CONTROL_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "continue_thinking": CONTINUE_THINKING_TOOL,
    "query_tool_details": QUERY_TOOL_DETAILS_TOOL,
    "delegate_task": DELEGATE_TASK_TOOL,
    "delegate_pipeline": DELEGATE_PIPELINE_TOOL,
    "stop_task": STOP_TASK_TOOL,
    "create_agent": CREATE_AGENT_TOOL,
    "update_persona": UPDATE_PERSONA_TOOL,
    "spawn_agent": SPAWN_AGENT_TOOL,
    "list_agents": LIST_AGENTS_TOOL,
    "talk_to_agent": TALK_TO_AGENT_TOOL,
    "inspect_agent": INSPECT_AGENT_TOOL,
    "resume_agent": RESUME_AGENT_TOOL,
    "request_skill": REQUEST_SKILL_TOOL,
    "list_skills": LIST_SKILLS_TOOL,
    "stop_skill": STOP_SKILL_TOOL,
    "request_mode_change": REQUEST_MODE_CHANGE_TOOL,
    "ask_user_intent": ASK_USER_INTENT_TOOL,
    "query_delegation": QUERY_DELEGATION_TOOL,
    "resume_delegation": RESUME_DELEGATION_TOOL,
    "inspect_delegation": INSPECT_DELEGATION_TOOL,
    "read_context": READ_CONTEXT_TOOL,
    "narrow_my_tools": NARROW_MY_TOOLS_TOOL,
    "reset_my_tools": RESET_MY_TOOLS_TOOL,
    "set_memory_focus": SET_MEMORY_FOCUS_TOOL,
}


class _ControlToolsProvider:
# @link:block FnModulesThinkingCoreControlToolsGetControlTools_b2d00b = Structure
    def get_control_tools(self) -> Dict[str, Dict[str, Any]]:
        return _CONTROL_TOOL_SCHEMAS


# @link:block FnModulesThinkingCoreControlToolsRegisterControlToolsPort_393e69 = Structure
def _register_control_tools_port() -> None:
    """登记控制类工具端口（只依赖 infra.ports，不 import 门面——避免与门面成环）。"""
    try:
        from infra import ports as _ports
        _ports.register("thinking.control_tools", _ControlToolsProvider())
    except Exception as e:
        logger.warning(f"端口注册失败 thinking.control_tools: {e}", exc_info=True)


_register_control_tools_port()
