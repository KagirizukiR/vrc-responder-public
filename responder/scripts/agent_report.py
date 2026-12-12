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

ROLES=('snapshot','gateway','fallback','library','monitor')
DISPLAY={'snapshot':'Agent Archibald','gateway':'Agent Iris'}
def display(role): return DISPLAY.get(role,role)
SLOT_MIN=10
def write_dedicated(repo,role,result,when=None):
 if role not in ROLES: raise ValueError('bad role')
 stamp=(when or datetime.now(JST)).astimezone(JST)
 rel='news/agent_report/dedicated/'+role+'/'+stamp.strftime('%Y%m%d-%H%M')+'.md'
 path=os.path.join(repo,rel); os.makedirs(os.path.dirname(path),exist_ok=True)
 with open(path,'w',encoding='utf-8') as fh:
  fh.write('【専任定期報告】\n専任 : '+display(role)+'（'+role+'）'+'\n結果 : '+str(result)+'\n日時 : '+stamp.strftime('%Y/%m/%d %H:%M')+' JST\n')
 return rel
def _last(repo,role):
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
 lines=['【専任エージェント生存ボード】'+now.strftime('%Y/%m/%d %H:%M')+' JST（'+str(SLOT_MIN)+'分ごと定期報告、欠落=死んでる疑い）']
 for role in ROLES:
  last=_last(repo,role)
  if last is None: lines.append('❌ '+display(role)+' : 報告なし（未報告）')
  else:
   age=int((now-last).total_seconds()//60)
   mark='✅' if age<=SLOT_MIN else '❌ 欠落'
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
 mark='✅' if age<=SLOT_MIN else '❌ 欠落'
 body=''
 p=os.path.join(repo,'news/agent_report/dedicated',role,last.strftime('%Y%m%d-%H%M')+'.md')
 if os.path.exists(p): body=open(p,encoding='utf-8').read()
 return head+mark+' '+display(role)+' : 最終報告 '+last.strftime('%H:%M')+'（'+str(age)+'分前）\n'+body
def post_roles(repo,roles):
 out={}
 for role in roles:
  url=os.environ.get(role_secret(role),'')
  out[role]={'posted':True,'status':_post(url,role_board(repo,role))} if url else {'posted':False,'reason':'secret未登録:'+role_secret(role)}
 return out
if __name__=='__main__':
 import argparse,json
 a=argparse.ArgumentParser(); a.add_argument('--repo',default='.'); a.add_argument('--post',action='store_true'); a.add_argument('--post-roles',nargs='*',default=None); x=a.parse_args()
 if x.post_roles is not None: print(json.dumps(post_roles(x.repo,x.post_roles),ensure_ascii=False))
 else: print(json.dumps(post_board(x.repo),ensure_ascii=False) if x.post else board(x.repo),end='' if not x.post else '\n')
