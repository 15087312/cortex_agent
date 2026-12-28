from pathlib import Path
import requests
work=Path(__file__).resolve().parents[1]/'work/recall'
origin='http://127.0.0.1:18953'
session=requests.Session()
session.trust_env=False
session.headers.update({'Origin':origin})
r=session.post(origin+'/api/config/client-session',timeout=10)
r.raise_for_status()
session.headers['X-API-Key']=r.json()['data']['session_token']
def api(method, path, **kwargs):
    response=session.request(method,origin+'/api'+path,timeout=30,**kwargs)
    response.raise_for_status()
    return response.json()
