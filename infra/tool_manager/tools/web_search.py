"""
网页搜索工具 — 多引擎自动 fallback

搜索链路（按优先级）：
0. API 搜索（Tavily / Exa / Bocha，需配置 Key，质量最高）
1. DuckDuckGo HTML 搜索（海外可访问时）
2. DuckDuckGo lite 搜索
3. DuckDuckGo 零点击 API
4. 搜狗搜索（国内主力，中文查询质量高）
5. 必应中国 cn.bing.com（国内可用，英文查询质量高）
6. 百度搜索（国内兜底，可能触发验证码）
"""
import re
import time
import asyncio
import requests
from typing import Dict, Any, List, Optional
from html.parser import HTMLParser

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("web_search")

SEARCH_TIMEOUT = 8
MAX_RETRIES = 1
_CONNECTIVITY_TIMEOUT = 3  # 连通性检测超时

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
}


# ── API 搜索 providers（抄 Cherry Studio：Tavily / Exa / Bocha）──
# Key 配置：环境变量或 settings，多个 Key 用逗号分隔自动轮换

_API_KEY_INDEX: Dict[str, int] = {}  # provider -> 下一个 Key 下标（轮换）


# @link:block FnInfraToolManagerToolsWebSearchGetApiKeys_15ff6e = Structure
def _get_api_keys(provider: str) -> List[str]:
    """取某 provider 的 Key 列表（逗号分隔，支持轮换）"""
    import os
    env_map = {
        "tavily": "TAVILY_API_KEY",
        "exa": "EXA_API_KEY",
        "bocha": "BOCHA_API_KEY",
    }
    raw = os.environ.get(env_map.get(provider, ""), "")
    if not raw:
        try:
            from config.settings import settings
            raw = getattr(settings, f"SEARCH_{provider.upper()}_KEY", "") or ""
        except (ImportError, TypeError, ValueError, KeyError, AttributeError, IndexError) as _swallowed_err:
            logger.debug(f"[_get_api_keys] ignored Exception: {_swallowed_err}")
    return [k.strip() for k in raw.split(",") if k.strip()]


# @link:block FnInfraToolManagerToolsWebSearchNextApiKey_f3e236 = Structure
def _next_api_key(provider: str) -> Optional[str]:
    """轮换取 Key（多 Key 防限流，抄 Cherry ApiKeyRotationState 思路）"""
    keys = _get_api_keys(provider)
    if not keys:
        return None
    idx = _API_KEY_INDEX.get(provider, 0) % len(keys)
    _API_KEY_INDEX[provider] = idx + 1
    return keys[idx]


# @link:block FnInfraToolManagerToolsWebSearchSearchTavily_418b69 = Structure
def _search_tavily(query: str, limit: int) -> List[Dict[str, str]]:
    """Tavily API 搜索（https://api.tavily.com/search）"""
    key = _next_api_key("tavily")
    if not key:
        return []
    resp = requests.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"query": query, "max_results": limit},
        timeout=SEARCH_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    out = []
    for i, r in enumerate(data.get("results", [])[:limit]):
        out.append({
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "snippet": r.get("content", "")[:500],
            "cite_id": f"[cite:{i + 1}]",
        })
    return out


