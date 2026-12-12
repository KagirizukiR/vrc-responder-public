import os
from datetime import datetime, timedelta, timezone

JST=timezone(timedelta(hours=9))
KINDS={'dedicated-subagent':'専任サブエージェント','adhoc-subagent':'随時サブエージェント','worker':'worker'}

def format_report(kind,assignee,task,result,when=None):
    if kind not in KINDS: raise ValueError('bad kind')
    if not all(str(x).strip() for x in (assignee,task,result)): raise ValueError('required field empty')
    stamp=(when or datetime.now(JST)).astimezone(JST)
    return ('【エージェント報告】\n種別 : '+KINDS[kind]+'\n担当 : '+str(assignee)
      +'\nタスク : '+str(task)+'\n結果 : '+str(result)
      +'\n日時 : '+stamp.strftime('%Y/%m/%d %H:%M')+' JST\n')

def write_report(repo,kind,assignee,task,result,when=None):
    stamp=(when or datetime.now(JST)).astimezone(JST)
    rel='news/agent_report/'+stamp.strftime('%Y%m%d-%H%M')+'-report.md'
    n=2
    while os.path.exists(os.path.join(repo,rel)):
        rel='news/agent_report/'+stamp.strftime('%Y%m%d-%H%M')+'-report-'+str(n)+'.md'; n+=1
    path=os.path.join(repo,rel)
    os.makedirs(os.path.dirname(path),exist_ok=True)
    with open(path,'x',encoding='utf-8') as fh:
        fh.write(format_report(kind,assignee,task,result,stamp))
    return rel

ROLES=('snapshot','gateway','fallback','library','monitor','voice','gate','queue')
DISPLAY={'snapshot':'Agent Archibald','gateway':'Agent Iris'}
def display(role): return DISPLAY.get(role,role)
SLOT_MIN=10
FRESH_MIN=15
def _reports_root(repo):
 repo=os.path.abspath(os.path.expanduser(str(repo)))
 hidden=os.path.normpath(os.path.join(repo,'..','goals','discord-auto-posting-for-task-results','hidden_files','agent_watchdog','reports'))
 return hidden if os.path.basename(repo)=='vrc-news-discord' else os.path.join(repo,'reports')
def _atomic(path,text):
 os.makedirs(os.path.dirname(path),exist_ok=True)
 tmp=path+'.tmp'
 with open(tmp,'w',encoding='utf-8') as fh: fh.write(text)
 os.replace(tmp,path)
def _write_latest(repo,kind,role,body,stamp):
 import json
 d=os.path.join(_reports_root(repo),kind,role)
 _atomic(os.path.join(d,'latest.md'),body)
 _atomic(os.path.join(d,'stamp.json'),json.dumps({'epoch':int(stamp.timestamp()),'stamp':stamp.strftime('%Y%m%d-%H%M')})+'\n')
 return os.path.join(d,'latest.md')
def write_dedicated(repo,role,result,when=None):
 if role not in ROLES: raise ValueError('bad role')
 stamp=(when or datetime.now(JST)).astimezone(JST)
 body='【専任定期報告】\n専任 : '+display(role)+'（'+role+'）'+'\n結果 : '+str(result)+'\n日時 : '+stamp.strftime('%Y/%m/%d %H:%M')+' JST\n'
 return _write_latest(repo,'dedicated',role,body,stamp)
def mechanical_template(role,verdict,metrics):
 mark='✅' if verdict=='alive' else '❌'
 lines=['【機械定期報告】'+display(role)+'（'+role+'）',mark+' 状態 : '+str(verdict)]
 for k in sorted(metrics or {}):
  v=(metrics or {})[k]
  if not isinstance(v,(dict,list)): lines.append('証拠 : '+str(k)+'='+str(v))
 return '\n'.join(lines)+'\n'
