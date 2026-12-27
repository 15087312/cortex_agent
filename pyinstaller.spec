# -*- mode: python ; coding: utf-8 -*-
"""cortex 打包配置 — 单 exe（桌面客户端 + 内置后端）

桌面客户端（PyQt6 + QtWebEngine）启动时在后台线程内置启动后端 API
（见 frontend/main.py _start_backend_thread），不再生成独立的 AI_Backend。

  - cortex(.exe)   唯一启动文件
    * 启动时后台线程运行 uvicorn（api.main:app）
    * 内置前端 server.py（8765）与 Vue 构建产物 frontend/dist

用法: pyinstaller pyinstaller.spec --clean --noconfirm
"""
import os
import sys

from PyInstaller.utils.hooks import collect_all, collect_submodules, collect_data_files

# torch / transformers 的依赖图很深，CI 上默认递归上限可能触发 RecursionError
sys.setrecursionlimit(max(10000, sys.getrecursionlimit() * 4))

block_cipher = None
ROOT = os.path.abspath(".")

# ── 版本号：从 VERSION 读取（与 scripts/release.py 保持一致，避免硬编码漂移）──
def _read_version() -> str:
    try:
        with open(os.path.join(ROOT, "VERSION"), "r", encoding="utf-8") as _f:
            return _f.read().strip()
    except Exception:
        return "0.0.1"

APP_VERSION = _read_version()

datas = []
binaries = []
hiddenimports = []