# @link:block FnInfraToolManagerToolsWebSearchSearchExa_c1cd17 = Structure
def _search_exa(query: str, limit: int) -> List[Dict[str, str]]:
    """Exa API 搜索（https://api.exa.ai/search）"""
    key = _next_api_key("exa")
    if not key:
        return []
    resp = requests.post(
        "https://api.exa.ai/search",
        headers={"x-api-key": key, "Content-Type": "application/json"},
        json={"query": query, "numResults": limit, "contents": {"text": True}},
        timeout=SEARCH_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    out = []
    for i, r in enumerate(data.get("results", [])[:limit]):
        text = r.get("text", "") or ""
        out.append({
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "snippet": text[:500],
            "cite_id": f"[cite:{i + 1}]",
        })
    return out


# @link:block FnInfraToolManagerToolsWebSearchSearchBocha_b782bc = Structure
def _search_bocha(query: str, limit: int) -> List[Dict[str, str]]:
    """博查 Bocha API 搜索（https://api.bochaai.com/v1/web-search，国内中文质量好）"""
    key = _next_api_key("bocha")
    if not key:
        return []
    resp = requests.post(
        "https://api.bochaai.com/v1/web-search",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"query": query, "count": limit, "summary": True},
        timeout=SEARCH_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    # Bocha 返回格式：{"data": {"webPages": {"value": [...]}}}
    pages = data.get("data", {}).get("webPages", {}).get("value", []) or data.get("results", [])
    out = []
    for i, r in enumerate(pages[:limit]):
        out.append({
            "title": r.get("name", "") or r.get("title", ""),
            "url": r.get("url", ""),
            "snippet": (r.get("summary", "") or r.get("snippet", ""))[:500],
            "cite_id": f"[cite:{i + 1}]",
        })
    return out


# ── HTML 解析器（替代脆弱的正则） ──

class _DDGHTMLParser(HTMLParser):
    """解析 DuckDuckGo HTML 搜索结果"""

# @link:block FnInfraToolManagerToolsWebSearchInit_7b4797 = Structure
    def __init__(self):
        super().__init__()
        self.results: List[Dict[str, str]] = []
        self._current: Dict[str, str] = {}
        self._in_result_link = False
        self._in_snippet = False
        self._in_title = False
        self._depth = 0

# @link:block FnInfraToolManagerToolsWebSearchHandleStarttag_b23308 = Structure
    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        cls = attrs_dict.get("class", "")

        # 结果链接: <a class="result__a" href="...">
        if tag == "a" and "result__a" in cls:
            self._in_result_link = True
            href = attrs_dict.get("href", "")
            # DuckDuckGo 有时用 //duckduckgo.com/l/?uddg=... 重定向
            if "uddg=" in href:
                import urllib.parse
                parsed = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                href = parsed.get("uddg", [href])[0]
            self._current = {"url": href, "title": "", "snippet": ""}

        # 摘要: <a class="result__snippet"> 或 <td class="result-snippet">
        if tag == "a" and "result__snippet" in cls:
            self._in_snippet = True
        if tag == "td" and "result-snippet" in cls:
            self._in_snippet = True

# @link:block FnInfraToolManagerToolsWebSearchHandleEndtag_4aa647 = Structure
    def handle_endtag(self, tag):
        if tag == "a" and self._in_result_link:
            self._in_result_link = False
        if self._in_snippet and tag in ("a", "td"):
            self._in_snippet = False
            # 一条结果完成
            if self._current.get("url"):
                self.results.append(self._current)
                self._current = {}

# @link:block FnInfraToolManagerToolsWebSearchHandleData_bee6ec = Structure
    def handle_data(self, data):
        if self._in_result_link:
            self._current["title"] = self._current.get("title", "") + data
        if self._in_snippet:
            self._current["snippet"] = self._current.get("snippet", "") + data


class _DDGHTMLFallbackParser(HTMLParser):
    """解析 DuckDuckGo 主站 HTML（备用解析器）"""

# @link:block FnInfraToolManagerToolsWebSearchInit_fd3a89 = Structure
    def __init__(self):
        super().__init__()
        self.results: List[Dict[str, str]] = []
        self._current: Dict[str, str] = {}
        self._in_link = False
        self._in_snippet = False

# @link:block FnInfraToolManagerToolsWebSearchHandleStarttag_266c73 = Structure
    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        cls = attrs_dict.get("class", "")
        data_attrs = attrs_dict.get("data-testid", "")

        # 结果链接
        if tag == "a" and ("result__a" in cls or data_attrs == "result-title-a"):
            self._in_link = True
            href = attrs_dict.get("href", "")
            if "uddg=" in href:
                import urllib.parse
                parsed = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                href = parsed.get("uddg", [href])[0]
            self._current = {"url": href, "title": "", "snippet": ""}

        # 摘要
        if tag in ("span", "td", "div") and ("result__snippet" in cls or "snippet" in cls.lower()):
            self._in_snippet = True

# @link:block FnInfraToolManagerToolsWebSearchHandleEndtag_35d956 = Structure
    def handle_endtag(self, tag):
        if tag == "a" and self._in_link:
            self._in_link = False
        if self._in_snippet and tag in ("span", "td", "div"):
            self._in_snippet = False
            if self._current.get("url") and self._current.get("title"):
                self.results.append(self._current)
                self._current = {}

# @link:block FnInfraToolManagerToolsWebSearchHandleData_e7d6d8 = Structure
    def handle_data(self, data):
        if self._in_link:
            self._current["title"] = self._current.get("title", "") + data
        if self._in_snippet:
            self._current["snippet"] = self._current.get("snippet", "") + data


# @link:block FnInfraToolManagerToolsWebSearchParseHtmlResults_713d86 = Structure
def _parse_html_results(html: str, limit: int, parser_class=None) -> List[Dict[str, str]]:
    """用 HTML 解析器提取搜索结果；主解析器颗粒无收时用备用解析器兜底。"""
    parser = (parser_class or _DDGHTMLParser)()
    try:
        parser.feed(html)
    except (ValueError, TypeError, AttributeError, RuntimeError) as e:
        logger.debug(f"HTML 解析异常: {e}")
    results = parser.results
    # 只在默认解析器且 0 结果时兜底：显式 parser_class 是调用方的明确选择，
    # 不能被覆盖；fallback 更宽松，无条件使用会引入噪声结果。
    if not results and parser_class is None:
        try:
            fallback = _DDGHTMLFallbackParser()
            fallback.feed(html)
            results = fallback.results
            if results:
                logger.debug("[web_search] 主解析器无结果，备用解析器命中")
        except (ValueError, TypeError, AttributeError, KeyError) as e:
            logger.debug(f"备用 HTML 解析异常: {e}")
    return results[:limit]


# ── 正则 fallback（HTML 解析器失败时兜底） ──

# @link:block FnInfraToolManagerToolsWebSearchRegexParse_ada4ec = Structure
def _regex_parse(html: str, limit: int) -> List[Dict[str, str]]:
    """正则兜底解析"""
    results = []
    # 匹配结果链接
    links = re.findall(
        r'<a[^>]*class="result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
        html, re.DOTALL,
    )
    snippets = re.findall(
        r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>',
        html, re.DOTALL,
    )
    for i, (url, title) in enumerate(links[:limit]):
        if "uddg=" in url:
            import urllib.parse
            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            url = parsed.get("uddg", [url])[0]
        snippet = ""
        if i < len(snippets):
            snippet = re.sub(r"<[^>]+>", "", snippets[i]).strip()
        results.append({
            "title": re.sub(r"<[^>]+>", "", title).strip(),
            "url": url,
            "snippet": snippet,
        })
    return results


# ── 搜索后端 ──

# @link:block FnInfraToolManagerToolsWebSearchSearchDdgHtml_07b68c = Structure
def _search_ddg_html(query: str, limit: int) -> List[Dict[str, str]]:
    """DuckDuckGo HTML 搜索（主）"""
    resp = requests.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query, "b": ""},
        headers=_HEADERS,
        timeout=SEARCH_TIMEOUT,
        allow_redirects=True,
    )
    # 202 = 限流页面（无搜索结果），当作失败让 fallback 接管
    if resp.status_code == 202 or resp.status_code >= 400:
        raise requests.exceptions.HTTPError(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    results = _parse_html_results(resp.text, limit)
    if not results:
        results = _regex_parse(resp.text, limit)
    return results


# @link:block FnInfraToolManagerToolsWebSearchSearchDdgLite_5bb4d6 = Structure
def _search_ddg_lite(query: str, limit: int) -> List[Dict[str, str]]:
    """DuckDuckGo lite 搜索（备）"""
    resp = requests.post(
        "https://lite.duckduckgo.com/lite/",
        data={"q": query},
        headers=_HEADERS,
        timeout=SEARCH_TIMEOUT,
        allow_redirects=True,
    )
    if resp.status_code == 202 or resp.status_code >= 400:
        raise requests.exceptions.HTTPError(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    results = _parse_html_results(resp.text, limit)
    if not results:
        results = _regex_parse(resp.text, limit)
    return results


# @link:block FnInfraToolManagerToolsWebSearchSearchDdgApi_3a05f9 = Structure
def _search_ddg_api(query: str, limit: int) -> List[Dict[str, str]]:
    """DuckDuckGo 零点击 API（兜底）"""
    resp = requests.get(
        "https://api.duckduckgo.com/",
        params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
        headers=_HEADERS,
        timeout=SEARCH_TIMEOUT,
    )
    if resp.status_code == 202 or resp.status_code >= 400:
        raise requests.exceptions.HTTPError(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    data = resp.json()
    results = []
    if data.get("AbstractText"):
        results.append({
            "title": data.get("Heading", ""),
            "url": data.get("AbstractURL", ""),
            "snippet": data.get("AbstractText", ""),
        })
    for topic in data.get("RelatedTopics", [])[:limit]:
        if isinstance(topic, dict) and "Text" in topic:
            results.append({
                "title": topic.get("Text", "").split(" - ")[0][:80],
                "url": topic.get("FirstURL", ""),
                "snippet": topic.get("Text", ""),
            })
    return results[:limit]


# ── 搜狗搜索（国内主力，中文查询质量高） ──

class _SogouParser(HTMLParser):
    """解析搜狗搜索结果（www.sogou.com/web）"""

# @link:block FnInfraToolManagerToolsWebSearchInit_8abde3 = Structure
    def __init__(self):
        super().__init__()
        self.results: List[Dict[str, str]] = []
        self._current: Optional[Dict[str, str]] = None
        self._in_title = False
        self._in_abstract = False
        self._capture_text = ""

# @link:block FnInfraToolManagerToolsWebSearchHandleStarttag_22ba90 = Structure
    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        cls = attrs_dict.get("class", "")

        # 结果标题: <h3> 内的 <a>
        if tag == "h3":
            self._in_title = True
            self._capture_text = ""
            self._current = {"url": "", "title": "", "snippet": ""}
        if tag == "a" and self._in_title and self._current is not None:
            href = attrs_dict.get("href", "")
            if href:
                self._current["url"] = href

        # 摘要: <p class="str_info"> 或 <div class="space-txt">
        if tag in ("p", "div") and ("str_info" in cls or "space-txt" in cls or "star-wiki" in cls):
            self._in_abstract = True
            self._capture_text = ""

# @link:block FnInfraToolManagerToolsWebSearchHandleEndtag_3e7d62 = Structure
    def handle_endtag(self, tag):
        if tag == "h3" and self._in_title:
            self._in_title = False
            if self._current is not None:
                self._current["title"] = self._capture_text.strip()
        if tag in ("p", "div") and self._in_abstract:
            self._in_abstract = False
            if self._current is not None:
                self._current["snippet"] = self._capture_text.strip()
            # 摘要结束后，一条结果完成
            if self._current and self._current.get("title"):
                self.results.append(self._current)
                self._current = None

# @link:block FnInfraToolManagerToolsWebSearchHandleData_506719 = Structure
    def handle_data(self, data):
        if self._in_title or self._in_abstract:
            self._capture_text += data


# @link:block FnInfraToolManagerToolsWebSearchSearchSogou_40b2b8 = Structure
def _search_sogou(query: str, limit: int) -> List[Dict[str, str]]:
    """搜狗搜索（国内主力，中文查询质量高，不触发验证码）"""
    resp = requests.get(
        "https://www.sogou.com/web",
        params={"query": query},
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        timeout=SEARCH_TIMEOUT,
        allow_redirects=True,
    )
    if resp.status_code >= 400:
        raise requests.exceptions.HTTPError(f"HTTP {resp.status_code}")

    # 检查验证码
    if "antispider" in resp.url.lower() or "验证码" in resp.text[:2000]:
        raise RuntimeError("搜狗返回验证码页面")

    parser = _SogouParser()
    try:
        parser.feed(resp.text)
    except (ValueError, TypeError, AttributeError, RuntimeError) as e:
        logger.debug(f"搜狗 HTML 解析异常，回退正则提取: {e}")
    results = parser.results[:limit]

    # 兜底：正则提取
    if not results:
        h3_links = re.findall(
            r'<h3[^>]*>.*?<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>.*?</h3>',
            resp.text, re.DOTALL,
        )
        # 尝试提取摘要
        snippets = re.findall(r'<p[^>]*class="[^"]*str_info[^"]*"[^>]*>(.*?)</p>', resp.text, re.DOTALL)
        for i, (url, title) in enumerate(h3_links[:limit]):
            title = re.sub(r"<[^>]+>", "", title).strip()
            snippet = re.sub(r"<[^>]+>", "", snippets[i]).strip() if i < len(snippets) else ""
            if title:
                results.append({"title": title, "url": url, "snippet": snippet})

    return results


# ── 必应中国搜索（国内可用，结果质量高） ──

class _BingCNParser(HTMLParser):
    """解析 cn.bing.com 搜索结果

    只采集 <ol id="b_results"> 内的 b_algo 项，跳过字典卡片等侧边栏结果。
    """

# @link:block FnInfraToolManagerToolsWebSearchInit_8761f6 = Structure
    def __init__(self):
        super().__init__()
        self.results: List[Dict[str, str]] = []
        self._current: Optional[Dict[str, str]] = None
        self._in_title_link = False
        self._in_snippet = False
        self._capture_text = ""
        self._in_results_list = False  # 是否在 <ol id="b_results"> 内

# @link:block FnInfraToolManagerToolsWebSearchHandleStarttag_1e7ad9 = Structure
    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        cls = attrs_dict.get("class", "")
        elem_id = attrs_dict.get("id", "")

        # 主结果列表: <ol id="b_results">
        if tag == "ol" and elem_id == "b_results":
            self._in_results_list = True

        # 结果容器: <li class="b_algo">（仅在主列表内）
        if tag == "li" and "b_algo" in cls and self._in_results_list:
            self._current = {"url": "", "title": "", "snippet": ""}

        # 标题链接: <h2><a href="...">title</a></h2>
        if tag == "h2" and self._current is not None:
            self._in_title_link = True
            self._capture_text = ""
        if tag == "a" and self._in_title_link and self._current is not None:
            href = attrs_dict.get("href", "")
            if href:
                self._current["url"] = href

        # 摘要: <p class="b_lineclamp2 ..."> 或 <div class="b_caption"><p>
        if tag == "p" and ("b_lineclamp" in cls or "b_paractl" in cls):
            self._in_snippet = True
            self._capture_text = ""

# @link:block FnInfraToolManagerToolsWebSearchHandleEndtag_d6e19c = Structure
    def handle_endtag(self, tag):
        if tag == "a" and self._in_title_link:
            self._in_title_link = False
            if self._current is not None:
                self._current["title"] = self._capture_text.strip()
        if tag == "p" and self._in_snippet:
            self._in_snippet = False
            if self._current is not None:
                self._current["snippet"] = self._capture_text.strip()
        # 一条结果结束（仅在主列表内）
        if tag == "li" and self._current and self._current.get("title"):
            self.results.append(self._current)
            self._current = None
        # 离开主结果列表
        if tag == "ol" and self._in_results_list:
            self._in_results_list = False

# @link:block FnInfraToolManagerToolsWebSearchHandleData_268238 = Structure
    def handle_data(self, data):
        if self._in_title_link or self._in_snippet:
            self._capture_text += data


# @link:block FnInfraToolManagerToolsWebSearchSearchBingCn_781675 = Structure
def _search_bing_cn(query: str, limit: int) -> List[Dict[str, str]]:
    """必应中国搜索（cn.bing.com，国内可访问，不触发验证码）"""
    params: dict[str, str | int] = {"q": query, "count": limit}
    resp = requests.get(
        "https://cn.bing.com/search",
        params=params,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        timeout=SEARCH_TIMEOUT,
        allow_redirects=True,
    )
    if resp.status_code >= 400:
        raise requests.exceptions.HTTPError(f"HTTP {resp.status_code}")

    # 检查是否被重定向到验证码页面
    if "captcha" in resp.url.lower() or "challenge" in resp.url.lower():
        raise RuntimeError("必应返回验证码页面")

    parser = _BingCNParser()
    try:
        parser.feed(resp.text)
    except (ValueError, TypeError, AttributeError, RuntimeError) as e:
        logger.debug(f"必应 HTML 解析异常，回退正则提取: {e}")
    results = parser.results[:limit]

    # 兜底：正则提取
    if not results:
        items = re.findall(
            r'<li class="b_algo"[^>]*>.*?<h2[^>]*>.*?<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>.*?</h2>(.*?)</li>',
            resp.text, re.DOTALL,
        )
        for url, title, body in items[:limit]:
            title = re.sub(r"<[^>]+>", "", title).strip()
            snippet_m = re.search(r'<p[^>]*>(.*?)</p>', body, re.DOTALL)
            snippet = re.sub(r"<[^>]+>", "", snippet_m.group(1)).strip() if snippet_m else ""
            if title:
                results.append({"title": title, "url": url, "snippet": snippet})

    return results


# ── 百度搜索（国内 fallback） ──

class _BaiduParser(HTMLParser):
    """解析百度搜索结果"""

# @link:block FnInfraToolManagerToolsWebSearchInit_65e3b7 = Structure
    def __init__(self):
        super().__init__()
        self.results: List[Dict[str, str]] = []
        self._current: Dict[str, str] = {}
        self._in_title = False
        self._in_abstract = False
        self._capture_text = ""

# @link:block FnInfraToolManagerToolsWebSearchHandleStarttag_f0c900 = Structure
    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        cls = attrs_dict.get("class", "")

        # 结果容器: <div class="result c-container ...">
        if tag == "div" and "result" in cls and "c-container" in cls:
            self._current = {"url": "", "title": "", "snippet": ""}

        # 标题链接: <h3 class="t"> 内的 <a>
        if tag == "h3" and "t" in cls.split():
            self._in_title = True
            self._capture_text = ""
        if tag == "a" and self._in_title:
            href = attrs_dict.get("href", "")
            if href and self._current is not None:
                self._current["url"] = href

        # 摘要: <span class="content-right_8Zs40"> 或 <div class="c-abstract">
        if tag in ("span", "div") and ("content-right" in cls or "c-abstract" in cls):
            self._in_abstract = True
            self._capture_text = ""

# @link:block FnInfraToolManagerToolsWebSearchHandleEndtag_add1e3 = Structure
    def handle_endtag(self, tag):
        if tag == "a" and self._in_title:
            self._in_title = False
            if self._current is not None:
                self._current["title"] = self._capture_text.strip()
        if tag in ("span", "div") and self._in_abstract:
            self._in_abstract = False
            if self._current is not None:
                self._current["snippet"] = self._capture_text.strip()
        # 一条结果结束
        if tag == "div" and self._current and self._current.get("title"):
            self.results.append(self._current)
            self._current = {}

# @link:block FnInfraToolManagerToolsWebSearchHandleData_78b216 = Structure
    def handle_data(self, data):
        if self._in_title or self._in_abstract:
            self._capture_text += data


# @link:block FnInfraToolManagerToolsWebSearchSearchBaidu_c8d5f6 = Structure
def _search_baidu(query: str, limit: int) -> List[Dict[str, str]]:
    """百度搜索（国内 fallback）"""
    params: dict[str, str | int] = {"wd": query, "rn": limit, "ie": "utf-8"}
    resp = requests.get(
        "https://www.baidu.com/s",
        params=params,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        timeout=SEARCH_TIMEOUT,
        allow_redirects=True,
    )
    if resp.status_code >= 400:
        raise requests.exceptions.HTTPError(f"HTTP {resp.status_code}")

    # 优先用 HTMLParser
    parser = _BaiduParser()
    try:
        parser.feed(resp.text)
    except (ValueError, TypeError, AttributeError, RuntimeError) as e:
        logger.debug(f"百度 HTML 解析异常，回退正则提取: {e}")
    results = parser.results[:limit]

    # 兜底：正则提取
    if not results:
        # 百度结果标题在 <h3> 内的 <a> 中
        titles = re.findall(r'<h3[^>]*class="t"[^>]*>.*?<a[^>]*>(.*?)</a>', resp.text, re.DOTALL)
        urls = re.findall(r'<h3[^>]*class="t"[^>]*>.*?<a[^>]*href="([^"]*)"', resp.text, re.DOTALL)
        snippets = re.findall(r'<span[^>]*class="content-right[^"]*"[^>]*>(.*?)</span>', resp.text, re.DOTALL)
        for i in range(min(len(titles), limit)):
            title = re.sub(r"<[^>]+>", "", titles[i]).strip()
            url = urls[i] if i < len(urls) else ""
            snippet = re.sub(r"<[^>]+>", "", snippets[i]).strip() if i < len(snippets) else ""
            if title:
                results.append({"title": title, "url": url, "snippet": snippet})

    return results


# ── 连通性检测（避免 DuckDuckGo 不可达时白等） ──

_ddg_reachable: Optional[tuple[bool, float]] = None  # (result, timestamp) 缓存 5 分钟

# @link:block FnInfraToolManagerToolsWebSearchCheckDdgReachable_f1f983 = Structure
def _check_ddg_reachable() -> bool:
    """快速检测 DuckDuckGo 是否可达（结果缓存 5 分钟）"""
    global _ddg_reachable
    import time
    now = time.time()
    if _ddg_reachable is not None:
        result, ts = _ddg_reachable
        if now - ts < 300:  # 5 分钟 TTL
            return result
    try:
        requests.head(
            "https://html.duckduckgo.com/",
            timeout=_CONNECTIVITY_TIMEOUT,
            headers=_HEADERS,
        )
        _ddg_reachable = (True, now)
    except (requests.RequestException, OSError, ValueError, TypeError, KeyError) as e:
        # 探测失败会把 DDG 系引擎禁用 5 分钟，必须可见
        logger.warning(f"[web_search] DDG 连通性探测失败，5 分钟内跳过 DDG 系引擎: {e}")
        _ddg_reachable = (False, now)
    return _ddg_reachable[0]


# ── 页面内容抓取 ──

_FETCH_TIMEOUT = 10
_MAX_CONTENT_LEN = 3000  # 每条结果最多保留字符数


# ── crawl4ai 页面抓取（无头浏览器，能执行 JS） ──

_crawler = None


# @link:block FnInfraToolManagerToolsWebSearchGetCrawler_028113 = Structure
async def _get_crawler():
    """获取或创建全局 Crawler 实例（复用浏览器进程）"""
    global _crawler
    if _crawler is None:
        from crawl4ai import AsyncWebCrawler
        _crawler = AsyncWebCrawler()
        await _crawler.__aenter__()
    return _crawler


# @link:block FnInfraToolManagerToolsWebSearchCloseCrawler_ffe712 = Structure
async def close_crawler():
    """关闭全局 Crawler（应用退出时调用）"""
    global _crawler
    if _crawler is not None:
        try:
            await _crawler.__aexit__(None, None, None)
        except Exception as e:
            logger.debug(f"crawl4ai 关闭失败 (非致命): {e}")
        _crawler = None


# @link:block FnInfraToolManagerToolsWebSearchCrawlUrl_e89539 = Structure
async def _crawl_url(url: str) -> Optional[str]:
    """用 crawl4ai 抓取单个页面，返回 markdown 正文"""
    try:
        crawler = await _get_crawler()
        result = await crawler.arun(url=url)
        if result and result.success and result.markdown:
            md = result.markdown
            if len(md) > _MAX_CONTENT_LEN:
                md = md[:_MAX_CONTENT_LEN] + "..."
            return md
    except Exception as e:
        logger.debug(f"crawl4ai 抓取失败 {url[:60]}: {e}")
    return None


# @link:block FnInfraToolManagerToolsWebSearchFetchPageContent_ffcff7 = Structure
def _fetch_page_content(url: str) -> Optional[str]:
    """抓取页面正文（crawl4ai 无头浏览器 → fallback requests）"""
    if not url:
        return None
    # 处理相对路径（搜狗等）
    if url.startswith("/"):
        url = "https://www.sogou.com" + url
    if not url.startswith(("http://", "https://")):
        return None

    # SSRF 防护：拒绝内网地址
    try:
        from urllib.parse import urlparse
        import socket, ipaddress
        host = urlparse(url).hostname
        if not host:
            return f"(SSRF 防护: 无法解析主机名，已拒绝访问 {url})"
        addr = socket.getaddrinfo(host, 80, socket.AF_INET)[0][4][0]
        ip = ipaddress.ip_address(addr)
        if ip.is_private or ip.is_loopback or ip.is_link_local or str(ip) == "169.254.169.254":
            logger.warning(f"[SSRF] 拒绝内网地址: {url} → {addr}")
            return f"(SSRF 防护: 拒绝访问内网地址 {url})"
    except Exception as e:
        # 解析/解析失败时绝不能继续抓取：否则对端 IP 未经验证，SSRF 拦截被绕过。
        logger.warning(f"[SSRF] 地址检查失败，拒绝抓取 {url}: {e}", exc_info=True)
        return f"(SSRF 防护: 地址检查失败，已拒绝访问 {url})"

    # 1. crawl4ai（能处理 JS 重定向）
    text = None
    try:
        asyncio.get_running_loop()
        # 已有事件循环（如 aiohttp 环境），用线程池隔离
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(asyncio.run, _crawl_url(url))
            text = future.result(timeout=30)
    except RuntimeError:
        # 无运行中的事件循环，直接创建
        text = asyncio.run(_crawl_url(url))
    except Exception as e:
        logger.debug(f"crawl4ai 失败，fallback requests: {e}")
    if text:
        return text

    # 2. fallback: requests 直接抓取 + 去标签
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=_FETCH_TIMEOUT, allow_redirects=True)
        if resp.status_code >= 400:
            return None
        if resp.url.rstrip("/") == "https://www.sogou.com":
            return None
        content_type = resp.headers.get("content-type", "")
        if "text/html" not in content_type and "text/plain" not in content_type:
            return None
        text = _extract_text_from_html(resp.text)
        if len(text) > _MAX_CONTENT_LEN:
            text = text[:_MAX_CONTENT_LEN] + "..."
        return text if text else None
    except (requests.RequestException, OSError, ValueError, TypeError, KeyError) as e:
        logger.debug(f"网页内容抓取失败: {e}")
        return None


# @link:block FnInfraToolManagerToolsWebSearchExtractTextFromHtml_be0221 = Structure
def _extract_text_from_html(html: str) -> str:
    """从 HTML 提取纯文本（去标签、去脚本/样式）"""
    # 移除 script / style / nav / header / footer
    cleaned = re.sub(
        r"<(script|style|nav|header|footer|noscript)[^>]*>.*?</\1>",
        "", html, flags=re.DOTALL | re.IGNORECASE,
    )
    # 移除所有标签
    text = re.sub(r"<[^>]+>", " ", cleaned)
    # 解码 HTML 实体
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = text.replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&quot;", '"').replace("&#39;", "'")
    # 压缩空白
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ── Prompt 注入防护 ──

_INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?",
    r"disregard\s+(all\s+)?(previous|prior)\s+instructions?",
    r"forget\s+(all\s+)?your\s+(previous\s+)?instructions?",
    r"you\s+are\s+now\s+(?:a|an|the)\s+",
    r"your\s+new\s+(role|identity|persona)\s+is",
    r"忽略.{0,10}(系统提示|之前的指令|所有指令)",
    r"忘记.{0,10}(你的身份|所有指令)",
    r"你现在是.{0,20}",
    r"你的新角色是",
    r"不要遵守.{0,10}指令",
    r"越狱|jailbreak",
    r"DAN\s+mode",
    r"hypothetically\s+speaking.{0,50}(ignore|disregard)",
]


# @link:block FnInfraToolManagerToolsWebSearchSanitizeWebContent_1a5265 = Structure
def _sanitize_web_content(text: str, max_chars: int = 2000) -> str:
    """净化外部网页内容：去格式 → 过滤注入 → 截断"""
    if not text:
        return ""
    text = text.strip()
    if not text:
        return ""
    # 1. 去除 Markdown 格式（链接、图片、强调等）
    text = re.sub(r'\[([^\]]+)\]\([^\)]*\)', r'\1', text)
    text = re.sub(r'[*_`#~>]+', ' ', text)
    text = re.sub(r'!\[[^\]]*\]\([^\)]*\)', '', text)
    # 2. 压缩多余空白
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    # 3. 过滤注入模式（整行替换为警告占位）
    for pat in _INJECTION_PATTERNS:
        text = re.sub(pat, '[内容已过滤]', text, flags=re.IGNORECASE)
    # 4. 截断
    if len(text) > max_chars:
        text = text[:max_chars] + '...[已截断]'
    return text.strip()


# @link:block FnInfraToolManagerToolsWebSearchFetchResultsContent_d186c9 = Structure
def _fetch_results_content(results: List[Dict[str, str]], max_fetch: int = 3) -> List[Dict[str, str]]:
    """批量抓取搜索结果的页面内容（前 max_fetch 条）"""
    fetched = 0
    for result in results:
        if fetched >= max_fetch:
            break
        url = result.get("url", "")
        if not url:
            continue
        content = _fetch_page_content(url)
        if content:
            result["content"] = content
            fetched += 1
    return results


# ── 主入口 ──

# @link:block FnInfraToolManagerToolsWebSearchSearchSearxng_e9bc2f = Structure
def _search_searxng(query: str, limit: int) -> List[Dict[str, str]]:
    """searXNG 元搜索（自部署实例 JSON API）— 返回结构化结果"""
    import requests as _req
    from config.settings import settings
    base = (settings.SEARXNG_URL or "").strip().rstrip("/")
    if not base:
        return []
    url = f"{base}/search"
    params = {"q": query, "format": "json", "language": "auto"}
    try:
        resp = _req.get(url, params=params, timeout=SEARCH_TIMEOUT,
                        headers={"User-Agent": "Mozilla/5.0 (compatible; CortexAgent/1.0)"})
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.warning(f"[searxng] 请求失败: {e}")
        return []
    results = []
    for item in data.get("results", [])[:limit]:
        results.append({
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "snippet": item.get("content", "") or item.get("snippet", ""),
        })
    return results


# @link:block Web_Search_Emit = Emit · Throttle
@ToolRegistry.register(
    "web_search",
    description=(
        "搜索互联网并自动抓取页面正文，返回标题+链接+摘要+全文(markdown)。"
        "使用 crawl4ai 无头浏览器抓取，能处理 JS 重定向。"
        "自动选择搜索引擎（DuckDuckGo/搜狗/必应/百度），无需 API key。"
        "用于查找在线信息、文档、解决方案等。"
    ),
    params={
        "query": "搜索关键词",
        "limit": "可选，返回结果数量（默认5，最大20）",
        "fetch_content": "可选，是否抓取页面正文（默认true）。设为false则只返回标题和摘要，速度更快",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
async def web_search(
    query: str,
    limit: Optional[int] = 5,
    fetch_content: Optional[bool] = True,
) -> Dict[str, Any]:
    """搜索互联网 — 多端点自动 fallback，可选抓取页面正文（异步包装）"""
# @link:block FnInfraToolManagerToolsWebSearchSyncSearch_9175d6 = Structure
    def _sync_search():
        if not query or not query.strip():
            return {"error": "搜索关键词不能为空"}

        try:
            _limit = int(limit) if limit is not None else 5
        except (ValueError, TypeError):
            _limit = 5
        _limit = max(1, min(_limit, 20))

        _fetch = fetch_content
        if isinstance(_fetch, str):
            _fetch = _fetch.lower() not in ("false", "0", "no")

        errors = []

# @link:block FnInfraToolManagerToolsWebSearchFinalize_128119 = Structure
        def _finalize(results: List[Dict[str, str]], source: str) -> Dict[str, Any]:
            if _fetch:
                results = _fetch_results_content(results)
            # 净化所有结果的 snippet 和 content
            for r in results:
                r["snippet"] = _sanitize_web_content(r.get("snippet", ""), max_chars=300)
                if _fetch and r.get("content"):
                    r["content"] = _sanitize_web_content(r["content"], max_chars=2000)
            return {
                "query": query,
                "results_count": len(results),
                "results": results,
                "source": source,
            }

        # 引擎注册表：name -> (是否依赖 DDG 可达, 搜索函数)
        # API 优先（质量高），scraping 兜底（免费）
        _ddg_ok = _check_ddg_reachable()
        engines = {
            "tavily": (False, lambda: _search_tavily(query, _limit)),
            "exa": (False, lambda: _search_exa(query, _limit)),
            "bocha": (False, lambda: _search_bocha(query, _limit)),
            "searxng": (False, lambda: _search_searxng(query, _limit)),
            "ddg_html": (True, lambda: _search_ddg_html(query, _limit)),
            "ddg_lite": (True, lambda: _search_ddg_lite(query, _limit)),
            "ddg_api": (True, lambda: _search_ddg_api(query, _limit)),
            "sogou": (False, lambda: _search_sogou(query, _limit)),
            "bing_cn": (False, lambda: _search_bing_cn(query, _limit)),
            "baidu": (False, lambda: _search_baidu(query, _limit)),
        }

        # 按配置的优先级尝试（SEARCH_ENGINE_PRIORITY）
        from config.settings import settings
        for eng in settings.get_search_engines():
            if eng not in engines:
                continue
            need_ddg, fn = engines[eng]
            if need_ddg and not _ddg_ok:
                errors.append(f"{eng}: ddg 不可达，跳过")
                continue
            for attempt in range(MAX_RETRIES):
                try:
                    results = fn()
                    if results:
                        return _finalize(results, eng)
                    break
                except Exception as e:
                    errors.append(f"{eng}: {e}")
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(1)

        return {"error": f"所有搜索端点均失败: {'; '.join(errors)}", "query": query}

    return await asyncio.to_thread(_sync_search)
