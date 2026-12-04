"""按聊天页的方式取模型下拉清单：pageNo=1, pageSize=999, showStatusList=2,3"""
import json

import httpx

import proxy

tok = proxy.load_token()
H = {"x-access-token": tok, "Origin": "https://genai.shanghaitech.edu.cn",
     "Referer": "https://genai.shanghaitech.edu.cn/dialogue", "User-Agent": "Mozilla/5.0"}

r = httpx.get("https://genai.shanghaitech.edu.cn/htk/ai/aiModel/list", headers=H, timeout=60,
              params={"pageNo": 1, "pageSize": 999, "showStatusList": "2,3"})
j = r.json()
recs = (j.get("result") or {}).get("records") or []
print("模型条数:", len(recs))
print(f"{'aiName':26s} {'aiType':22s} {'root':12s} {'status':6s} {'show':4s} {'pay'}")
for rec in recs:
    print(f"{str(rec.get('aiName'))[:24]:26s} {str(rec.get('aiType'))[:20]:22s} "
          f"{str(rec.get('rootAiType'))[:10]:12s} {str(rec.get('status')):6s} "
          f"{str(rec.get('showStatus')):4s} {rec.get('payType')}")
