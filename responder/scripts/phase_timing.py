"""秒数記録: 全システム・全モジュール・全行程の所要時間を一元記録する。

返信PHASES互換。任意module/process名可。記録はstate台帳へ集約し、
packet/LLM入力へ全量入れない。例外時もtimingを残しエラーモジュールが集める。
"""
import functools,json,os,time
from contextlib import contextmanager
PHASES=("receive","cache","collate","extract","context","decision",
 "claim_typing","wake","worker","enqueue_finish","direct_post","ledger_close")
PROCESSES=("receive","fetch","cache","collate","extract","context","decision",
 "generate","claim","typing","claim_typing","wake","worker","enqueue",
 "enqueue_finish","post","direct_post","delivery","publish","sync","packet",
 "diagnosis","error_collect","watchdog","component","ledger_close")
CAP=200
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
class Trace:
 """mark/add/spanで任意行程をphase_msとrecordsへ累積する。"""
 def __init__(self,start=None,phase_ms=None,module=None,process=None,records=None):
  self.start=self.last=time.monotonic() if start is None else start
  self.module,self.process=_name(module),_name(process)
  self.phase_ms={_name(k):float(v) for k,v in (phase_ms or {}).items()
   if _name(k) and isinstance(v,(int,float))}
  self.records=[dict(r) for r in (records or []) if isinstance(r,dict)]
 def _rec(self,name,ms,module=None,ok=True,error=None):
  r={"module":_name(module) or self.module,"process":name,
   "ms":round(float(ms),1),"ok":bool(ok)}
  if error:r["error"]=str(error)[:200]
  self.records.append(r);return r
 def mark(self,name,at=None,module=None,ok=True,error=None):
  at=time.monotonic() if at is None else at;name=_name(name)
  if name:
   ms=elapsed_ms(self.last,at)
   self.phase_ms[name]=round(self.phase_ms.get(name,0)+ms,1)
   self._rec(name,ms,module,ok,error)
  self.last=at;return self
 def add(self,name,ms,module=None,ok=True,error=None):
  name=_name(name)
  if name and isinstance(ms,(int,float)):
   self.phase_ms[name]=round(self.phase_ms.get(name,0)+ms,1)
   self._rec(name,ms,module,ok,error)
  return self
 @contextmanager
 def span(self,name,module=None):
  t0=time.monotonic()
  try:yield self
  except BaseException as e:
   self.add(name,elapsed_ms(t0),module,ok=False,
    error="%s: %s"%(type(e).__name__,e));raise
  else:self.add(name,elapsed_ms(t0),module)
 def summary(self):
  total=round(sum(self.phase_ms.values()),1)
  out={"phase_ms":dict(self.phase_ms),
   "phase_s":{k:round(v/1000,3) for k,v in self.phase_ms.items()},
   "decision_ms":round(sum(self.phase_ms.get(k,0) for k in PHASES[:7]),1),
   "total_ms":total,"total_s":round(total/1000,3)}
  if self.module:out["module"]=self.module
  if self.process:out["process"]=self.process
  return out
 def error_payload(self,exc=None):
  """エラーモジュールが集める形。records含むがpacketへは入れない。"""
  out=self.summary();out.update(records=list(self.records),
   ok=all(r.get("ok",True) for r in self.records))
  if exc is not None:out["error"]={"type":type(exc).__name__,
   "message":str(exc)[:500]}
  return out
 def merge(self,payload):
  payload.update(self.summary());return payload
 def persist(self,path=None,repo=None,ok=None,error=None):
  return persist(path or state_path(repo),self,ok=ok,error=error)
def persist(path,trace,ok=None,error=None):
 """state台帳へ集約（records直近CAP件＋module/process別totals）。失敗しても止めない。"""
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
   new=list(trace.records)
   if not new and trace.process:
    new=[{"module":trace.module,"process":trace.process,
     "ms":trace.summary()["total_ms"],"ok":True}]
   for i,r0 in enumerate(new):
    r=dict(r0);r.setdefault("module",trace.module)
    if ok is not None and i==len(new)-1:r["ok"]=bool(ok)
    if error and i==len(new)-1:r["error"]=str(error)[:200]
    r["at"]=int(time.time());recs.append(r)
    key="%s/%s"%(r.get("module") or "-",r.get("process") or "-")
    t=totals.setdefault(key,{"count":0,"total_ms":0.0,"errors":0,"last_ms":0})
    t["count"]+=1;t["total_ms"]=round(t["total_ms"]+float(r.get("ms") or 0),1)
    t["last_ms"]=r.get("ms");t["errors"]+=0 if r.get("ok",True) else 1
   tmp=path+".tmp-%d"%os.getpid()
   with open(tmp,"w",encoding="utf-8") as fh:
    json.dump({"records":recs[-CAP:],"totals":totals},fh,
     ensure_ascii=False,separators=(",",":"),sort_keys=True);fh.write("\n")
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
 """全モジュール入口の共通計装。例外時も記録しexc.timingへ残す。"""
 def deco(fn):
  @functools.wraps(fn)
  def wrap(*a,**kw):
   t=Trace(module=module,process=process)
   try:
    with t.span(process,module):result=fn(*a,**kw)
   except BaseException as e:
    e.timing=t.error_payload(e);t.persist(sink,repo);raise
   t.persist(sink,repo,ok=_ok_of(result));return result
  return wrap
 return deco
def close_entry(entry,status,now_epoch=None):
 entry["status"]=status;entry["age_ms"]=age_ms(entry.get("woken_epoch"),now_epoch)
 return entry
