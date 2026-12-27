#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
w="$PWD/cortex-film/work/code"
mkdir -p "$w"/{service,home/.cortex,case,frames}
chmod 700 "$w"
rsync -a --exclude=__pycache__ --exclude='.env*' --exclude='.DS_Store' --exclude='*.db' api config cortex infra modules utils bootstrap.py VERSION LEGAL_NOTICE.md "$w/service/"
cp VERSION LEGAL_NOTICE.md "$w/case/"
mkdir -p "$w/case/frontend" "$w/case/infra/tool_manager"
rsync -a --exclude=__pycache__ --exclude='.env*' --exclude='.DS_Store' frontend/{src,css,public,node_modules,package.json,package-lock.json,index.html,vite.config.js,vitest.config.js} "$w/case/frontend/"
cp infra/tool_manager/{api.py,tool_manager.py} "$w/case/infra/tool_manager/"
echo 8080 >"$w/home/.cortex/backend.port"
(cd "$w/case" && git init -q && git add VERSION LEGAL_NOTICE.md frontend/{src,css,public,package.json,package-lock.json,index.html,vite.config.js,vitest.config.js} infra && git -c user.name='Cortex Film' -c user.email='studio@localhost' commit -qm 'Original client for isolated test')
