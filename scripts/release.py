"""发版辅助：统一更新 VERSION 与 frontend/package.json 的版本号，可选打 tag 推送。

用法:
  python scripts/release.py patch                # 2.0.0 -> 2.0.1
  python scripts/release.py minor                # 2.0.1 -> 2.1.0
  python scripts/release.py major                # 2.1.0 -> 3.0.0
  python scripts/release.py 2.3.4                # 指定版本
  python scripts/release.py patch --tag          # 升级 + 创建并推送 git tag v2.0.1
  python scripts/release.py patch --tag --push   # 同上，推送 tag

发布流程（升级后打 tag，GitHub Actions 的 release.yml 会自动构建并上传 Release）:
  git tag v2.0.1 && git push origin v2.0.1
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_FILE = os.path.join(ROOT, "VERSION")
PKG_JSON = os.path.join(ROOT, "frontend", "package.json")


# @link:block FnScriptsReleaseReadVersion_5a1292 = Structure
def read_version() -> str:
    with open(VERSION_FILE, "r", encoding="utf-8") as f:
        return f.read().strip()


# @link:block FnScriptsReleaseWriteVersion_ffb005 = Structure
def write_version(v: str) -> None:
    with open(VERSION_FILE, "w", encoding="utf-8") as f:
        f.write(v + "\n")
    with open(PKG_JSON, "r", encoding="utf-8") as f:
        pkg = json.load(f)
    pkg["version"] = v
    with open(PKG_JSON, "w", encoding="utf-8") as f:
        json.dump(pkg, f, ensure_ascii=False, indent=2)
        f.write("\n")


# @link:block FnScriptsReleaseBump_9edaa1 = Structure
def bump(current: str, kind: str) -> str:
    parts = [int(x) for x in current.split(".")]
    while len(parts) < 3:
        parts.append(0)
    if kind == "major":
        parts[0] += 1
        parts[1] = parts[2] = 0
    elif kind == "minor":
        parts[1] += 1
        parts[2] = 0
    else:  # patch
        parts[2] += 1
    return ".".join(str(x) for x in parts[:3])


def _check_release_gate() -> tuple[bool, str]:
    """发版前检查：工作区必须干净；若安装 gh CLI 则校验当前提交 CI 已全绿。"""
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode != 0:
        return False, "无法读取 git status"
    dirty = [
        line for line in (status.stdout or "").splitlines()
        if line.strip() and not line.endswith(("VERSION", "frontend/package.json"))
    ]
    if dirty:
        return False, f"工作区存在 {len(dirty)} 处未提交改动，请先提交或清理后再打 tag（或显式传 --skip-checks）"
    head_res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    head = (head_res.stdout or "").strip()
    if head and shutil.which("gh"):
        gh = subprocess.run(
            ["gh", "run", "list", "--workflow", "ci.yml", "--commit", head, "--json", "status,conclusion"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if gh.returncode != 0:
            return False, f"无法通过 gh 查询提交 {head[:7]} 的 CI 状态，请先确认 gh 已登录（或显式传 --skip-checks）"
        try:
            runs = json.loads(gh.stdout or "[]")
        except ValueError:
            runs = []
        if not any(r.get("status") == "completed" and r.get("conclusion") == "success" for r in runs):
            return False, f"当前提交 {head[:7]} 尚未获得绿灯 CI（ci.yml），已阻断发版（release.yml 同样会强制执行 CI 门禁）"
    return True, ""


# @link:block FnScriptsReleaseMain_6fbc1c = Structure
def main() -> int:
    ap = argparse.ArgumentParser(description="统一升级版本号并打 tag")
    ap.add_argument("version_or_kind", nargs="?",
                    help="版本号 或 major/minor/patch（默认 patch）")
    ap.add_argument("--tag", action="store_true", help="创建 git tag v<版本>")
    ap.add_argument("--push", action="store_true", help="推送 tag 到 origin（隐含 --tag）")
    ap.add_argument("--skip-checks", action="store_true", help="跳过本地工作区干净与 CI 绿灯前置校验")
    args = ap.parse_args()

    if (args.push or args.tag) and not args.skip_checks:
        ok, reason = _check_release_gate()
        if not ok:
            print(f"[ERR] {reason}")
            return 1

    current = read_version()
    target = args.version_or_kind or "patch"
    if re.fullmatch(r"\d+\.\d+\.\d+", target):
        new = target
    elif target in ("major", "minor", "patch"):
        new = bump(current, target)
    else:
        print(f"[ERR] 无效版本: {target}（应为 x.y.z 或 major/minor/patch）")
        return 1

    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        print(f"[ERR] 无效版本号: {new}")
        return 1

    print(f"[..] {current} -> {new}")
    write_version(new)
    print(f"[OK] 已更新 VERSION 与 frontend/package.json")

    if args.push or args.tag:
        tag = f"v{new}"
        print(f"[..] 创建 tag {tag} ...")
        subprocess.run(["git", "add", "VERSION", "frontend/package.json"],
                       cwd=ROOT, check=True)
        subprocess.run(["git", "commit", "-m", f"release: v{new}"],
                       cwd=ROOT, check=True)
        subprocess.run(["git", "tag", tag], cwd=ROOT, check=True)
        print(f"[OK] 已提交并创建 tag {tag}")
        if args.push:
            subprocess.run(["git", "push", "origin", "main", tag],
                           cwd=ROOT, check=True)
            print(f"[OK] 已推送 main 与 {tag}")
    else:
        print("下一步：提交改动并打 tag")
        print(f"  git add VERSION frontend/package.json && git commit -m 'release: v{new}'")
        print(f"  git tag v{new} && git push origin v{new}")
        print("（tag 推送后 GitHub Actions 会自动构建并上传 Release）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
