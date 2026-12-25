"""Cortex Agent — 多智能体运行时与后端启动入口"""

try:
    from cortex.version import __version__, __version_name__, get_version_string
    __all__ = ["__version__", "__version_name__", "get_version_string"]
except ImportError:
    __version__ = "unknown"
    __version_name__ = "unknown"
# @link:block FnCortexInitGetVersionString_a3d8c9 = Structure
    def get_version_string() -> str:
        return f"v{__version__}"

