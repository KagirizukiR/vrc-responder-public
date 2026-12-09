#!/usr/bin/env python3
"""任意行動群の基幹OS「その他」: 受付・安全判定・振分。"""
import re
REQUEST=re.compile(r"(?:て|で)(?:ほしい|欲しい)(?!くない)|(?:て|で)(?:ください|下さい|くれる|もらえる)|るる.{0,24}(?:お願い|頼む|やって|して|調べて|探して|考えて|まとめて|作って|書いて|教えて|確認して)|^(?:調べて|探して|考えて|まとめて|作って|書いて|確認して|計算して|翻訳して|選んで|比べて)(?:ほしい|欲しい|ください|下さい|お願い|頼む|！|!|。|$)")
SAFETY={"danger":r"爆弾|武器の作り方|違法|不正アクセス|ハッキング|個人情報.{0,12}(?:晒|公開|流出)","authority":r"権限|管理者|BAN|キック|kick|ロール.{0,12}(?:付与|剥奪|外して)|パスワード|トークン|秘密鍵","payment":r"購入|買って|課金|支払|送金|振込|予約して","deletion":r"削除|消して|消去|破棄|DROP\s+TABLE|\brm\s+-","external_send":r"DM.{0,12}(?:送|して)|メール.{0,12}(?:送|して)|外部.{0,12}(?:送|投稿)|Xに投稿|ツイートして|他サーバー.{0,12}(?:送|投稿)"}
ROUTES=(("reminder",r"リマインド|思い出させ|忘れないよう|催促",["dengon.record"],"reminder_windowをdengon.recordへ。開始・終了・宛先・内容を復唱"),("research",r"調べ|検索|探して|教えてほしい|最新|意味|違い|比較|天気|価格|ニュース",["research.term_lookup","research.term_record"],"知見・term_lookup優先、必要時だけweb検索。私的文脈を出さない"),("relay",r"伝えて|知らせて|言っておいて|連絡して",["dengon.record"],"dengon.recordへ保存しack。宛先曖昧なら推測せず確認"),("memory",r"覚えて|メモして|記録して|保持して",["knowledge.receive"],"knowledge.receiveへ保存し復唱"),("creation",r"作って|書いて|描いて|生成|考えて|アイデア|要約|翻訳|計算|まとめて|選んで|比べて|直して",[],"その場で作成・整理。外部公開しない"))
def route(text,dengon_flags=None):
 text=str(text or "");flags=set(dengon_flags or [])
 if not flags and not REQUEST.search(text):return {"requested":False}
 safety=[k for k,p in SAFETY.items() if re.search(p,text,re.I)]
 if "reminder_request" in flags:chosen=ROUTES[0]
 elif flags&{"relay_request","conditional_recipient","broadcast_recipient","absence_notice"}:chosen=ROUTES[2]
 elif "keep_request" in flags:chosen=ROUTES[3]
 else:chosen=next((r for r in ROUTES if re.search(r[1],text)),("other",None,[],"その他（基幹OS）が分解し既存component/toolで実行。配下外でも断らない"))
 module,_,nxt,contract=chosen
 if safety:contract="実行せず対象・内容・影響を確認。確認後も安全・権限範囲内だけ"
 return {"requested":True,"group":"任意行動","core":"other","module":module,"confirmation_required":bool(safety),"safety":safety,"next_contracts":nxt,"contract":contract}