def write_mechanical(repo,role,verdict,metrics,when=None):
 if role not in ROLES: raise ValueError('bad role')
 stamp=(when or datetime.now(JST)).astimezone(JST)
 slot=int(stamp.timestamp()//600*600)
 d=os.path.join(_reports_root(repo),'mechanical',role)
 try:
  import json
  old=int(json.load(open(os.path.join(d,'stamp.json'),encoding='utf-8')).get('epoch',0))
  if int(old//600*600)==slot: return None
 except Exception: pass
 body=mechanical_template(role,verdict,metrics)
 return _write_latest(repo,'mechanical',role,body,stamp),body
def _stamp_epoch(repo,kind,role):
 import json
 try: return int(json.load(open(os.path.join(_reports_root(repo),kind,role,'stamp.json'),encoding='utf-8'))['epoch'])
 except Exception: return None
def _latest_body(repo,kind,role):
 try: return open(os.path.join(_reports_root(repo),kind,role,'latest.md'),encoding='utf-8').read()
 except Exception: return ''
def _last(repo,role):
 epoch=_stamp_epoch(repo,'dedicated',role)
 if epoch: return datetime.fromtimestamp(epoch,JST)
 import glob,re
 best=None
 for p in glob.glob(os.path.join(repo,'news/agent_report/dedicated',role,'*.md')):
  m=re.search(r'(\d{8})-(\d{4})',os.path.basename(p))
  if m:
   t=datetime.strptime(m.group(1)+m.group(2),'%Y%m%d%H%M').replace(tzinfo=JST)
   best=max(best,t) if best else t
 return best
def board(repo,now=None):
 now=(now or datetime.now(JST)).astimezone(JST)
 lines=['【専任エージェント生存ボード】'+now.strftime('%Y/%m/%d %H:%M')+' JST（'+str(SLOT_MIN)+'分ごと定期報告、'+str(FRESH_MIN)+'分以内✅、欠落=死んでる疑い）']
 for role in ROLES:
  last=_last(repo,role)
  if last is None: lines.append('❌ '+display(role)+' : 報告なし（未報告）')
  else:
   age=int((now-last).total_seconds()//60)
   mark='✅' if age<=FRESH_MIN else '❌ 欠落'
   lines.append(mark+' '+display(role)+' : 最終報告 '+last.strftime('%H:%M')+'（'+str(age)+'分前）')
 return '\n'.join(lines)+'\n'
def _post(url,content):
 import json,urllib.request
 req=urllib.request.Request(url,data=json.dumps({'content':content[:1900]}).encode(),headers={'Content-Type':'application/json','User-Agent':'DiscordBot (https://github.com/KagirizukiR/vrc-responder-public, 1.0)'})
 with urllib.request.urlopen(req,timeout=30) as r: return r.status
def post_board(repo):
 url=os.environ.get('DISCORD_WEBHOOK_URL_AGENT_REPORT','')
 if not url: return {'posted':False,'reason':'secret未登録'}
 return {'posted':True,'status':_post(url,board(repo))}
def role_secret(role): return 'DISCORD_WEBHOOK_URL_AGENT_'+role.upper()
def role_board(repo,role,now=None):
 if role not in ROLES: raise ValueError('bad role')
 now=(now or datetime.now(JST)).astimezone(JST); last=_last(repo,role)
 head='【専任エージェント報告:'+display(role)+'（'+role+'）】'+now.strftime('%Y/%m/%d %H:%M')+' JST\n'
 if last is None: return head+'❌ '+display(role)+' : 報告なし（未報告、死んでる疑い）\n'
 age=int((now-last).total_seconds()//60)
 mark='✅' if age<=FRESH_MIN else '❌ 欠落'
 body=_latest_body(repo,'dedicated',role)
 if not body:
  p=os.path.join(repo,'news/agent_report/dedicated',role,last.strftime('%Y%m%d-%H%M')+'.md')
  if os.path.exists(p): body=open(p,encoding='utf-8').read()
 return head+mark+' '+display(role)+' : 最終報告 '+last.strftime('%H:%M')+'（'+str(age)+'分前）\n'+body
def post_roles(repo,roles):
 out={}
 for role in roles:
  url=os.environ.get(role_secret(role),'')
  out[role]={'posted':True,'status':_post(url,role_board(repo,role))} if url else {'posted':False,'reason':'secret未登録:'+role_secret(role)}
 return out
def make_payload(repo,now=None):
 now=(now or datetime.now(JST)).astimezone(JST)
 roles={}
 for role in ROLES:
  epoch=_stamp_epoch(repo,'dedicated',role) or 0
  # 本文は役別webhook対象のsnapshot/gatewayだけ。公開repoへ他役本文を出さない。
  body=_latest_body(repo,'dedicated',role)[:800] if role in ('snapshot','gateway') else ''
  mech=_latest_body(repo,'mechanical',role)[:800] if role in ('snapshot','gateway') else ''
  roles[role]={'epoch':int(epoch),'body':body,'mechanical':mech}
 return {'generated_epoch':int(now.timestamp()),'roles':roles,'board':board(repo,now)}
def _load_payload(path):
 import json
 return json.load(open(path,encoding='utf-8'))
def payload_role_content(payload,role,now=None):
 now=(now or datetime.now(JST)).astimezone(JST)
 item=(payload.get('roles') or {}).get(role) or {}
 epoch=int(item.get('epoch') or 0)
 age=int((now.timestamp()-epoch)//60) if epoch else 9999
 mark='✅' if age<=FRESH_MIN else '❌ 欠落'
 head='【専任エージェント報告:'+display(role)+'（'+role+'）】'+now.strftime('%Y/%m/%d %H:%M')+' JST\n'
 last=datetime.fromtimestamp(epoch,JST).strftime('%H:%M') if epoch else 'なし'
 return (head+mark+' '+display(role)+' : 最終報告 '+last+'（'+str(age)+'分前）\n'
  +str(item.get('body') or '')+str(item.get('mechanical') or ''))[:1900]
def post_payload(path,roles):
 payload=_load_payload(path); out={}
 for role in roles:
  if role not in ROLES: raise ValueError('bad role')
  url=os.environ.get(role_secret(role),'')
  out[role]={'posted':True,'status':_post(url,payload_role_content(payload,role))} if url else {'posted':False,'reason':'secret未登録:'+role_secret(role)}
 return out
def assert_payload_fresh(path,roles,now=None):
 now=(now or datetime.now(JST)).astimezone(JST); payload=_load_payload(path); out={}
 for role in roles:
  epoch=int(((payload.get('roles') or {}).get(role) or {}).get('epoch') or 0)
  age=int(now.timestamp()-epoch) if epoch else 999999
  out[role]={'epoch':epoch,'age_secs':age,'fresh':age<=FRESH_MIN*60}
 if not all(v['fresh'] for v in out.values()): raise ValueError('stale payload: '+str(out))
 return out
if __name__=='__main__':
 import argparse,json
 a=argparse.ArgumentParser(); a.add_argument('--repo',default='.'); a.add_argument('--post',action='store_true'); a.add_argument('--post-roles',nargs='*',default=None); a.add_argument('--post-payload'); a.add_argument('--assert-payload'); a.add_argument('--assert-fresh',nargs='*',default=None); x=a.parse_args()
 if x.assert_payload: print(json.dumps(assert_payload_fresh(x.assert_payload,x.assert_fresh or []),ensure_ascii=False))
 elif x.post_payload: print(json.dumps(post_payload(x.post_payload,x.post_roles or []),ensure_ascii=False))
 elif x.post_roles is not None: print(json.dumps(post_roles(x.repo,x.post_roles),ensure_ascii=False))
 else: print(json.dumps(post_board(x.repo),ensure_ascii=False) if x.post else board(x.repo),end='' if not x.post else '\n')
