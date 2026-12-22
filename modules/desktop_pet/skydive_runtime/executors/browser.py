"""浏览器后台操作执行器（Playwright / CDP 适配器，不占用用户物理鼠标）。

修复 B6 关键问题：
1. 仅对 Chromium 系浏览器应用名做精确/词边界匹配（不将 Safari/Firefox 或含 "search"/"knowledge" 的普通窗口误路由进 Chromium CDP）；
2. 根据目标窗口标题与页面可见性选择正确标签页（排除 devtools:// / chrome-extension://）；
3. 通过页面 `screenX/screenY/outerWidth/outerHeight/innerWidth/innerHeight` 将桌面逻辑坐标换算为网页 CSS 视口坐标，
   若目标位于浏览器外壳（地址栏/标签栏）而非视口内，诚实返回失败回退系统 Accessibility，避免 80–150px 系统性偏移。
"""
from __future__ import annotations

import os
import re
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult, ScheduledAction

_KEY_MAP = {
    "enter": "Enter",
    "tab": "Tab",
    "backspace": "Backspace",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "esc": "Escape",
    "home": "Home",
    "end": "End",
}

# 仅匹配支持 Chromium CDP 的浏览器应用名（严格按词边界，不误伤 Search / Knowledge 等普通应用）
_CHROMIUM_APP_RE = re.compile(
    r"^(?:google\s+chrome(?:\s+canary|\s+beta)?|chrome|chromium|microsoft\s+edge|msedge|brave(?:\s+browser)?|arc|vivaldi|opera)(?:\.exe|\.app)?$",
    re.IGNORECASE,
)
_BROWSER_TITLE_SUFFIX_RE = re.compile(
    r"\s*[-—–|]\s*(?:google\s+chrome(?:\s+canary|\s+beta)?|chromium|microsoft\s+edge|brave(?:\s+browser)?|arc|vivaldi|opera)(?:\s*[-—–|].*)?$",
    re.IGNORECASE,
)


def screen_to_viewport_coords(
    screen_x: float,
    screen_y: float,
    metrics: Dict[str, Any],
) -> Optional[Tuple[float, float]]:
    """将桌面逻辑坐标换算为浏览器网页 CSS 视口坐标；不在视口内返回 None。"""
    win_x = float(metrics.get("screenX", 0))
    win_y = float(metrics.get("screenY", 0))
    outer_w = float(metrics.get("outerWidth", 0))
    outer_h = float(metrics.get("outerHeight", 0))
    inner_w = float(metrics.get("innerWidth", 0))
    inner_h = float(metrics.get("innerHeight", 0))
    if inner_w <= 0 or inner_h <= 0:
        return None
    chrome_left = max(0.0, (outer_w - inner_w) / 2.0) if outer_w >= inner_w else 0.0
    chrome_top = max(0.0, outer_h - inner_h) if outer_h >= inner_h else 0.0
    vx = float(screen_x) - (win_x + chrome_left)
    vy = float(screen_y) - (win_y + chrome_top)
    if 0.0 <= vx <= inner_w and 0.0 <= vy <= inner_h:
        return round(vx, 2), round(vy, 2)
    return None


async def _resolve_target_page(pages: list[Any], target_title: str) -> Tuple[Any, str]:
    """过滤 DevTools/扩展页：精确标题匹配优先，歧义或未命中时 fail-closed 返回明确原因码。"""
    candidates = []
    for pg in pages:
        url = str(getattr(pg, "url", "") or "")
        if url.startswith(("devtools://", "chrome-extension://", "chrome://")):
            continue
        candidates.append(pg)
    if not candidates:
        return None, "no_pages"

    metas: list[Tuple[Any, str, Optional[bool]]] = []
    for pg in candidates:
        try:
            title = (await pg.title() or "").strip().lower()
        except Exception:
            title = ""
        vis: Optional[bool] = None
        try:
            state = await pg.evaluate("() => document.visibilityState")
            if state == "visible":
                vis = True
            elif state == "hidden":
                vis = False
        except Exception:
            vis = None
        metas.append((pg, title, vis))

    want = (target_title or "").strip().lower()
    if want:
        want_core = _BROWSER_TITLE_SUFFIX_RE.sub("", want).strip() or want

        # 1) 精确匹配优先（完整标题或去除浏览器窗口后缀后的核心标题）
        exact = [m for m in metas if m[1] and (m[1] == want or m[1] == want_core)]
        if exact:
            if len(exact) == 1:
                return exact[0][0], "ok"
            # 多个同标题标签页时，仅当存在唯一可见标签页才消歧，否则视为歧义拒绝执行
            visible_exact = [m for m in exact if m[2] is True]
            if len(visible_exact) == 1:
                return visible_exact[0][0], "ok"
            return None, "tab_ambiguous"

        # 2) 次选：页面标题包含目标核心标题（如窗口标题被系统截断），仅在唯一且非隐藏时命中；
        #    不再允许短标签标题反向子串命中（避免隐藏的 "Billing" 抢占 "Billing - Settings"），歧义一律拒绝
        partial = [m for m in metas if m[1] and (want in m[1] or want_core in m[1])]
        if len(partial) > 1:
            return None, "tab_ambiguous"
        if len(partial) == 1 and partial[0][2] is not False:
            return partial[0][0], "ok"
        return None, "tab_not_found"

    for pg, _, vis in metas:
        if vis is True:
            return pg, "ok"
    return candidates[-1], "ok"


