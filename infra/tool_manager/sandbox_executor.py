"""命令执行的轻量 Docker 容器沙箱（L4 基础设施层）。

安全边界：
- `--network=none`：默认彻底断网，阻断 SSRF / 内网元数据探测 / 数据外泄；
- `--read-only` + `--tmpfs /tmp:rw,noexec,nosuid,size=64m`：根文件系统只读；
- `--cap-drop=ALL` + `--security-opt=no-new-privileges`：去除 Linux Capabilities；
- `--memory=512m --cpus=1 --pids-limit=64`：硬性资源配额防 Fork Bomb / OOM 拖垮宿主机；
- 绝不向容器透传宿主机环境变量（隔离 API Key / 凭据）；
- Fail-closed：当 `EXEC_SANDBOX_MODE=docker` 但 Docker 不可用时，直接拒绝执行，绝不静默降级回宿主机。
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import List, Optional

from utils.logger import setup_logger

logger = setup_logger("tool_manager.sandbox")


@dataclass
class SandboxResult:
    """与 _CommandResult 同构的沙箱执行结果。"""

    stdout: str
    stderr: str
    returncode: int
    sandbox: str = "docker"


# @link:block FnInfraToolManagerSandboxExecutorBuildDockerExecArgv_40a101 = Structure
def build_docker_exec_argv(
    command: str,
    *,
    workdir: Optional[str] = None,
    image: str = "python:3.11-slim",
    memory_mb: int = 512,
    cpus: str = "1",
    pids_limit: int = 64,
    read_only_workspace: bool = False,
) -> List[str]:
    """构造无网、只读、去权、限额的 docker run 命令参数列表（无宿主机 env 透传）。"""
    argv: List[str] = [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--memory={max(64, int(memory_mb))}m",
        f"--cpus={cpus}",
        f"--pids-limit={max(16, int(pids_limit))}",
    ]
    if workdir:
        abs_wd = os.path.abspath(workdir)
        mount_mode = "ro" if read_only_workspace else "rw"
        argv.extend(["-v", f"{abs_wd}:/workspace:{mount_mode}", "-w", "/workspace"])
    else:
        argv.extend(["-w", "/tmp"])
    argv.extend([image, "sh", "-c", command])
    return argv


# @link:block FnInfraToolManagerSandboxExecutorRunInDockerSandbox_40a102 = Structure
def run_in_docker_sandbox(
    command: str,
    *,
    workdir: Optional[str] = None,
    timeout: int = 60,
    image: str = "python:3.11-slim",
    memory_mb: int = 512,
    cpus: str = "1",
    pids_limit: int = 64,
) -> SandboxResult:
    """在 Docker 隔离沙箱中执行 shell 命令；Docker 不可用时 fail-closed 拒绝。"""
    if shutil.which("docker") is None:
        raise RuntimeError("EXEC_SANDBOX_MODE=docker 但宿主机未检测到 docker 可执行文件（fail-closed 拒绝降级）")

    import uuid

    container_name = f"cortex-sbx-{uuid.uuid4().hex[:12]}"
    argv = build_docker_exec_argv(
        command,
        workdir=workdir,
        image=image,
        memory_mb=memory_mb,
        cpus=cpus,
        pids_limit=pids_limit,
    )
    # 在 `docker run --rm` 后注入 --name，超时时可精准 docker rm -f 清理孤儿容器
    argv = argv[:3] + ["--name", container_name] + argv[3:]
    # 最小化环境变量：仅保留 PATH，绝不把宿主机 API Key/Secret 带进子进程
    minimal_env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=minimal_env,
        )
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                timeout=10,
                env=minimal_env,
            )
        except (OSError, subprocess.SubprocessError) as _exc:
            logger.warning("[run_in_docker_sandbox] 清理超时容器 %s 失败: %s", container_name, _exc)
        raise
    return SandboxResult(
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        returncode=proc.returncode,
        sandbox="docker",
    )
