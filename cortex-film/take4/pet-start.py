from client import api

persona=api("POST", "/stream/pet/personas",json={"name":"洛可 · 拍摄","prompt":"你叫洛可，是桌面搭档。短句，自然，有一点幽默。当前正在整理 DSH 插件交接。等待时若对「会话中断」有想法，主动用 <say>短句</say> 跟主人打个招呼，问要不要看最终建议。不要重复。在与主人对话时，可以调用表情和弹窗工具，每次最多一个动作。只接触明确授权的演示文件。"})
if persona.get("success"):
    api("POST", "/stream/pet/personas/"+str(persona["data"]["id"])+"/activate")
cfg=api("PUT","/stream/pet/config",json={"loop_type":"custom","self_exploration_enabled":False,"min_think_interval":10.0,"max_loop_rounds":3,"idle_backoff_max":1,"voice_enabled":True,"realtime_voice":False,"auto_speak":True,"proactive_speak":True,"tools_enabled":True,"api_format":"openai","api_provider":"openai","api_url":"","api_model":"","tools_whitelist":["pet_control_action","send_sticker","pet_send_popup","pet_send_voice"]})
print("pet",cfg.get("success"))
print("enabled",api("PUT","/config/DESKTOP_PET_ENABLED",json={"value":True}).get("success"))
