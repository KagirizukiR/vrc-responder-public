"""秒数記録＋wake状態機械: 実区間のみ記録(待機/生存除く)、state台帳集約、例外時も残す。
wake queued→delivered(配送証明≠着手)→started→progress→closed(理由一意、再queueはattempt+1)。"""
import functools,json,os,time,uuid
from contextlib import contextmanager
PHASES=("receive","cache","collate","extract","context","decision",
 "claim_typing","wake","worker","enqueue_finish","direct_post","ledger_close")
PROCESSES=("receive","fetch","cache","collate","extract","context","decision",
 "generate","claim","typing","claim_typing","wake","worker","enqueue",
 "enqueue_finish","post","direct_post","delivery","publish","sync","packet",
 "diagnosis","error_collect","watchdog","component","ledger_close")
DECISION_PHASES=("collate","extract","context","decision")
CAP=200
WAKE_STATES=("queued","delivered","started","progress","closed")
CLOSE_REASONS=("posted","enqueued","rejected","failed","reacted",
 "already_closed","superseded","expired","closed_evidence")
_TRANSITIONS={"queued":"queued delivered started progress closed",
 "delivered":"queued started progress closed",
 "started":"queued progress closed","progress":"queued progress closed"}
_LEGACY=dict.fromkeys(("woken","fallback","wake"),"queued")
_DEADLINE={"started":360,"progress":360,"queued":120,"delivered":120}
def _queued_epoch(e):return float(e.get("queued_epoch") or e.get("woken_epoch") or 0)
def _epoch(v):return time.time() if v is None else float(v)
START_DEADLINE_S,PROGRESS_DEADLINE_S,AGING_S=120,360,180
def _name(v):
 v=str(v).strip()[:80] if v is not None else ""
 return v or None
def elapsed_ms(start,end=None):
 return round(((time.monotonic() if end is None else end)-start)*1000,1)
def age_ms(epoch,now_epoch=None):
 try:return max(0,int(((time.time() if now_epoch is None else now_epoch)-float(epoch))*1000))
 except (TypeError,ValueError):return None
def state_path(repo=None):
 env=os.environ.get("PHASE_TIMING_STATE")
 if env:return env
 repo=repo or os.path.abspath(os.path.join(os.path.dirname(
  os.path.abspath(__file__)),"..",".."))
 return os.path.join(repo,"responder","state","phase_timing.json")
def priority_for(component=None,mention_kind=None):
 """応答0<直近1<定期2<長期3。mentionは応答扱い。"""
 if component=="response" or mention_kind:return 0
 return {"recent":1,"post":1,"periodic":2,"longterm":3}.get(component,1)
