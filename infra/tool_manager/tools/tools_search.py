"""
工具搜索 — Hybrid（精确/前缀 + BM25 词频 + 中英领域同义词扩展 + RRF 融合 + Top-K 裁剪）
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Set, Tuple

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("tools_search")

_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]{1,2}")

# 中英领域同义词概念组（离线零依赖解决“换同义词搜不到长尾工具”的痛点）
_SYNONYM_GROUPS: Tuple[Tuple[str, ...], ...] = (
    ("git", "commit", "diff", "status", "branch", "代码", "提交", "改动", "版本"),
    ("web", "http", "url", "fetch", "search", "crawl", "网页", "搜索", "抓取", "联网", "查资料"),
    ("exec", "shell", "bash", "cmd", "command", "script", "terminal", "终端", "命令", "脚本", "运行"),
    ("read", "write", "edit", "file", "dir", "directory", "tree", "文件", "目录", "读取", "编辑"),
    ("knowledge", "doc", "docs", "rag", "kb", "文档", "知识", "知识库"),
    ("memory", "event", "recall", "causal", "graph", "记忆", "回忆", "因果", "事件"),
    ("calc", "math", "expr", "sum", "avg", "计算", "算术", "数学"),
    ("screen", "window", "ui", "vision", "screenshot", "屏幕", "截图", "窗口", "界面", "视觉"),
    ("mcp", "server", "plugin", "extension", "插件", "扩展", "服务"),
    ("todo", "task", "plan", "schedule", "待办", "任务", "计划", "日程"),
    ("security", "audit", "permission", "safe", "安全", "审计", "权限"),
)

_SYNONYM_LOOKUP: Dict[str, Set[str]] = {}
for _grp in _SYNONYM_GROUPS:
    _s = set(_grp)
    for _tok in _grp:
        _SYNONYM_LOOKUP.setdefault(_tok, set()).update(_s)


# @link:block FnInfraToolManagerToolsToolsSearchTokenize_60a101 = Structure
def _tokenize(text: str) -> List[str]:
    """中英混合分词（拆 camelCase/snake_case 英文词 + 中文 1~2 字切分）。"""
    if not text:
        return []
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", text).replace("_", " ").replace("-", " ")
    raw = _TOKEN_RE.findall(spaced.lower())
    out: List[str] = []
    for tok in raw:
        out.append(tok)
        # 英文词保持原词；中文双字同时保留单字以提升召回
        if len(tok) == 2 and "\u4e00" <= tok[0] <= "\u9fff":
            out.append(tok[0])
            out.append(tok[1])
    return out


# @link:block FnInfraToolManagerToolsToolsSearchExpandQueryTokens_60a102 = Structure
def _expand_query_tokens(keyword: str) -> Tuple[List[str], Set[str]]:
    """返回 (原始查询词列表, 扩展同义词集合)。"""
    raw_tokens = _tokenize(keyword)
    expanded: Set[str] = set(raw_tokens)
    kw_low = keyword.lower().strip()
    if kw_low in _SYNONYM_LOOKUP:
        expanded.update(_SYNONYM_LOOKUP[kw_low])
    for tok in raw_tokens:
        if tok in _SYNONYM_LOOKUP:
            expanded.update(_SYNONYM_LOOKUP[tok])
    # 也匹配中文多字短语子串（如“查一下网页”命中“网页”）
    for key, syns in _SYNONYM_LOOKUP.items():
        if len(key) >= 2 and key in kw_low:
            expanded.update(syns)
    return raw_tokens, expanded


# @link:block FnInfraToolManagerToolsToolsSearchScoreTools_60a103 = Structure
def _hybrid_rank_tools(
    candidates: List[Tuple[str, Dict[str, Any]]],
    keyword: str,
) -> List[Tuple[float, str, Dict[str, Any]]]:
    """融合精确/前缀信号 + BM25 词频 + 同义词概念匹配（RRF 排序）。"""
    kw = keyword.lower().strip()
    raw_tokens, expanded_tokens = _expand_query_tokens(kw)
    n_docs = max(1, len(candidates))

    # 预计算每条工具的 token 集合与文档频次 DF
    doc_tokens: Dict[str, List[str]] = {}
    df: Dict[str, int] = {}
    for name, info in candidates:
        tags = " ".join(str(t) for t in (info.get("tags") or []))
        blob = f"{name} {name} {info.get('description', '')} {tags}"
        toks = _tokenize(blob)
        doc_tokens[name] = toks
        for u in set(toks):
            df[u] = df.get(u, 0) + 1

    avg_dl = sum(len(v) for v in doc_tokens.values()) / n_docs or 1.0
    k1, b = 1.5, 0.75

    lexical_scores: List[Tuple[float, str]] = []
    semantic_scores: List[Tuple[float, str]] = []

    for name, info in candidates:
        name_l = name.lower()
        desc_l = str(info.get("description", "")).lower()

        # 路 1：精确 / 前缀 / 子串
        lex = 0.0
        if kw == name_l:
            lex += 10.0
        elif name_l.startswith(kw):
            lex += 6.0
        elif kw in name_l:
            lex += 4.0
        if kw in desc_l:
            lex += 2.0
        for tok in raw_tokens:
            if len(tok) >= 2:
                if tok in name_l:
                    lex += 1.5
                elif tok in desc_l:
                    lex += 0.6

        # 路 2：BM25 + 中英领域同义词概念覆盖
        toks = doc_tokens[name]
        dl = len(toks) or 1
        tf_map: Dict[str, int] = {}
        for t in toks:
            tf_map[t] = tf_map.get(t, 0) + 1

        sem = 0.0
        for q_tok in expanded_tokens:
            tf = tf_map.get(q_tok, 0)
            if tf <= 0:
                continue
            idf = math.log(1.0 + (n_docs - df.get(q_tok, 0) + 0.5) / (df.get(q_tok, 0) + 0.5))
            weight = 1.5 if q_tok in raw_tokens else 0.9
            sem += weight * idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avg_dl))

        if lex > 0:
            lexical_scores.append((lex, name))
        if sem > 0:
            semantic_scores.append((sem, name))

    lexical_scores.sort(key=lambda x: x[0], reverse=True)
    semantic_scores.sort(key=lambda x: x[0], reverse=True)

    rrf_k = 60.0
    fused: Dict[str, float] = {}
    for rank, (_, name) in enumerate(lexical_scores, start=1):
        fused[name] = fused.get(name, 0.0) + 1.2 / (rrf_k + rank)
    for rank, (_, name) in enumerate(semantic_scores, start=1):
        fused[name] = fused.get(name, 0.0) + 1.0 / (rrf_k + rank)

    info_map = dict(candidates)
    ranked = [
        (round(score, 6), name, info_map[name])
        for name, score in fused.items()
        if score > 0
    ]
    ranked.sort(key=lambda x: (-x[0], x[1]))
    return ranked


# @link:block CovInfraToolManagerToolsToolsSearchToolsSearch = Guard · Retrieve
@ToolRegistry.register(
    "tools_search",
    description=(
        "Hybrid 搜索系统中所有可用工具（包括内置工具、MCP 与插件工具）。"
        "支持精确/BM25/中英同义词融合排序、按类别/风险等级/来源/命名空间过滤及 Top-K 裁剪。"
    ),
    params={
        "keyword": "可选，搜索关键词或意图描述，支持中英文同义词匹配",
        "category": "可选，按类别过滤：query / mutation / admin",
        "risk_level": "可选，按风险等级过滤：LOW / MEDIUM / HIGH",
        "source": "可选，按来源过滤：builtin / plugin / dynamic / mcp",
        "namespace": "可选，按工具名前缀或标签命名空间过滤（如 git / memory / mcp）",
        "top_k": "可选，返回条数上限（默认 10；传 0 返回全部匹配）",
    },
    risk_level="LOW",
    category="query",
    tags=["system"],
    core=True,
)
def tools_search(
    keyword: str = "",
    category: str = "",
    risk_level: str = "",
    source: str = "",
    namespace: str = "",
    top_k: int = 10,
) -> Dict[str, Any]:
    """Hybrid 搜索已注册的工具（RRF 融合 + Top-K 防上下文膨胀）。"""
    all_tools = ToolRegistry.list_tools()
    ns_l = (namespace or "").lower().strip()
    filtered: List[Tuple[str, Dict[str, Any]]] = []

    for name, info in all_tools.items():
        if category and info.get("category", "") != category:
            continue
        if risk_level and info.get("risk_level", "") != risk_level:
            continue
        if source and info.get("source", "") != source:
            continue
        if ns_l:
            tags = [str(t).lower() for t in (info.get("tags") or [])]
            if not name.lower().startswith(ns_l) and ns_l not in tags:
                continue
        filtered.append((name, info))

    kw = (keyword or "").strip()
    if kw:
        ranked = _hybrid_rank_tools(filtered, kw)
    else:
        ranked = [(0.0, name, info) for name, info in sorted(filtered, key=lambda x: x[0])]

    total_matched = len(ranked)
    try:
        k = int(top_k)
    except (TypeError, ValueError):
        k = 10
    if k > 0:
        ranked = ranked[:k]

    results = []
    for score, name, info in ranked:
        try:
            params = list((info.get("params") or {}).keys())
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            params = []
        results.append({
            "name": name,
            "description": info.get("description", ""),
            "category": info.get("category", ""),
            "risk_level": info.get("risk_level", ""),
            "source": info.get("source", ""),
            "params": params,
            "core": bool(info.get("core", False)),
            "score": score,
        })

    return {
        "success": True,
        "count": len(results),
        "total_matched": total_matched,
        "tools": results,
    }
