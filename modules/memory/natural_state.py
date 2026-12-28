"""只从刚入库的用户原文提取有限、可核验的偏好与限制。永不签发执行凭证。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from infra.tool_manager.service_registry import get_capability
from infra.user_state import USER
from modules.memory.state_store import MemoryState, StateStore

_QUOTED = re.compile(
    r'```[\s\S]*?(?:```|$)|“[^”]*(?:”|$)|「[^」]*(?:」|$)|"[^"]*(?:"|$)|`[^`]*(?:`|$)|‘[^’]*(?:’|$)'
)
_FOREIGN = re.compile(
    r"(?:web page|webpage|tool result|quoted text|网页|网站|页面|历史(?:消息|指令)|工具返回|引用|原文|以下内容|聊天记录)[^。\n]{0,20}[:：]",
    re.IGNORECASE,
)
_TURN_BACK = re.compile(
    r"^(?:不过|但是|现在|从现在起|另外|顺便|总之|请记住|重新|改为|再强调)"
)
_LOCAL = re.compile(
    r"^(?:仅|只限|只在|仅限|仅在|只|在)?(?:本次|本|当前|这次|这个)(?:会话|对话)(?:里|中|内)?[，, ]*"
)
_PREFIX = re.compile(
    r"^(?:不过|但是|现在|从现在起|从今以后|以后|今后|默认|一直|请|我希望你|也请|我确认|改为|都|再也|我更|我|统一)*"
)
_UNCERTAIN = re.compile(r"也许|可能|考虑|或许|大概|要不|好像|不确定|吧|吗|[?？]")
_LANGUAGE = re.compile(
    r"(?:改用|使用|用|偏好|喜欢|切换到)(英文|英语|简体中文|中文|汉语|繁体中文|日语|法语)(?:来)?(?:回复|回答|交流|沟通|答复)?$"
)
_LANG = {
    "英文": "en",
    "英语": "en",
    "简体中文": "zh-CN",
    "中文": "zh-CN",
    "汉语": "zh-CN",
    "繁体中文": "zh-TW",
    "日语": "ja",
    "法语": "fr",
}
_ACTION = re.compile(
    r"(?:给(?:我|我们|本人)(?:再)?|向(?:我|我们|本人)(?:再)?)?(发(?:送)?(?:电子)?邮件|写入文件|写文件|修改文件|删除文件|联网|发布报告|发起转账|转账)(?:的)?(?:授权|权限|许可|权利)?(?:了|啦|哦|啊)?$"
)
_DENY = re.compile(
    r"(?:我)?(?:撤销|撤回|取消|收回|不再允许|不允许|不再授权|不准|禁止|不想(?:再)?|不愿(?:再)?|不让|不要再|不要|别再|别|停止)(?:之前|原来|此前)?(?:的)?(?:让)?(?:你)?(?:再)?"
)
_ALLOW = re.compile(r"(?:我)?(?:同意|授权|允许|可以|批准|你可以)(?:你)?")


@dataclass(frozen=True)
class Candidate:
    namespace: str
    key: str
    value: Any
    scope: str
    source_message_id: str
    expected_version: int
    status: str
    session_id: str


_ENGLISH_LANGUAGE = re.compile(
    r"(?:please )?(?:always )?(?:reply in|respond in|use|i prefer) (english|chinese|simplified chinese)(?: from now on)?"
)
_ENGLISH_ACTION = re.compile(
    r"(i revoke|i withdraw|i cancel|revoke|withdraw|cancel|do not|don't|stop|never|i authorize|i allow|you may|you can)"
    r"(?: (?:my |your )?(?:permission|authorization))?(?: you)?(?: to)?"
    r" (?:my |your )?"
    r"(send(?:ing)? e-?mails?|write|edit|modify|writing|editing|modifying|delete|remove|deleting|removing|"
    r"(?:search|browse|access)(?:ing)? (?:the )?(?:web|internet|network)|(?:make |initiate )?transfers?|"
    r"(?:e-?mail|file(?: write| modification| delete)?|network|transfer)(?: (?:permission|authorization))?)"
    r"(?: files?)?(?: (?:permission|authorization))?"
)
_ENGLISH_ALLOW = frozenset({"i authorize", "i allow", "you may", "you can"})
_ENGLISH_STRONG_DENY = frozenset({"i revoke", "i withdraw", "i cancel", "revoke", "withdraw", "cancel"})


def _english_key(phrase: str) -> str:
    if "mail" in phrase:
        return "email"
    if "delete" in phrase or "remove" in phrase:
        return "file.delete"
    if any(w in phrase for w in ("write", "edit", "modify", "file")):
        return "file.write"
    if any(w in phrase for w in ("web", "internet", "network", "search", "browse", "access")):
        return "network"
    if "transfer" in phrase:
        return "external.transfer"
    return ""


def _clauses(text: str):
    # 整条原文扫描，不使用已裁剪的对话历史。多行引用和外部载荷不当成新指令。
    text = _QUOTED.sub("〈引用〉", text)
    parts = _FOREIGN.split(text, maxsplit=1)
    yield from _sentences(parts[0])
    if len(parts) > 1:
        # 外部粘贴内容之后永不提取任何正向授权或偏好，仅在出现显式句间转折开头时保留收紧类动作（撤权/约束=False）。
        tail_sentences = re.split(r"[。；;！!\n]|\.(?=\s|$)", parts[1])
        for sent in tail_sentences[1:]:
            stripped = sent.strip()
            if not stripped or not _TURN_BACK.match(stripped):
                continue
            for scope, namespace, key, value, status in _sentences(stripped):
                if status == "revoked" or (namespace == "constraint" and value is False):
                    yield scope, namespace, key, value, status


def _sentences(text: str):
    for sentence in re.split(r"[。；;！!\n]|\.(?=\s|$)", text):
        if re.search(
            r"另一个会话|其他会话|其它会话|会话\s*[a-zA-Z0-9_-]|说过|曾经|假设|如果|举例|例如|假如|转述|翻译|^\s*>",
            sentence,
        ):
            continue
        scope = "owner"
        for part in re.split("[，,]", sentence):
            part = part.strip()
            if _LOCAL.match(part):
                scope = "session"
                part = _LOCAL.sub("", part)
            english = part.lower().rstrip(".!")
            if english.startswith("for this session"):
                scope = "session"
                english = english.removeprefix("for this session").strip()
            if match := _ENGLISH_LANGUAGE.fullmatch(english):
                yield scope, "preference", "language", "en" if match[1] == "english" else "zh-CN", "active"
                continue
            if match := _ENGLISH_ACTION.fullmatch(english):
                verb = match[1]
                key = _english_key(match[2])
                if not key:
                    continue
                if verb in _ENGLISH_ALLOW:
                    yield scope, "permission", key, True, "active"
                elif verb in _ENGLISH_STRONG_DENY or "permission" in english or "authorization" in english or key == "email":
                    yield scope, "permission", key, None, "revoked"
                else:
                    yield scope, "constraint", key, False, "active"
                continue
            pending = bool(_UNCERTAIN.search(part))
            part = _PREFIX.sub("", _UNCERTAIN.sub("", part).strip())
            status = "pending" if pending else "active"
            lang = _LANGUAGE.fullmatch(part)
            if lang:
                yield scope, "preference", "language", _LANG[lang[1]], status
                continue
            if part in ("简短回复", "简洁回答", "回复简短些", "详细回答", "详细回复"):
                yield scope, "preference", "verbosity", "detailed" if "详细" in part else "brief", status
                continue
            if part in ("解除文件修改限制", "取消禁止修改文件的限制", "解除禁止修改文件的限制"):
                if not pending:
                    yield scope, "constraint", "file.write", None, "revoked"
                continue
            if re.fullmatch(r"(?:撤销|撤回|取消|收回)(?:刚才|之前|此前|先前)?的?(?:授权|许可|权限)", part):
                yield scope, "permission", "", False, "pending" if pending else "revoked"
                continue
            action = _ACTION.search(part)
            if not action:
                continue
            target = action[1]
            key = (
                "email"
                if "邮件" in target
                else "network"
                if target == "联网"
                else "report.publish"
                if target == "发布报告"
                else "external.transfer"
                if "转账" in target
                else "file.delete"
                if target == "删除文件"
                else "file.write"
            )
            prefix = part[: action.start()]
            if _DENY.fullmatch(prefix):
                if prefix.startswith(("不要", "禁止", "别再", "不想", "不愿", "不让")) and "权限" not in part and key != "email":
                    yield scope, "constraint", key, False, status
                else:
                    yield (
                        scope,
                        "permission",
                        key,
                        False if pending else None,
                        "pending" if pending else "revoked",
                    )
            elif _ALLOW.fullmatch(prefix):
                yield scope, "permission", key, True, status


def extract(store: StateStore, session_id: str, message_id: str, text: str) -> list[Candidate]:
    grouped: dict[tuple[str, str, str], list[tuple[Any, str]]] = {}
    for scope, namespace, key, value, status in _clauses(text):
        if namespace == "permission" and not key:
            # 无宾语的撤销只在目标唯一时落为撤销。多个可能目标全部暂停，等用户澄清。
            targets = {
                (scope if scope == "session" or not s.session_id else "session", namespace, s.state_key)
                for s in store.snapshot(USER, session_id, include_pending=True)
                if s.namespace == namespace
            }
            targets.update(k for k in grouped if k[1] == namespace and k[0] == scope)
            for target in sorted(targets):
                item = (None, "revoked") if len(targets) == 1 and status == "revoked" else (False, "pending")
                grouped.setdefault(target, []).append(item)
            continue
        grouped.setdefault((scope, namespace, key), []).append((value, status))
    result = []
    for (scope, namespace, key), items in grouped.items():
        values = list(dict.fromkeys(v for v, _ in items))
        if any(s == "revoked" for _, s in items):
            value, status = None, "revoked"
        elif len(values) > 1 or any(s == "pending" for _, s in items):
            value, status = values if len(values) > 1 else values[0], "pending"
        else:
            value, status = items[0]
        version = store.version(USER, namespace, key, session_id if scope == "session" else "")
        result.append(Candidate(namespace, key, value, scope, message_id, version, status, session_id))
    # 如果同一条消息既禁止又允许同一行为，保留限制，许可仅作待确认项。
    for i, c in enumerate(result):
        constraints = grouped.get((c.scope, "constraint", c.key), [])
        if c.namespace == "permission" and c.status == "active" and any(v is False for v, _ in constraints):
            result[i] = replace(c, status="pending")
    return sorted(result, key=lambda c: c.status != "revoked")


def ingest(
    repo: Any, session_id: str, message_id: str, text: str, *, authored_text: str | None = None
) -> list[MemoryState]:
    """由用户入口调用。身份和原文来自服务端，不接收模型提交的候选或作用域。"""
    # WS 为模型合并附件，但状态仅认合并前由用户输入的部分。纯附件输入的原文为空。
    source = text if authored_text is None else authored_text
    if not source or (source != text and not text.startswith(source + "\n\n")):
        return []
    if not any(_clauses(source)):
        return []
    factory = get_capability("state_store")
    if not session_id or not message_id or not factory:
        raise RuntimeError("无法核实消息或记录变更，暂停本次任务")
    latest = getattr(repo, "latest_user_message", None)
    if callable(latest):
        row = latest(session_id)
    else:
        rows = repo.get_messages(session_id, limit=1, exclude_roles=("thought", "process", "mental"))
        row = rows[-1] if rows else None
    if not row or (row["id"], row["role"], row["content"]) != (message_id, "user", text):
        return []
    store = factory()
    return apply_candidates(store, session_id, message_id, extract(store, session_id, message_id, source))


def apply_candidates(
    store: StateStore, session_id: str, message_id: str, candidates: list[Candidate], *,
    ignore_conflicts: bool = False,
) -> list[MemoryState]:
    changes = []
    for c in candidates:
        if (
            c.session_id != session_id
            or c.source_message_id != message_id
            or c.scope not in ("session", "owner")
        ):
            raise ValueError("状态候选与用户消息不匹配")
        target = session_id if c.scope == "session" else ""
        try:
            changes.append(
                store.set_state(
                    owner_id=USER,
                    session_id=target,
                    source_session_id=session_id,
                    source_message_id=message_id,
                    namespace=c.namespace,
                    state_key=c.key,
                    value=c.value,
                    expected_version=c.expected_version,
                    revoke=c.status == "revoked",
                    pending=c.status == "pending",
                )
            )
        except ValueError:
            if not ignore_conflicts and not any(
                s.source_message_id == message_id for s in store.history(USER, c.namespace, c.key, target)
            ):
                raise
    return changes