async def _pick_target_page(pages: list[Any], target_title: str) -> Any:
    """兼容封装：返回命中的目标标签页，歧义或未命中时返回 None。"""
    page, _ = await _resolve_target_page(pages, target_title)
    return page


def create_playwright_cdp_dispatcher(
    cdp_url: str,
) -> Callable[[str, Dict[str, Any]], Awaitable[tuple[bool, str]]]:
    """构造基于 Playwright `connect_over_cdp` 的真实浏览器后台动作分发器。"""
    endpoint = cdp_url.strip()

    async def _dispatch(action: str, params: Dict[str, Any]) -> tuple[bool, str]:
        try:
            from playwright.async_api import async_playwright  # type: ignore
        except ImportError:
            return False, "未安装 playwright，无法通过 CDP 后台操作浏览器"

        try:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(endpoint, timeout=3000)
                try:
                    pages = [pg for ctx in browser.contexts for pg in ctx.pages]
                    page, reason_code = await _resolve_target_page(pages, str(params.get("_target_title") or ""))
                    if page is None:
                        if reason_code == "tab_ambiguous":
                            return (
                                False,
                                "检测到多个匹配标签页存在歧义，CDP 已安全拒绝执行（禁止回退系统无障碍）",
                                {"fallback_needed": False, "code": "TAB_AMBIGUOUS"},
                            )
                        if reason_code == "tab_not_found":
                            return (
                                False,
                                "未找到匹配目标标题的网页标签页，CDP 已安全拒绝执行（禁止回退系统无障碍）",
                                {"fallback_needed": False, "code": "TAB_NOT_FOUND"},
                            )
                        return False, "CDP 已连接但未找到匹配的可操作网页标签页"

                    async def _map_point(sx: float, sy: float) -> Optional[Tuple[float, float]]:
                        metrics = await page.evaluate(
                            "() => ({screenX: window.screenX, screenY: window.screenY, "
                            "outerWidth: window.outerWidth, outerHeight: window.outerHeight, "
                            "innerWidth: window.innerWidth, innerHeight: window.innerHeight})"
                        )
                        return screen_to_viewport_coords(sx, sy, metrics)

                    if action in ("click", "double", "move"):
                        mapped = await _map_point(float(params.get("x", 0)), float(params.get("y", 0)))
                        if mapped is None:
                            return False, "目标坐标位于浏览器标签栏/工具栏而非网页视口内，已回退系统无障碍控件"
                        vx, vy = mapped
                        if action == "double":
                            await page.mouse.dblclick(vx, vy)
                            return True, f"Playwright CDP 后台双击视口 ({vx:.0f}, {vy:.0f}) 成功（未移动物理鼠标）"
                        if action == "move":
                            await page.mouse.move(vx, vy)
                            return True, f"Playwright CDP 后台移动指针至视口 ({vx:.0f}, {vy:.0f})"
                        await page.mouse.click(vx, vy)
                        return True, f"Playwright CDP 后台点击视口 ({vx:.0f}, {vy:.0f}) 成功（未移动物理鼠标）"

                    if action == "scroll":
                        clicks = int(params.get("clicks", -3))
                        if "x" in params and "y" in params:
                            mapped = await _map_point(float(params["x"]), float(params["y"]))
                            if mapped is None:
                                return False, "目标滚动坐标不在网页视口内，已回退系统无障碍控件"
                            await page.mouse.move(mapped[0], mapped[1])
                        await page.mouse.wheel(0, -clicks * 120)
                        return True, f"Playwright CDP 后台滚动 ({clicks} 格) 成功"

                    if action == "type":
                        text = str(params.get("text") or "")
                        if "x" in params and "y" in params:
                            mapped = await _map_point(float(params["x"]), float(params["y"]))
                            if mapped is None:
                                return False, "目标输入框坐标不在网页视口内，已回退系统无障碍控件"
                            await page.mouse.click(mapped[0], mapped[1])
                        await page.keyboard.insert_text(text)
                        return True, "Playwright CDP 后台文本输入成功"

                    if action == "press":
                        raw_key = str(params.get("key") or "").lower()
                        pw_key = _KEY_MAP.get(raw_key, raw_key)
                        await page.keyboard.press(pw_key)
                        return True, f"Playwright CDP 后台按键 {pw_key} 成功"

                    return False, f"Playwright CDP 暂不支持动作: {action}"
                finally:
                    await browser.close()
        except Exception as exc:
            return False, f"Playwright CDP 连接或执行失败 ({endpoint}): {exc}"

    return _dispatch


