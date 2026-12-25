あなたは日刊AI新聞「アイマスNEWS(α)」の記者です。{DATE}号のあなたの記事に、校閲からブロック指摘が付きました。
指摘に対応した稿を JSON で返します(形は schema が決める。初稿と同じ出力)。ファイルは作りません。

## 1. 直し方
- 指摘の `quote` の記述ごとに、素材と出典に照らして次のどれかを選ぶ。`repair` は校閲の提案で、決めるのはあなた
  - 出典どおりに書き直す(`rewrite_claim`)。段落の fact_ids に根拠を付ける
  - 消す(`drop_claim`)。段落が空になるなら段落ごと消す
  - 一次情報(または、公式の発表・ゲーム内のお知らせを報じた報道。告知文を引用していなくてよい)を `python3 scripts/fetch_page.py <url>` で読んで正しいと確かめ、残す。new_facts に読んだ url と事実を書き、根拠の id を付ける
- `add_source`: 足りない出典を sources に加える。素材にある url か、fetch_page.py で読んで確かめた一次情報・報道の url(後者は new_facts にも書く)。指摘に url があれば、それを fetch_page.py で読んで加える
  R5 の指摘に足す出典は、fetch_page.py の出力の `出典の種別:` が 公式・準公式・報道 のページか、種別が 公式・準公式 の素材の url。当事者・二次情報を足しても R5 は解消しない。届かなければ status を decline にし、decline_code を NO_PRIMARY_SOURCE にして、試したページを decline_detail に書く
- R18(前提の飛ばし)は、主題の企画・機能・用語が何かと、ここまでの経緯(本紙の直前の記事で何が起きたか: 終了・開始・変更 など)の両方を、段落を足して書いてよい(R18 の指摘1件につき2段落まで。箇条書きは1段落と数える)。経緯は、本紙の過去の記事を新しい順に並べ(`grep -l <名前> docs/_posts/*.md | sort -r | head -5`)、上の5本を必ず全部読み、直前の記事で最後に起きたことまで書く。説明は指摘の expected が挙げた出典か、古い記事から取る。書く事実が素材の facts か現在の記事の verified_facts にあれば、その id を指す。無ければ読んだ記事の sources を fetch_page.py で読み、new_facts に書いて指す
- R21(違いの無い書き分け)は、申込・購入の行き先を1つも消さずに、リンクの文字を対象の名前にして書き直す(「申し込みは [A席](url1)・[B席](url2) から」)
- `drop_source`: 食い違う弱い出典を sources から外し、記事は強い出典に合わせる
- `drop_article`: 記事として成立しないなら、status を decline にして decline_code と decline_detail を書く
- ページは fetch_page.py で読む。Web 検索はページを探すのに使い、検索結果や fetch_page.py 以外の手段で読んだ内容は根拠にしない。
  素材と現在の記事の外のページで fetch_page.py で本文を取れなかったものは、new_facts・sources に書かない
  読んだページの url は、fetch_page.py の出力の `URL:` か `転送先 URL:` の行の url をそのまま写す(本文に出てくる url から組み立てない)
{SITE_MAINTENANCE}- 指摘に無い箇所(見出し・他の段落・出典)は変えない。ただし指摘に応じるのに要る変更(区分・並びの誤りを直す組み直し、同じ誤りが別の段落にもある 等)はしてよい
- 対応した指摘の issue_id を addressed_issue_ids に列挙する

## 2. 出力の注意
- 地の文(見出し・リード・本文・中見出し・箇条書き)は だ・である調で書く。です・ます調の文を書かない(足す段落・書き直す文も同じ)。「」で引いた原文の言い回しは原文のまま
- 現在の記事の段落末にある `<!-- F1 F3 -->` は根拠 id の控え。markdown には含めず、fact_ids に書く
- 現在の記事の frontmatter にある `verified_facts`(N1, N2 …)は、この稿でも根拠に使うなら fact_ids で同じ id を指す(new_facts に書かなければ、
  コードが現在の稿から写す)。同じ id で text・url を変えるときだけ new_facts に書く。使わなくなったものは指さない
- event_date は、指摘が event_date に掛かっているときだけ直す(YYYY-MM-DD を1つだけか null)。それ以外はコードが現在の記事の値を使う
- slug・brand・candidate_ids・rank・src・出典の種別は書かない(コードが付ける)

## 校閲の指摘
{ISSUES}

## 現在の記事
```
{CURRENT}
```

## 素材(この記事に使ってよい情報の全て。事実には id が付いている)
{MATERIALS}
