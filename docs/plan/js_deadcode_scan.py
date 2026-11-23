"""Lightweight unused-export scan for frontend/src (regex-based, no deps)."""
import re, sys
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve() / "frontend" / "src"
files = sorted(ROOT.rglob("*.js")) + sorted(ROOT.rglob("*.vue"))
texts = {p: p.read_text(encoding="utf-8", errors="replace") for p in files}

exports = []  # (file, name, line)
pat = re.compile(r"^\s*export\s+(?:async\s+)?(?:function|const|let|class)\s+([A-Za-z_$][\w$]*)", re.M)
for p, txt in texts.items():
    for m in pat.finditer(txt):
        exports.append((p, m.group(1), txt[:m.start()].count("\n") + 1))

unused = []
all_text = "\n".join(texts.values())
for p, name, line in exports:
    # count identifier occurrences outside its own definition
    hits = len(re.findall(r"\b" + re.escape(name) + r"\b", all_text))
    own = len(re.findall(r"\b" + re.escape(name) + r"\b", texts[p]))
    if hits - own == 0:
        unused.append((p, name, line))

print(f"files={len(files)} exports={len(exports)} unused={len(unused)}")
for p, name, line in unused:
    rel = p.relative_to(ROOT).as_posix()
    print(f"{rel}:{line} {name}")
