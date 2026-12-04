import asyncio,json,httpx
from pathlib import Path
from bench_daily_stream import request,user,old
async def main():
 rows=[]
 async with httpx.AsyncClient(timeout=100) as c:
  for m in [x['id'] for x in (await c.get(old.PROXY+'/models')).json()['data']]:
   msgs=[user('先调用 lookup 查询票号 BX-17。工具返回库存后，用库存减去预留量，只回答剩余数量的整数。')]; r=await request(c,old.PROXY,'dummy',m,msgs,True);tc=r['calls']; valid=r['ok'] and r['finish']=='tool_calls' and len(tc)==1 and tc[0]['function']['name']=='lookup' and json.loads(tc[0]['function']['arguments'])=={'ticket':'BX-17'}; follow=None
   if valid:
    msgs.extend([{'role':'assistant','content':None,'tool_calls':tc},{'role':'tool','tool_call_id':tc[0]['id'],'content':'库存=86，预留量=19'}]);follow=await request(c,old.PROXY,'dummy',m,msgs,True)
   rows.append(dict(model=m,call=r,follow=follow));print(m,valid,r['seconds'],r['heartbeats'],r.get('error'),(follow['text'].strip()=='67' and follow['ok'],follow['seconds'],follow.get('error')) if follow else None,flush=True);Path('bench_daily_tool_repeat_utf8.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf8')
asyncio.run(main())
