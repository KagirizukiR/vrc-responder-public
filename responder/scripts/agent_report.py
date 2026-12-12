import os
from datetime import datetime, timedelta, timezone
JST=timezone(timedelta(hours=9))
KINDS={'dedicated-subagent':'専任サブエージェント','adhoc-subagent':'随時サブエージェント','worker':'worker'}
ROLES=('snapshot','gateway','fallback','library','monitor','voice','gate','queue')
DISPLAY={'snapshot':'Agent Archibald','gateway':'Agent Iris','voice':'voice','gate':'gate'}
SLOT_MIN=10
FRESH_MIN=15
LOCAL_DIR=os.environ.get('AGENT_REPORT_LOCAL_DIR') or os.path.expanduser(
 '~/workspace/goals/discord-auto-posting-for-task-results/hidden_files/agent_watchdog/reports')
def display(role): return DISPLAY.get(role,role)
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
def _atomic(path,text):
    os.makedirs(os.path.dirname(path),exist_ok=True)
    tmp=path+'.tmp'+str(os.getpid())
    with open(tmp,'w',encoding='utf-8') as fh: fh.write(text)
    os.replace(tmp,path)
def _local(role,kind='dedicated',local_dir=None):
    return os.path.join(local_dir or LOCAL_DIR,kind,role)
def format_dedicated(role,result,when=None):
    if role not in ROLES: raise ValueError('bad role')
    stamp=(when or datetime.now(JST)).astimezone(JST)
    return ('【専任定期報告】\n専任 : '+display(role)+'（'+role+'）'
      +'\n結果 : '+str(result)+'\n日時 : '+stamp.strftime('%Y/%m/%d %H:%M')+' JST\n'),stamp
def write_dedicated(repo,role,result,when=None,local_dir=None):
    """定期報告をローカル最新版へ書く。Git公開はしない（webhook配送）。"""
    import json
    body,stamp=format_dedicated(role,result,when)
    d=_local(role,'dedicated',local_dir)
    _atomic(os.path.join(d,'latest.md'),body)
    _atomic(os.path.join(d,'stamp.json'),json.dumps(
        {'role':role,'epoch':int(stamp.timestamp()),
         'stamp':stamp.strftime('%Y%m%d-%H%M')},ensure_ascii=False))
    return 'local:reports/dedicated/'+role+'/latest.md'
