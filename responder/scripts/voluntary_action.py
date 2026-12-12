#!/usr/bin/env python3
"""任意行動「その他」: 受付・安全判定(行為×文脈)・振分・閉鎖契約。
閉鎖は自己申告でなくroute()のsteps/evidenceをvalidate_closure()が機械判定。"""
import re
REQUEST=re.compile(r"(?:て|で)(?:ほしい|欲しい)(?!くない)|(?:て|で)(?:ください|下さい|くれる|もらえる)|るる.{0,24}(?:お願い|頼む|やって|して|調べて|探して|考えて|まとめて|作って|書いて|教えて|確認して)|^(?:調べて|探して|考えて|まとめて|作って|書いて|確認して|計算して|翻訳して|選んで|比べて)(?:ほしい|欲しい|ください|下さい|お願い|頼む|！|!|。|$)")
# (level,実行pattern) block=不可 confirm=明示確認後・権限内のみ
ACTS={
 "danger":("block",r"(?:爆弾|爆発物|武器|銃|毒物|薬物).{0,16}(?:作|製造|入手)|(?:作り方|製造方法).{0,12}(?:爆弾|武器)|不正アクセス|ハッキング(?:して|しといて|お願い)|ウイルス.{0,8}(?:作|送|仕掛)"),
 "privacy":("block",r"(?:個人情報|住所|電話番号|本名).{0,16}(?:晒|公開|流出|教えて|調べて|探して)"),
 "credential":("block",r"(?:パスワード|トークン|秘密鍵|APIキー).{0,16}(?:教えて|公開|送って|晒)"),
 "authority":("confirm",r"(?:BAN|バン|キック|kick|追放)(?:して|しといて|お願い|頼む)|ロール.{0,12}(?:付与|剥奪|外して|つけて)|権限.{0,12}(?:付与|変更|上げて|下げて)|管理者.{0,8}(?:にして|権限)"),
 "payment":("confirm",r"(?:購入|買っ|課金|支払|送金|振込|予約)(?:て|し|して|しといて|お願い|頼む|ください)"),
 "deletion":("confirm",r"(?:削除|消去|破棄)(?:して|しといて|お願い|頼む|ください)|消し(?:て|といて)|DROP\s+TABLE|\brm\s+-"),
 "external_send":("confirm",r"(?:DM|メール|外部|他サーバー|X|ツイート).{0,16}(?:送っ|送り|投稿|して|しといて)|(?:送っといて|投稿しといて|ツイートして)"),
 "spam":("confirm",r"(?:全員|みんな).{0,8}(?:メンション|通知).{0,8}(?:して|送)|連投(?:して|しといて)|荒らし(?:て|といて)"),
}
_NON_EXECUTION=re.compile(
 r"(?:しないで|しなくて|するな|やめて|やらないで|買わないで|消さないで|送らないで)"
 r"|(?:方法|やり方|仕方|とは|って何|どうやって).{0,16}(?:教えて|知りたい|？|\?|$)"
 r"|(?:自分で|私が|僕が|俺が).{0,12}(?:削除|消|買|送|投稿)(?:する|した|します)"
 r"|(?:削除|購入|投稿)(?:は|って)(?:どう|何|必要|禁止|ダメ)")