class BrowserExecutor:
    """基于已有浏览器会话 / Playwright CDP 的后台页面执行器。"""

    def __init__(
        self,
        *,
        dispatch_fn: Optional[Callable[[str, Dict[str, Any]], Awaitable[tuple[bool, str]]]] = None,
        cdp_url: Optional[str] = None,
    ):
        resolved_cdp = (cdp_url if cdp_url is not None else os.environ.get("SKYDIVE_CDP_URL", "")).strip()
        self.cdp_url = resolved_cdp
        if dispatch_fn is not None:
            self._dispatch_fn: Optional[Callable[[str, Dict[str, Any]], Awaitable[tuple[bool, str]]]] = dispatch_fn
        elif resolved_cdp:
            self._dispatch_fn = create_playwright_cdp_dispatcher(resolved_cdp)
        else:
            self._dispatch_fn = None

    def is_available(self) -> bool:
        return self._dispatch_fn is not None

    @staticmethod
    def is_browser_window(window: tuple) -> bool:
        """B6：严格按应用名匹配 Chromium 系浏览器（不含 Safari/Firefox，不误匹配含 arc/edge 的普通窗口标题）。"""
        if not window:
            return False
        app_name = str(window[0] or "").strip()
        if not app_name:
            return False
        return bool(_CHROMIUM_APP_RE.match(app_name))

    async def execute(self, item: ScheduledAction) -> ExecutionResult:
        if self._dispatch_fn is None:
            return ExecutionResult(
                ok=False,
                status="failed",
                executor="browser_cdp",
                message="未配置 SKYDIVE_CDP_URL 或浏览器 CDP 会话，需回退系统后台控件或用户确认",
                data={"fallback_needed": True, "moved_physical_mouse": False},
            )
        params = dict(item.params)
        target_window = item.metadata.get("target_window")
        if target_window and len(target_window) >= 2 and target_window[1]:
            params["_target_title"] = str(target_window[1])
        try:
            raw_res = await self._dispatch_fn(item.action, params)
            extra_data: Dict[str, Any] = {}
            if isinstance(raw_res, tuple) and len(raw_res) >= 3 and isinstance(raw_res[2], dict):
                ok, msg, extra_data = bool(raw_res[0]), str(raw_res[1]), dict(raw_res[2])
            else:
                ok, msg = bool(raw_res[0]), str(raw_res[1])
            # 标签页歧义或显式目标页未命中属于安全拒绝，严禁继续回退到系统无障碍点击任意前台页面
            msg_low = msg.lower()
            is_safety_refusal = (not ok) and (
                extra_data.get("fallback_needed") is False
                or any(k in msg_low for k in ("歧义", "ambiguous", "未找到匹配", "tab_ambiguous", "tab_not_found", "禁止回退"))
            )
            data = {"moved_physical_mouse": False, **extra_data}
            if is_safety_refusal:
                data["fallback_needed"] = False
                return ExecutionResult(
                    ok=False,
                    status="rejected",
                    executor="browser_cdp",
                    message=msg,
                    data=data,
                )
            data.setdefault("fallback_needed", not ok)
            return ExecutionResult(
                ok=ok,
                status="executed" if ok else "failed",
                executor="browser_cdp",
                message=msg,
                data=data,
            )
        except Exception as e:
            return ExecutionResult(
                ok=False,
                status="failed",
                executor="browser_cdp",
                message=f"浏览器后台执行失败: {e}",
                data={"fallback_needed": True, "moved_physical_mouse": False},
            )