# ── 项目代码 ──────────────────────────────────────────────
# uvicorn 用字符串 "api.main:app" 导入，PyInstaller 静态分析发现不了，必须显式收集。
for pkg in ("api", "modules", "config", "utils", "cortex", "infra", "skills"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

# ── Web 框架 / 数据库（uvicorn/starlette 同理需显式收集）──
for pkg in ("uvicorn", "fastapi", "starlette", "sqlalchemy", "redis", "httpx", "anyio"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

# ── pip：设置页「下载」组件在打包态没法 `python -m pip`，改为进程内 pip --target。
# 运行时才 import，静态分析发现不了，必须显式收集。──
try:
    hiddenimports += collect_submodules("pip")
    datas += collect_data_files("pip")
except Exception:
    pass

# ── 重量级第三方库：连数据/二进制/子模块一起收集 ──────────
for pkg in (
    "torch",
    "transformers",
    "sentence_transformers",
    "faiss",
    "onnxruntime",
    "whisper",
    "rapidocr_onnxruntime",
):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        try:
            hiddenimports += collect_submodules(pkg)
        except Exception:
            pass

# ── 瘦身：剔除运行期用不到的大块依赖 ──────────────────────
# GitHub Release 单个 asset 上限 2GiB。下面这些是「装了但桌面端运行期用不到」
# 的部分（项目代码没有 import），剔掉可以显著减小安装包：
#   polars / _polars_runtime_32  — ultralytics 的可选 dataframe 支持（OmniParser 独立部署才用）
#   pyarrow                       — datasets 的 parquet 读写
#   torch/include|_inductor|distributed|_dynamo|testing — 头文件/编译器/分布式与测试代码
# 注意：patchright（Crawl4AI 的浏览器后端）保留 —— 网页抓取的 JS 渲染要用它，
# 压掉 zip 后的收益很小，不值得为此让功能降级。
_EXCLUDE_PATH_FRAGMENTS = (
    "polars",
    "_polars_runtime_32",
    "pyarrow",
    "torch/include",
    "torch/_inductor",
    "torch/distributed",
    "torch/_dynamo",
    "torch/testing",
)
_EXCLUDE_MODULES = (
    "polars",
    "pyarrow",
    "torch.include",
    "torch._inductor",
    "torch.distributed",
    "torch._dynamo",
    "torch.testing",
)


def _excluded_path(src):
    """判断收集到的文件是否属于要剔除的大块依赖"""
    try:
        norm = os.path.normpath(str(src)).replace("\\", "/").lower()
    except Exception:
        return False
    for frag in _EXCLUDE_PATH_FRAGMENTS:
        if ("/" + frag) in ("/" + norm):
            return True
    return False


def _drop_excluded(entries):
    out = []
    for entry in entries or []:
        src = entry[0] if isinstance(entry, (tuple, list)) and entry else entry
        try:
            if _excluded_path(src):
                continue
        except Exception:
            pass
        out.append(entry)
    return out


datas = _drop_excluded(datas)
binaries = _drop_excluded(binaries)
hiddenimports = [h for h in hiddenimports if not any(h == m or h.startswith(m + ".") for m in _EXCLUDE_MODULES)]
# 打包版桌宠与 Skydive 悬浮窗经 `--pet-window` 分流启动
for _pet_mod in ("frontend.pet_launch", "frontend.pet_widget", "frontend.skydive_overlay", "frontend.pet_dialog_window", "frontend.pet_bubble_window"):
    if _pet_mod not in hiddenimports:
        hiddenimports.append(_pet_mod)
print(f"[spec] slimmed: datas={len(datas)} binaries={len(binaries)} hiddenimports={len(hiddenimports)}")

# ── 前端产物 / 桌宠资源 / 默认配置 ────────────────────────
datas += [
    (os.path.join(ROOT, "frontend/dist"), "frontend/dist"),
    (os.path.join(ROOT, "frontend/public"), "frontend/public"),
    (os.path.join(ROOT, "frontend/pet"), "frontend/pet"),
    (os.path.join(ROOT, "frontend/package.json"), "frontend/package.json"),
    (os.path.join(ROOT, ".env.example"), ".env.example"),
    # VERSION 落在包根（_MEIPASS/VERSION），供 cortex/version.py 读取（否则健康检查显示 0.0.0-unknown）
    (os.path.join(ROOT, "VERSION"), "."),
    # 第三方许可声明（含 GPL ffmpeg 源码获取告知）——随包分发，GPL 分发义务
    (os.path.join(ROOT, "THIRD_PARTY_LICENSES.md"), "."),
    (os.path.join(ROOT, "LEGAL_NOTICE.md"), "."),
]

# ── Embedding 模型（打入 exe，避免冷启动联网下载；见 main.py _setup_runtime_data）──
_embed_models = os.path.join(ROOT, "data", "memory", "embeddings", "models")
if os.path.isdir(_embed_models):
    datas.append((_embed_models, "data/memory/embeddings/models"))
    # NOTE: keep this print ASCII-only. Windows runners use cp1252 for stdout and
    # print() of a CJK string raises UnicodeEncodeError, which kills the build.
    print(f"[spec] bundling embedding models: {_embed_models}")

# ── 应用内 ffmpeg（CI 在 vendor/ffmpeg 放置 ffmpeg+ffprobe；本地开发可手动放同目录）──
# 作为 datas 收集 → _MEIPASS/ffmpeg/，由 video_analyzer.bundled_tool_dirs() 发现。
# 缺失时不阻断打包：运行时 doctor 会提示用户自装。
_ffmpeg_vendor = os.path.join(ROOT, "vendor", "ffmpeg")
if os.path.isdir(_ffmpeg_vendor) and any(os.scandir(_ffmpeg_vendor)):
    datas.append((_ffmpeg_vendor, "ffmpeg"))
    print(f"[spec] bundling bundled ffmpeg: {_ffmpeg_vendor}")
else:
    print("[spec] no vendor/ffmpeg found, skipping bundled ffmpeg (users install it themselves)")

# ── Windows VC 运行库 ─────────────────────────────────────
if sys.platform == "win32":
    for dll in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        p = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", dll)
        if os.path.exists(p):
            binaries.append((p, "."))

a = Analysis(
    ['frontend/main.py'],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'matplotlib',
        'tkinter',
        'pytest',
        '_pytest',
        'py.test',
        'IPython',
        'jupyter',
        'notebook',
        # 体积瘦身：这些包运行期用不到（见 _EXCLUDE_PATH_FRAGMENTS 的说明）
        *_EXCLUDE_MODULES,
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# Windows 的 EXE 只接受 .ico，macOS 的 BUNDLE 只接受 .icns
_icon_path = os.path.join(
    ROOT,
    'frontend/public/icon.ico' if sys.platform == 'win32' else 'frontend/public/cortex.icns',
)

# ── 桌面客户端（入口 = frontend/main.py，内置后端线程）──
exe_client = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='cortex',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_icon_path if os.path.exists(_icon_path) else None,
)

if sys.platform == 'darwin':
    # ── macOS 应用包（.app，可拖入 /Applications，双击如正常 App 启动，无终端）──
    # onedir 模式：exe 依赖由 BUNDLE 收集到 Contents/Frameworks
    app = BUNDLE(
        exe_client,
        a.binaries,
        a.zipfiles,
        a.datas,
        name='cortex.app',
        icon=_icon_path if os.path.exists(_icon_path) else None,
        bundle_identifier='com.cortex.app',
        info_plist={
            'CFBundleName': 'cortex',
            'CFBundleDisplayName': 'cortex',
            'CFBundleShortVersionString': APP_VERSION,
            'CFBundleVersion': APP_VERSION,
            'NSHighResolutionCapable': True,
            'NSMicrophoneUsageDescription': 'cortex 需要麦克风用于聊天语音输入与语音唤醒。',
            'LSMinimumSystemVersion': '11.0',
            'NSPrincipalClass': 'NSApplication',
        },
    )
else:
    # ── Windows / Linux：onedir 目录（BUNDLE 在非 macOS 上是 no-op）──
    coll = COLLECT(
        exe_client,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=True,
        upx_exclude=[],
        name='cortex',
    )


# ── 打包后修复：QtWebEngine macOS framework ──────────────────────
# PyInstaller 收集 PyQt6 的 QtWebEngineCore.framework 时，Helper 可执行程序与资源
# 未按 macOS framework 的标准布局放置，导致运行时
#   (1) 找不到 QtWebEngineProcess / qtwebengine 资源（黑色界面/白屏）
#   (2) QtWebEngineProcess 的 @rpath 无法解析到 QtWebEngineCore.framework（dyld 崩溃）
# 这里在打包完成后自动修复布局，并把修复固化，避免每次手动改产物。
def _post_fix_qtwebengine(outdir):
    fw = None
    # 兼容两种布局：COLLECT(onedir: _internal) 与 BUNDLE(.app: Contents/Frameworks)
    for rel in ("_internal/PyQt6/Qt6/lib/QtWebEngineCore.framework",
                "Contents/Frameworks/PyQt6/Qt6/lib/QtWebEngineCore.framework"):
        cand = os.path.join(outdir, rel)
        if os.path.isdir(cand):
            fw = cand
            break
    if fw is None:
        # NOTE: ASCII-only print (Windows console is cp1252; CJK raises UnicodeEncodeError).
        print(f"[spec] QtWebEngineCore.framework not found, skipping WebEngine fix: {outdir}")
        return

    src_fw = None
    try:
        import PyQt6.Qt6  # noqa: F401
        from PyInstaller.utils.hooks.qt import pyqt6_library_info
        loc = pyqt6_library_info.location["LibrariesPath"]
        cand = os.path.join(loc, "QtWebEngineCore.framework")
        if os.path.isdir(cand):
            src_fw = cand
    except Exception:
        pass
    if not src_fw:
        print("[spec] source QtWebEngineCore.framework not located, skipping resource copy", flush=True)

    # 1) 确保 Versions/A 下有 Helpers 与 Resources（symlink Helpers/Resources 指向这里）
    import shutil
    va = os.path.join(fw, "Versions", "A")
    for sub in ("Helpers", "Resources"):
        dst = os.path.join(va, sub)
        src = os.path.join(src_fw, sub) if src_fw else None
        if not os.path.isdir(dst) and src and os.path.isdir(src):
            shutil.copytree(src, dst)
            print(f"[spec] copied QtWebEngineCore {sub} -> {dst}")
        elif os.path.isdir(dst) and src and os.path.isdir(src):
            # 已存在：补全缺失资源（framework 收集可能只留了部分文件）
            for name in os.listdir(src):
                s = os.path.join(src, name)
                d = os.path.join(dst, name)
                if os.path.isdir(s):
                    if not os.path.isdir(d):
                        shutil.copytree(s, d)
                elif not os.path.exists(d):
                    shutil.copy2(s, d)

    # 2) 给 QtWebEngineProcess 追加 rpath，使 @rpath/QtWebEngineCore.framework 可解析
    proc = os.path.join(
        fw, "Versions", "A", "Helpers", "QtWebEngineProcess.app", "Contents", "MacOS", "QtWebEngineProcess"
    )
    if os.path.isfile(proc):
        need = "@loader_path/../../../../../../.."  # MacOS -> Qt6/lib
        import subprocess
        rpaths = subprocess.check_output(
            ["otool", "-l", proc], text=True, errors="replace"
        )
        if need not in rpaths:
            subprocess.call(["install_name_tool", "-add_rpath", need, proc])
            print(f"[spec] added rpath {need} to QtWebEngineProcess")
        else:
            print("[spec] QtWebEngineProcess rpath already present")

    # 3) 重新签名（关键！）：install_name_tool 会破坏代码签名，未重新签名时
    #    macOS 以 "SIGKILL (Code Signature Invalid)" 杀掉渲染进程 → 黑屏。
    #    必须对 QtWebEngineProcess.app 重新 adhoc 签名，并连同 framework 一起。
    proc_app = os.path.join(fw, "Versions", "A", "Helpers", "QtWebEngineProcess.app")
    if os.path.isdir(proc_app):
        subprocess.call(["codesign", "--force", "--deep", "--sign", "-", proc_app])
        print("[spec] re-signed QtWebEngineProcess.app")
        if os.path.isdir(fw):
            subprocess.call(["codesign", "--force", "--deep", "--sign", "-", fw])
            print("[spec] re-signed QtWebEngineCore.framework")


# 尝试修复 .app（BUNDLE）或 onedir（COLLECT）产物
for _out in (os.path.join(ROOT, "dist", "cortex.app"), os.path.join(ROOT, "dist", "cortex")):
    if os.path.isdir(_out):
        _post_fix_qtwebengine(_out)
        break


# ── 打包后清理：剔除 hook 阶段塞进来的大块可选依赖 ─────────────
# 上面 _drop_excluded 只作用于我们自己 collect 出来的 datas/binaries；
# PyInstaller 的 hook 追加的内容不经过那里，会把 av、pandas 这类
# 运行期用不到的库一起带进产物（项目代码没有 import 它们）。
# 这里在产物落地后再扫一遍删掉。
_CLEANUP_NAMES = (
    "_polars_runtime_32",
    "polars",
    "pyarrow",
    "av",
    "pandas",
)
_CLEANUP_ROOTS = (
    os.path.join("Contents", "Frameworks"),
    os.path.join("Contents", "Resources"),
    "_internal",
)


def _cleanup_unused_payload(outdir):
    import shutil
    removed = []
    for rel in _CLEANUP_ROOTS:
        root = os.path.join(outdir, rel)
        if not os.path.isdir(root):
            continue
        for name in _CLEANUP_NAMES:
            target = os.path.join(root, name)
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
                removed.append(rel.replace(os.sep, "/") + "/" + name)
    if removed:
        print("[spec] removed unused payload: " + ", ".join(removed))
    else:
        print("[spec] no unused payload to remove")


for _out in (os.path.join(ROOT, "dist", "cortex.app"), os.path.join(ROOT, "dist", "cortex")):
    if os.path.isdir(_out):
        _cleanup_unused_payload(_out)
        break

print("[spec] post-build fixes done")