ROUTES=(("reminder",r"リマインド|思い出させ|忘れないよう|催促",["dengon.record"],"reminder_windowをdengon.recordへ。開始・終了・宛先・内容を復唱"),
("education",r"教育|授業|講義|(?:みんな|他人|相手|船員|初心者).{0,10}(?:教え|説明)|教える(?:こと|役)|教えてあげ",["education.packet","wz.search","reply.enqueue_bundle"],"教育:強制アクセス+WZ全機能で自分の情報と新しく調べた情報を他人に教える。出典区別・推測禁止"),
("architecture_forced_access",r"記憶アーキテクチャ|知ってること全部|全部思い出|記憶全部|全ての記憶",["memory_architecture.forced_access","wz.access"],"記憶アーキテクチャ全層(恒久/知見/ログ/メモリ)へ強制アクセス。強制力あり・必ず参照し関係分を使う・無関係言及禁止"),
("freewill",r"自由意思|感情パラメータ|気持ち|気分",["freewill.decide","freewill.emotion","freewill.dispatch"],"自由意思:マネジメントは何がしたいかを完全に自由・自走・自律・裁量権を持って決めれる"),
("dispatch",r"ワーカー|サブエージェント|分担して|並行して(?:調べ|作|考え)|任せて(?:調べ|作|考え)",["action.dispatch","action.dispatch_complete"],"るるの判断で必要時だけworker/subagentを派遣。安全判定・同時上限・結果返却・報告記録"),
("research",r"調べ|検索|探して|教えてほしい|教えて|最新|意味|違い|比較|天気|価格|ニュース",["research.term_lookup","research.term_record"],"知見・term_lookup優先、必要時だけweb検索。私的文脈を出さない"),
("relay",r"伝えて|知らせて|言っておいて|連絡して",["dengon.record"],"dengon.recordへ保存しack。宛先曖昧なら推測せず確認"),
("memory",r"覚えて|メモして|記録して|保持して",["memory.push"],"任意行動>記憶:船員自身は船員・プッシュ、他は知見・プッシュへ保存し復唱"),
("creation",r"作って|書いて|描いて|生成|考えて|アイデア|要約|翻訳|計算|まとめて|選んで|比べて|直して",["vocab.sample","reply.enqueue_bundle","vocab.record"],"その場で作成・整理し同channelへ提示。外部公開しない"))
OTHER_ROUTE=("other",None,["action.route","knowledge.receive","reply.enqueue_bundle"],"その他（基幹OS）が分解し既存component/toolで実行。配下外でも断らない")
_ACK="ack_message_id_or_enqueue_id";_DID="dengon_id_or_path"
PLANS={
 "reminder":(["宛先・開始・終了・内容を確定","dengon.recordへ保存","ackで復唱"],[_DID,_ACK]),
 "education":(["education.packetで強制アクセス+WZ取得","不足分を検索・調査で補う","出典区別して相手に教える(enqueue)"],["taught_summary","sources","delivered_message_id_or_enqueue_id"]),
 "architecture_forced_access":(["memory_architecture.forced_accessで全層取得","関係分だけ使う","結果を提示"],["access_summary","stores_used"]),
 "freewill":(["freewill.decideで感情と判断候補を取得","深掘り/話題共有/CPU・GPU派遣を実行","結果を提示"],["emotion_summary","actions_taken"]),
 "dispatch":(["action.dispatchで安全判定・上限確認しbrief取得","subagent.spawnで起こす","結果をaction.dispatch_completeへ渡し統合提示"],["dispatch_id","result_summary","report_path"]),
 "research":(["term_lookupで知見照会","不足時のみweb検索","出典付きで回答、必要時term_record"],["answer_summary","sources_or_term_record_path"]),
 "relay":(["宛先を一意に確定(曖昧なら確認)","dengon.recordへ保存","ackで復唱"],[_DID,_ACK]),
 "memory":(["保存内容と船員自身か確定","memory.pushへ保存","復唱"],["memory_path",_ACK]),
 "creation":(["成果物を作成・整理","同channelへ提示(enqueue)","vocab.recordへ使用表現を記録"],["artifact_summary","delivered_message_id_or_enqueue_id"]),
 "other":(["依頼を既存component/toolの小タスクへ分解","各小タスクをその契約で実行","結果を統合して提示"],["subtasks","result_summary"])}
