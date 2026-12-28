from pathlib import Path
import re
d=Path('export/iris/handoff')
s=Path('work/recall/classify.body.txt').read_text().split(' 复制')[-1]
fn=re.search('export function classify.*?\n}',s,re.S)[0]
assert 'return "待核实"' in fn
(d/'classify.mjs').write_text(fn+'\n')
src=Path('export/final/dsh-handoff/handoff.mjs').read_text()
src="import { classify } from './classify.mjs'\n"+src.replace('response && !response.error && response.result.isError !== true','''response && classify({error: response.error, message: {content: [response.result]}}) === '已完成' ''').replace('  ) {',') {').replace('# DSH 交接单','# 白鹿清单')
(d/'handoff.mjs').write_text(src)
