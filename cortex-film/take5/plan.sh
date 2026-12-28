set -eu
cd "$(dirname "$0")/.."
export LINE="$(python -c "import json;print(json.load(open('work/iris/owner.json'))['data']['text'])")。上面是语音指令。请作为桌面操作规划器，只输出一个 JSON 数组。当前拍摄用 Finder 的「项目文件」下有 DSH插件 子目录，目录里有 classify.mjs、handoff.mjs、handoff.test.mjs、recovered.json、白鹿清单.rtf。目标是预览这份交接单，不修改任何文件。每个动作具有 action 和 target 字段。action 允许 double（打开目录）、click（选中文件）、press（空格键预览，target 为 space）。"
node take5/recall.mjs memory new plan >work/recall/plan.log 2>&1