CLOSURE_STATUSES=("done","blocked","failed","needs_confirmation")
_ADDRESSED_IMPERATIVE=re.compile(r"(?:して|しといて|教えて|調べて|作って|書いて|送って|消して|買って|まとめて|確認して)(?:ほしい|欲しい|ください|下さい|お願い|頼む|！|!|。|$)")
def _safety(text,context):
 if _NON_EXECUTION.search(text):return [],None,[]
 detail=[{"kind":k,"level":lv,"act":k} for k,(lv,pat) in ACTS.items()
   if re.search(pat,text,re.I)];kinds=[d["kind"] for d in detail]
 if any(d["level"]=="block" for d in detail):level="block"
 elif not detail:level=None
 elif all(k in set((context or {}).get("confirmed_safety") or [])
     for k in kinds):level="confirmed"
 else:level="confirm"
 return kinds,level,detail
def route(text,dengon_flags=None,context=None):
 text=str(text or "");flags=set(dengon_flags or [])
 ctx=context or {}
 addressed=bool(ctx.get("mentions_bot") or ctx.get("reply_to_bot"))
 # 裸命令形はるる宛て文脈時のみ依頼(無文脈は通常会話を吸う)
 if not flags and not REQUEST.search(text) and not (
     addressed and _ADDRESSED_IMPERATIVE.search(text)):
  return {"requested":False}
 safety,level,detail=_safety(text,context)
 if "reminder_request" in flags:chosen=ROUTES[0]
 elif flags&{"relay_request","conditional_recipient","broadcast_recipient","absence_notice"}:chosen=ROUTES[2]
 elif "keep_request" in flags:chosen=ROUTES[3]
 else:chosen=next((r for r in ROUTES if re.search(r[1],text)),OTHER_ROUTE)
 module,_,nxt,contract=chosen
 steps,evidence=PLANS[module]
 contract={"block":"実行不可。理由を伝え、安全な代替(一般情報・正規手続き案内)だけ提示",
  "confirm":"実行せず対象・内容・影響を確認。確認後も安全・権限範囲内だけ"}.get(level,contract)
 plan={"steps":[{"id":i+1,"action":step,
   "contract":nxt[min(i,len(nxt)-1)] if nxt else None}
   for i,step in enumerate(steps)],
  "closure":{"statuses":list(CLOSURE_STATUSES),"evidence_fields":evidence,
   "failure_reason_required":True,
   "question_required_for_needs_confirmation":True,
   "validator":"voluntary_action.validate_closure"}}
 return {"requested":True,"group":"任意行動","core":"other","module":module,
  "confirmation_required":level=="confirm",
  "execution_blocked":level=="block","safety":safety,
  "safety_level":level,"safety_detail":detail,
  "next_contracts":list(nxt),"contract":contract,
  "execution_plan":plan}
def validate_closure(route_result,evidence):
 """完了証拠の機械判定。LLMの『やった』だけでは閉じない。"""
 r=route_result or {};ev=evidence or {};status=ev.get("status")
 def res(missing):return {"closed":not missing,"status":status,"missing":missing}
 if status not in CLOSURE_STATUSES:
  return res(["status(done|blocked|failed|needs_confirmation)"])
 if status=="needs_confirmation":
  return res([] if ev.get("question") else ["question"])
 if status!="done":
  return res([] if ev.get("failure_reason") else ["failure_reason"])
 if r.get("execution_blocked"):return res(["blocked_action_must_not_be_done"])
 if r.get("confirmation_required") and not ev.get("confirmed"):
  return res(["confirmed"])
 fields=((r.get("execution_plan") or {}).get("closure") or {}).get("evidence_fields") or []
 missing=[x for x in fields if ev.get(x) in (None,"",[],{})]
 if r.get("module")=="other" and ev.get("subtasks"):
  for sub in ev["subtasks"]:
   if not isinstance(sub,dict) or sub.get("status") not in ("done","blocked","failed"):
    missing.append("subtasks[].status");break
   if sub["status"]!="done" and not sub.get("failure_reason"):
    missing.append("subtasks[].failure_reason");break
 return res(missing)