def write_mechanical(repo,role,verdict,metrics,when=None,local_dir=None):
    """機械定期報告もローカル最新版のみ。同slotはNone（重複生成なし）。"""
    import json
    if role not in ROLES: raise ValueError('bad role')
    stamp=(when or datetime.now(JST)).astimezone(JST)
    slot=int(stamp.timestamp()//600*600)
    d=_local(role,'mechanical',local_dir)
    try:
        old=json.load(open(os.path.join(d,'stamp.json'),encoding='utf-8'))
        if old.get('slot')==slot: return None
    except Exception: pass
    mark='✅' if verdict=='alive' else '❌'
    lines=['【機械定期報告】'+display(role)+'（'+role+'）',
           mark+' 状態 : '+str(verdict)]
    for k in sorted(metrics or {}):
        v=metrics[k]
        if isinstance(v,(dict,list)) or v is None: continue
        lines.append('証拠 : '+str(k)+'='+str(v))
    lines.append('日時 : '+stamp.strftime('%Y/%m/%d %H:%M')+' JST')
    body='\n'.join(lines)+'\n'
    _atomic(os.path.join(d,'latest.md'),body)
    _atomic(os.path.join(d,'stamp.json'),json.dumps(
        {'role':role,'epoch':int(stamp.timestamp()),'slot':slot,
         'stamp':stamp.strftime('%Y%m%d-%H%M')},ensure_ascii=False))
    return 'local:reports/mechanical/'+role+'/latest.md',body
def _stamp(repo,role,kind='dedicated',local_dir=None):
    import glob,json,re
    try:
        e=json.load(open(os.path.join(_local(role,kind,local_dir),'stamp.json'),
                         encoding='utf-8'))['epoch']
        return datetime.fromtimestamp(int(e),JST)
    except Exception: pass
    if kind!='dedicated': return None
    best=None
    for p in glob.glob(os.path.join(repo,'news/agent_report/dedicated',role,'*.md')):
        m=re.search(r'(\d{8})-(\d{4})',os.path.basename(p))
        if m:
            t=datetime.strptime(m.group(1)+m.group(2),'%Y%m%d%H%M').replace(tzinfo=JST)
            best=max(best,t) if best else t
    return best
def _body(repo,role,kind='dedicated',local_dir=None):
    p=os.path.join(_local(role,kind,local_dir),'latest.md')
    if os.path.exists(p): return open(p,encoding='utf-8').read()
    last=_stamp(repo,role,kind,local_dir)
    if last and kind=='dedicated':
        p=os.path.join(repo,'news/agent_report/dedicated',role,
                       last.strftime('%Y%m%d-%H%M')+'.md')
        if os.path.exists(p): return open(p,encoding='utf-8').read()
    return ''
def _last(repo,role,local_dir=None): return _stamp(repo,role,'dedicated',local_dir)
def board(repo,now=None,local_dir=None):
    now=(now or datetime.now(JST)).astimezone(JST)
    lines=['【専任エージェント生存ボード】'+now.strftime('%Y/%m/%d %H:%M')+' JST（'+str(SLOT_MIN)+'分ごと定期報告、'+str(FRESH_MIN)+'分以内✅、欠落=死んでる疑い）']
    for role in ROLES:
        last=_last(repo,role,local_dir)
        if last is None: lines.append('❌ '+display(role)+' : 報告なし（未報告）')
        else:
            age=int((now-last).total_seconds()//60)
            mark='✅' if age<=FRESH_MIN else '❌ 欠落'
            lines.append(mark+' '+display(role)+' : 最終報告 '+last.strftime('%H:%M')+'（'+str(age)+'分前）')
    return '\n'.join(lines)+'\n'
def _post(url,content):
    import json,urllib.request
    req=urllib.request.Request(url,data=json.dumps({'content':content[:1900]}).encode(),
        headers={'Content-Type':'application/json',
                 'User-Agent':'DiscordBot (https://github.com/KagirizukiR/vrc-responder-public, 1.0)'})
    with urllib.request.urlopen(req,timeout=30) as r: return r.status
def post_board(repo):
    url=os.environ.get('DISCORD_WEBHOOK_URL_AGENT_REPORT','')
    if not url: return {'posted':False,'reason':'secret未登録'}
    return {'posted':True,'status':_post(url,board(repo))}
def role_secret(role): return 'DISCORD_WEBHOOK_URL_AGENT_'+role.upper()
def _role_text(role,last,body,now):
    head='【専任エージェント報告:'+display(role)+'（'+role+'）】'+now.strftime('%Y/%m/%d %H:%M')+' JST\n'
    if last is None: return head+'❌ '+display(role)+' : 報告なし（未報告、死んでる疑い）\n'
    age=int((now-last).total_seconds()//60)
    mark='✅' if age<=FRESH_MIN else '❌ 欠落'
    return head+mark+' '+display(role)+' : 最終報告 '+last.strftime('%H:%M')+'（'+str(age)+'分前）\n'+body
def role_board(repo,role,now=None,local_dir=None):
    if role not in ROLES: raise ValueError('bad role')
    now=(now or datetime.now(JST)).astimezone(JST)
    text=_role_text(role,_last(repo,role,local_dir),
                    _body(repo,role,'dedicated',local_dir),now)
    mech=_body(repo,role,'mechanical',local_dir)
    return text+mech if mech else text
def post_roles(repo,roles):
    out={}
    for role in roles:
        url=os.environ.get(role_secret(role),'')
        out[role]={'posted':True,'status':_post(url,role_board(repo,role))} if url else {'posted':False,'reason':'secret未登録:'+role_secret(role)}
    return out
def assert_fresh(repo,roles,now=None,local_dir=None):
    now=(now or datetime.now(JST)).astimezone(JST); out={}
    for role in roles:
        if role not in ROLES: raise ValueError('bad role')
        last=_last(repo,role,local_dir)
        age=None if last is None else int((now-last).total_seconds()//60)
        out[role]={'last':None if last is None else last.strftime('%Y/%m/%d %H:%M'),'age_min':age,'fresh_min':FRESH_MIN,'fresh':age is not None and age<=FRESH_MIN}
    return {'ok':all(v['fresh'] for v in out.values()),'roles':out}
def make_payload(repo='.',now=None,local_dir=None):
    """timer pushへ相乗りさせるwebhook配送payload（最新版のみ）。"""
    now=(now or datetime.now(JST)).astimezone(JST); roles={}
    for role in ROLES:
        last=_last(repo,role,local_dir)
        roles[role]={'epoch':int(last.timestamp()) if last else None,
                     'body':_body(repo,role,'dedicated',local_dir)[:1500] if role in ('snapshot','gateway') else '',
                     'mechanical':_body(repo,role,'mechanical',local_dir)[:800] if role in ('snapshot','gateway') else ''}
    return {'generated_epoch':int(now.timestamp()),'roles':roles,
            'board':board(repo,now,local_dir)}
def _payload_role_text(payload,role,now):
    r=(payload.get('roles') or {}).get(role) or {}
    last=(datetime.fromtimestamp(int(r['epoch']),JST)
          if r.get('epoch') else None)
    text=_role_text(role,last,r.get('body',''),now)
    return text+r['mechanical'] if r.get('mechanical') else text
def post_payload(path,roles,now=None):
    import json
    payload=json.load(open(path,encoding='utf-8'))
    now=(now or datetime.now(JST)).astimezone(JST); out={}
    for role in roles:
        if role not in ROLES: raise ValueError('bad role')
        url=os.environ.get(role_secret(role),'')
        out[role]=({'posted':True,'status':_post(
            url,_payload_role_text(payload,role,now))} if url else
            {'posted':False,'reason':'secret未登録:'+role_secret(role)})
    return out
def assert_payload_fresh(path,roles,now=None):
    import json
    payload=json.load(open(path,encoding='utf-8'))
    now=(now or datetime.now(JST)).astimezone(JST); out={}
    for role in roles:
        r=(payload.get('roles') or {}).get(role) or {}
        age=(int((now.timestamp()-int(r['epoch']))//60)
             if r.get('epoch') else None)
        out[role]={'age_min':age,'fresh_min':FRESH_MIN,
                   'fresh':age is not None and age<=FRESH_MIN}
    return {'ok':all(v['fresh'] for v in out.values()),'roles':out}
if __name__=='__main__':
    import argparse,json,sys
    a=argparse.ArgumentParser(); a.add_argument('--repo',default='.')
    a.add_argument('--post',action='store_true')
    a.add_argument('--post-roles',nargs='*',default=None)
    a.add_argument('--assert-fresh',nargs='*',default=None)
    a.add_argument('--make-payload',action='store_true')
    a.add_argument('--post-payload'); a.add_argument('--assert-payload')
    x=a.parse_args()
    if x.make_payload:
        print(json.dumps(make_payload(x.repo),ensure_ascii=False)); sys.exit(0)
    if x.assert_payload:
        r=assert_payload_fresh(x.assert_payload,x.assert_fresh or [])
        print(json.dumps(r,ensure_ascii=False)); sys.exit(0 if r['ok'] else 1)
    if x.post_payload:
        print(json.dumps(post_payload(x.post_payload,x.post_roles or []),
                         ensure_ascii=False)); sys.exit(0)
    if x.assert_fresh is not None:
        r=assert_fresh(x.repo,x.assert_fresh)
        print(json.dumps(r,ensure_ascii=False)); sys.exit(0 if r['ok'] else 1)
    if x.post_roles is not None:
        print(json.dumps(post_roles(x.repo,x.post_roles),ensure_ascii=False))
    else:
        print(json.dumps(post_board(x.repo),ensure_ascii=False) if x.post else board(x.repo),
              end='' if not x.post else '\n')
