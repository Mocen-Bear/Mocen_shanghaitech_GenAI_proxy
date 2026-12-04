"""Compare advertised proxy models and the previous benchmark's external routes, using complete streams."""
import asyncio
import json
import time
from pathlib import Path
import httpx
import bench_all as old

OUT = Path('bench_daily_stream_results.json')
TASKS = {
 'logic': ('A、B、C各是骑士或骗子。骑士永远说真话，骗子永远说假话。A说B是骗子，B说C是骗子，C说A和B都是骗子。按ABC顺序只输出三个汉字，用真代表骑士，假代表骗子。','假真假'),
 'trace': ('Python代码如下，不运行工具。只输出print的结果。\na=[[1],[2]]; b=a[:]; b[0]+=[3]; b[1]=[4]; a.append(b[0]); b[0].append(5); print(sum(map(sum,a)),sum(map(sum,b)))','20 13'),
 'extract': (old.LONG_TEXT+'\n求本次发票设备本体金额合计。只输出整数，不加千位分隔。','45380'),
 'json': ('严格输出 JSON 对象：订单甲3件每件7元；订单乙2件每件11元，退回乙1件。仅含整数键值对 件数、金额，表示退货后净值。',{'件数':4,'金额':32}),
}
TOOLS=[{'type':'function','function':{'name':'lookup','description':'读取指定票号的库存记录','parameters':{'type':'object','properties':{'ticket':{'type':'string'}},'required':['ticket']}}}]

def user(s):return {'role':'user','content':s}
async def request(c,base,key,model,msg,tools=False):
    now=time.monotonic; t=prev=now(); row=dict(ok=False,first=None,max_gap=0,heartbeats=0,done=False,finish=None,text='',calls=[]); calls={}
    def gap(end):return round(end-prev,2)
    async def run():
        nonlocal prev
        body=dict(model=model,messages=msg,stream=True,max_tokens=1200)
        if tools: body['tools']=TOOLS
        async with c.stream('POST',base+'/chat/completions',json=body,headers={'Authorization':'Bearer '+key}) as r:
            row['http']=r.status_code
            if r.status_code!=200:return
            async for line in r.aiter_lines():
                if line.startswith(':'):row['heartbeats']+=1
                if not line.startswith('data:'):continue
                data=line[5:].strip()
                if data=='[DONE]':row['done']=True;break
                obj=json.loads(data)
                if 'error' in obj:row['error']='SSE error: '+str(obj['error'])[:100];break
                for ch in obj.get('choices') or []:
                    d=ch.get('delta') or {}; piece=d.get('content') or ''; tc=d.get('tool_calls') or []
                    if piece or tc:
                        n=now();row['max_gap']=max(row['max_gap'],gap(n));prev=n
                        if row['first'] is None:row['first']=round(n-t,2)
                    row['text']+=piece
                    for x in tc:
                        v=calls.setdefault(x.get('index',0),{'id':'','type':'function','function':{'name':'','arguments':''}}); v['id']+=x.get('id') or ''; f=x.get('function') or {}
                        for k in ('name','arguments'):v['function'][k]+=f.get(k) or ''
                    if ch.get('finish_reason'):row['finish']=ch['finish_reason']
    try:await asyncio.wait_for(run(),100)
    except Exception as e:row['error']=type(e).__name__
    row.update(seconds=round(now()-t,2),max_gap=max(row['max_gap'],gap(now())),calls=list(calls.values()));row['ok']=bool(row['first'] is not None and row['done'] and row['finish'] in ('stop','tool_calls') and not row.get('error'));return row

async def model_run(c,entry):
    _,base,key,m,p=entry; rows={}; grades={}
    for task,(prompt,expected) in TASKS.items():
        r=rows[task]=await request(c,base,key,m,[user(prompt)]); val=r['text'].strip()
        if isinstance(expected,dict):
            try:val=json.loads(val)
            except ValueError:pass
        grades[task]=val==expected if r['ok'] else None
    msgs=[user('先调用 lookup 查询票号 BX-17。工具返回库存后，用库存减去预留量，只回答剩余数量的整数。')];r=rows['tool']=await request(c,base,key,m,msgs,True);tc=r['calls']; correct=False
    if r['ok'] and len(tc)==1:
        try:correct=r['finish']=='tool_calls' and bool(tc[0]['id']) and tc[0]['function']['name']=='lookup' and json.loads(tc[0]['function']['arguments'])=={'ticket':'BX-17'}
        except ValueError:pass
    grades['tool']=correct if r['ok'] else None;grades['loop']=None
    if correct:
        msgs.extend([{'role':'assistant','content':None,'tool_calls':tc},{'role':'tool','tool_call_id':tc[0]['id'],'content':'库存=73，预留量=18'}]);r=rows['loop']=await request(c,base,key,m,msgs,True);grades['loop']=(r['text'].strip()=='55' and not r['calls']) if r['ok'] else None
    print(p,m,grades,[(k,v['http'] if 'http' in v else v.get('error'),v['max_gap'],v['ok']) for k,v in rows.items()],flush=True);return dict(provider=p,model=m,grades=grades,requests=rows)

async def main():
    async with httpx.AsyncClient(timeout=100) as c:
        models=(await c.get(old.PROXY+'/models')).json()['data']; groups={'school-genai':[(None,old.PROXY,'dummy',x['id'],'school-genai') for x in models]}
        for e in old.MODELS:
            if e[4]!='school-genai':groups.setdefault(e[4],[]).append(e)
        results=[]
        async def group(entries):
            for e in entries:
                results.append(await model_run(c,e));OUT.write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
        await asyncio.gather(*(group(entries) for entries in groups.values()))
if __name__=='__main__':asyncio.run(main())
