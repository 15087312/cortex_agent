"""Load the user's configured model into an isolated, local Cortex runtime."""
import os,sys,subprocess,json,secrets
from pathlib import Path
root=Path(__file__).resolve().parents[2]
base=root/'cortex-film/work/code'
cmd="""import json
from config.settings import settings
print(json.dumps({k:v for k,v in settings.model_dump().items() if k.startswith(('LARGE_MODEL_', 'MEDIUM_MODEL_', 'SMALL_MODEL_')) and k.endswith(('API_URL','API_KEY','_NAME','_PROVIDER','API_FORMAT','_SUPPLIER','_CONTEXT_LENGTH','_ENABLE_THINKING'))}))"""
cfg=json.loads(subprocess.check_output([sys.executable,'-c',cmd],cwd=root).splitlines()[-1])
os.environ.update(HOME=str(base/'home'),SERVER_PORT='8080',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',TOKENIZERS_PARALLELISM='false')
os.chdir(base/'service')
sys.path.insert(0,os.getcwd())
from config.settings import settings
for k,v in cfg.items():setattr(settings,k,v)
settings.WORKSPACE_DIR=str(base/'case')
settings.CORTEX_MODE='agent'
settings.EXECUTION_MODE='control'
settings.EMBEDDING_PRELOAD_ON_STARTUP=False
settings.EMBEDDING_LOCAL_FILES_ONLY=True
settings.MEMORY_SUMMARY_ENABLED=False
settings.DESKTOP_PET_ENABLED=False
settings.launch_at_startup=False
settings.SIMPLE_API_KEY=secrets.token_urlsafe(32)
settings.ALLOWED_CORS_ORIGINS='http://127.0.0.1:18946,http://localhost:18946'
from infra.local_session import proxy_secret
proxy_secret()
from api.main import app
# Record untruncated tool parameters in the private test directory for review.
from modules.security_system import tool_security_gate as gate
reviewer=next(t for t in vars(gate).values() if isinstance(t,type) and '_check_user_review' in vars(t))
check=reviewer._check_user_review
async def log_review(self,tool_name,tool_params,*args,**kwargs):
    with (base/'review.ndjson').open('a') as out:
        print(json.dumps([tool_name,tool_params],ensure_ascii=False,default=str),file=out)
    return await check(self,tool_name,tool_params,*args,**kwargs)
reviewer._check_user_review=log_review
import uvicorn
print('Cortex ready',settings.LARGE_MODEL_NAME,settings.CORTEX_MODE,settings.EXECUTION_MODE,flush=True)
uvicorn.run(app,host='127.0.0.1',port=8080,access_log=False,log_level="warning")