def effective_priority(entry,now_epoch=None):
 """AGING_Sごとに1段昇格(下限0、飢餓防止)。"""
 base=int(entry.get("priority",1))
 wait=max(0.0,_epoch(now_epoch)-_queued_epoch(entry))
 return max(0,base-int(wait//AGING_S)) if wait else base
def wake_sort_key(entry,now_epoch=None):
 # primary wake優先: fallbackより先に配送し、着手機会を保証する。
 lane_rank=1 if entry.get("lane")=="fallback" or entry.get("jurisdiction")=="fallback" else 0
 return (lane_rank,effective_priority(entry,now_epoch),_queued_epoch(entry))
def new_wake_entry(target_id,wake_id=None,trace_id=None,component=None,
  priority=None,now_epoch=None,lane="primary"):
 t=_epoch(now_epoch)
 return {"status":"queued","target_id":str(target_id),"wake_id":wake_id,
  "trace_id":trace_id,"component":component,"lane":lane,"attempt":1,
  "priority":priority_for(component) if priority is None else int(priority),
  "queued_epoch":t,"woken_epoch":t,"deadline_epoch":t+START_DEADLINE_S}
def transition(entry,to,reason=None,now_epoch=None):
 """遷移検証+記録。不正(closedから等)はFalse無変更。"""
 to=_LEGACY.get(to,to);cur=_LEGACY.get(entry.get("status"),
  entry.get("status") or "queued")
 if to=="started" and cur in ("started","progress"):to="progress"
 if to not in _TRANSITIONS.get(cur,"").split():return False
 t=_epoch(now_epoch)
 if to=="queued" and (cur!="queued" or reason):
  entry["attempt"]=int(entry.get("attempt") or 1)+1
  entry["requeued_epoch"]=t
 entry["status"]=to
 if to!="queued" or not entry.get("queued_epoch"):
  entry[to+"_epoch"]=t
 if to=="queued":
  # 未完120秒再wake(MODULES仕様)。投稿間隔ブレーキではない。
  entry["deadline_epoch"]=t+120
 elif to=="delivered":
  # 配送証明は着手ではない。未着手は120秒で再駆動する。
  entry["deadline_epoch"]=t+120
 elif to in _DEADLINE:entry["deadline_epoch"]=t+_DEADLINE[to]
 if to in ("started","progress"):
  entry["heartbeat_epoch"]=t
  if not entry.get("start_latency_ms"):
   entry["started_epoch"]=entry.get("started_epoch") or t
   entry["start_latency_ms"]=age_ms(_queued_epoch(entry) or None,entry["started_epoch"])
 if reason:entry["last_reason"]=str(reason)[:80]
 if to=="closed":
  entry["close_reason"]=reason if reason in CLOSE_REASONS else "closed_evidence"
  entry["age_ms"]=age_ms(entry.get("woken_epoch") or _queued_epoch(entry) or None,t)
 return True
def wake_ledger_update(path,target_id,to,reason=None,now_epoch=None,**fields):
 """wake_ledger 1件をlock下で遷移。失敗しても例外なし。"""
 if not path or target_id is None:return None
 try:
  import fcntl
  os.makedirs(os.path.dirname(os.path.abspath(path)),exist_ok=True)
  with open(path+".lock","a+",encoding="utf-8") as lock:
   fcntl.flock(lock,fcntl.LOCK_EX)
   try:
    with open(path,encoding="utf-8") as fh:data=json.load(fh)
   except (OSError,ValueError):data={}
   targets=data.setdefault("targets",{}) if isinstance(data,dict) else {}
   tid=str(target_id);entry=targets.get(tid)
   if not isinstance(entry,dict):
    entry=new_wake_entry(tid,now_epoch=now_epoch);targets[tid]=entry
   entry.update({k:v for k,v in fields.items() if v is not None})
   ok=transition(entry,to,reason,now_epoch);tmp=path+".tmp-%d"%os.getpid()
   with open(tmp,"w",encoding="utf-8") as fh:
    json.dump(data,fh,ensure_ascii=False,separators=(",",":"),
     sort_keys=True);fh.write("\n")
   os.replace(tmp,path);return entry if ok else None
 except Exception:return None
class Trace:
 """mark/span/add累積。全recordへtrace/target/module/process刻印。"""
 def __init__(self,start=None,phase_ms=None,module=None,process=None,
   records=None,trace_id=None,target_id=None):
  self.start=self.last=time.monotonic() if start is None else start
  self.module,self.process=_name(module),_name(process)
  self.trace_id=_name(trace_id) or uuid.uuid4().hex[:16]
  self.target_id=str(target_id) if target_id is not None else None
  self.phase_ms={_name(k):float(v) for k,v in (phase_ms or {}).items()
   if _name(k) and isinstance(v,(int,float))}
  self.records=[dict(r) for r in (records or []) if isinstance(r,dict)]
  self._seq=len(self.records)
 def _rec(self,name,ms,module=None,ok=True,error=None,aggregate=False):
  self._seq+=1
  r={"module":_name(module) or self.module,"process":name,
   "ms":round(float(ms),1),"ok":bool(ok),"trace_id":self.trace_id,
   "seq":self._seq}
  if self.target_id:r["target_id"]=self.target_id
  if aggregate:r["aggregate"]=True
  if error:r["error"]=str(error)[:200]
  self.records.append(r);return r
 def reset_clock(self,at=None):
  """区間外の待機・前処理を次のmarkへ混ぜない。"""
  self.last=time.monotonic() if at is None else at;return self
 def mark(self,name,at=None,module=None,ok=True,error=None):
  at=time.monotonic() if at is None else at;name=_name(name)
  if name:
   ms=elapsed_ms(self.last,at)
   self.phase_ms[name]=round(self.phase_ms.get(name,0)+ms,1)
   self._rec(name,ms,module,ok,error)
  self.last=at;return self
 def add(self,name,ms,module=None,ok=True,error=None):
  """外部計測加算(時計は進めない)。"""
  name=_name(name)
  if name and isinstance(ms,(int,float)):
   self.phase_ms[name]=round(self.phase_ms.get(name,0)+ms,1)
   self._rec(name,ms,module,ok,error)
  return self
 @contextmanager
 def span(self,name,module=None,aggregate=False):
  t0=time.monotonic()
  try:yield self
  except BaseException as e:
   ok=isinstance(e,SystemExit) and e.code in (None,0)
   self.add(name,elapsed_ms(t0),module,ok=ok,
    error=None if ok else "%s: %s"%(type(e).__name__,e));raise
  else:
   ms=elapsed_ms(t0)
   if aggregate:self._rec(_name(name),ms,module,aggregate=True)
   else:self.add(name,ms,module)
  finally:self.last=max(self.last,time.monotonic())
 def summary(self):
  total=round(sum(self.phase_ms.values()),1)
  out={"phase_ms":dict(self.phase_ms),
   "phase_s":{k:round(v/1000,3) for k,v in self.phase_ms.items()},
   "decision_ms":round(sum(self.phase_ms.get(k,0)
    for k in DECISION_PHASES),1),
   "total_ms":total,"total_s":round(total/1000,3),
   "trace_id":self.trace_id}
  for k in ("target_id","module","process"):
   if getattr(self,k):out[k]=getattr(self,k)
  return out
 def error_payload(self,exc=None):
  """エラーモジュールが集める形。records含むがpacketへは入れない。"""
  out=self.summary();out.update(records=list(self.records),
   ok=all(r.get("ok",True) for r in self.records))
  if exc is not None:out["error"]={"type":type(exc).__name__,
   "message":str(exc)[:500]}
  return out
 def record_outcome(self,outcome):
  r=self._rec("decision",0,aggregate=True)
  r["outcome"]=str(outcome)[:80];return r
 def merge(self,payload):
  payload.update(self.summary());return payload
 def persist(self,path=None,repo=None,ok=None,error=None):
  return persist(path or state_path(repo),self,ok=ok,error=error)
def persist(path,trace,ok=None,error=None):
 """state台帳集約。uid照合で二重計上なし、失敗しても止めない。"""
 try:
  import fcntl
  os.makedirs(os.path.dirname(os.path.abspath(path)),exist_ok=True)
  with open(path+".lock","a+",encoding="utf-8") as lock:
   fcntl.flock(lock,fcntl.LOCK_EX)
   try:
    with open(path,encoding="utf-8") as fh:data=json.load(fh)
   except (OSError,ValueError):data={}
   if not isinstance(data,dict):data={}
   recs=[r for r in data.get("records") or [] if isinstance(r,dict)]
   totals=data.get("totals") if isinstance(data.get("totals"),dict) else {}
   seen=set(data.get("seen") or [])
   new=list(trace.records)
   if not new and trace.process:
    new=[{"module":trace.module,"process":trace.process,
     "ms":trace.summary()["total_ms"],"ok":True,
     "trace_id":trace.trace_id,"seq":0,"aggregate":True}]
   for i,r0 in enumerate(new):
    uid="%s:%s"%(r0.get("trace_id") or trace.trace_id,r0.get("seq",i))
    if uid in seen:continue
    seen.add(uid);r=dict(r0);r.setdefault("module",trace.module)
    r.setdefault("trace_id",trace.trace_id)
    if trace.target_id:r.setdefault("target_id",trace.target_id)
    if ok is not None and i==len(new)-1:r["ok"]=bool(ok)
    if error and i==len(new)-1:r["error"]=str(error)[:200]
    r["at"]=int(time.time());recs.append(r)
    key="%s/%s"%(r.get("module") or "-",r.get("process") or "-")
    t=totals.setdefault(key,{"count":0,"total_ms":0.0,"errors":0,"last_ms":0})
    t["count"]+=1;t["total_ms"]=round(t["total_ms"]+float(r.get("ms") or 0),1)
    t["last_ms"]=r.get("ms");t["errors"]+=0 if r.get("ok",True) else 1
   tmp=path+".tmp-%d"%os.getpid()
   with open(tmp,"w",encoding="utf-8") as fh:
    json.dump({"records":recs[-CAP:],"totals":totals,
     "seen":sorted(seen)[-2000:]},fh,ensure_ascii=False,
     separators=(",",":"),sort_keys=True);fh.write("\n")
   os.replace(tmp,path)
  return True
 except Exception:
  return False
def _ok_of(result):
 if isinstance(result,int) and not isinstance(result,bool):return result==0
 if isinstance(result,dict):
  return not str(result.get("status") or "").startswith(("error","fail"))
 return True
def entry(module,process,sink=None,repo=None):
 """入口共通計装(aggregate、例外時exc.timing、常駐loop不可)。"""
 def deco(fn):
  @functools.wraps(fn)
  def wrap(*a,**kw):
   data=a[0] if a and isinstance(a[0],dict) else kw
   t=Trace(module=module,process=process,
    trace_id=data.get("trace_id"),target_id=data.get("target_id"))
   # 出入記録: 値でなくキー名と件数だけ（実値・個人情報を残さない）。
   io={"in":sorted(str(k) for k in data)[:40]}
   try:
    with t.span(process,module,aggregate=True):result=fn(*a,**kw)
   except BaseException as e:
    io["error"]=type(e).__name__
    if t.records:t.records[-1]["io"]=io
    e.timing=t.error_payload(e);t.persist(sink,repo);raise
   if isinstance(result,dict):
    io["out"]={str(k):(len(v) if isinstance(v,(list,dict,str))
     else type(v).__name__) for k,v in list(result.items())[:40]}
   elif isinstance(result,(list,tuple)):io["out"]={"count":len(result)}
   else:io["out"]={"type":type(result).__name__}
   if t.records:t.records[-1]["io"]=io
   t.persist(sink,repo,ok=_ok_of(result));return result
  return wrap
 return deco
