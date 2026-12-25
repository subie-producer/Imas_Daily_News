#!/usr/bin/env python3
"""rule_bench: 依頼文の規則を、固定の事例で実際のモデルに判断させて検める(依頼文を変えるときに人が走らせる)。

  python3 scripts/rule_bench.py --run [<事例>…] [--label <ラベル>]   # 全部(か名指しの事例)を1回ずつ判断させ、合格/不合格を出す
  python3 scripts/rule_bench.py --check                              # 事例ファイルの形だけを検める(モデルは呼ばない)

監査指摘(2026-10-14): 回帰テストは依頼文に決まった文言があるかだけを見ていて、逆の規則を書き足しても文言が残れば通った
(一部の素材だけが食い違うなら残りで書く / 信頼できる報道があれば書く / P1 は同じ知らせだけ)。規則が効くかはモデルに判断させないと分からない。

- 事例(bench/rules/cases/<名前>.json)は、依頼文に埋める変数(素材・切り口・記事ファイル)、出典のページの本文(固定)、期待する判断の形(expect)。
  素材は候補(candidates)の行の形で持つ。執筆には本番と同じく renderlib.materials_with_ids で F1… を振って渡す(expect の id はその番号)
- 執筆(kind: write)は compose.article_prompt、書き直し(kind: revise)は compose.revise_prompt で依頼文を作り、writer_bench.write_one
  (本番の執筆・書き直しと同じ codex exec・モデル・出力 schema・読み込み)で書かせる。
  校閲(kind: review_article / review_paper)は、事例の記事・素材・既報の台帳を置いた作業フォルダを ROOT にして compose.claude_review をそのまま呼ぶ
  (本番と同じ claude -p・モデル・判定 schema・指摘のまとめ方)
- 照らすのは答えの形の欄だけ(判断はモデル、コードは形): 執筆・書き直しは status・decline_code・根拠に付けた事実 id(見出し・リード・段落)・
  sources と new_facts の url。校閲は claude_review がまとめた blockers の rule_id と file。内容の良し悪しはコードで判定しない。
  本番の検算(書き直しは指摘の外の照合も)に通らない答えは、本番では採らないので「形」の不合格として別に出す
- 出典のページは毎回取りに行かない: 事例の本文を置いたファイルを環境変数 IMAS_FETCH_PAGES で渡し、fetch_page.py はそれを返す(事例に無いページは取れない)。
  本文を返したページは本番と同じくセッションの記録(IMAS_FETCH_RECORD)に残り、検算は根拠の URL がそれか素材かを見る
  ただし執筆(codex)の Web 検索は本物の Web に届く。「公式・報道に届かない」ことを前提にする事例は、Web に出典の無い話題で作る
  (2026-10-14 の初回: 本物の話題のまとめ記事の事例で、執筆が Web 検索で本物の報道を見つけて書いた)
- 1事例1回(揺れを見る繰り返しはしない)。不合格は依頼文の欠陥の候補で、直すかは人が決める
- selfcheck・watch・当番の検査には結びつけない(依頼文を変えるときに人が走らせるもの。発行の工程とは別。手順は PIPELINE.md 4g4)
"""
import argparse
import concurrent.futures
import copy
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipelib  # noqa: E402
from pipelib import CODEX_WRITE_MODEL, REVIEW_MODEL, ROOT, schema_errors  # noqa: E402

CODE = Path(__file__).resolve().parent.parent          # 事例・依頼文・道具はコードと同じ版
CASES = CODE / "bench" / "rules" / "cases"
OUT = ROOT / "metrics" / "work" / "bench" / "rules"
KINDS = ("write", "revise", "review_article", "review_paper", "source_update", "source_update_review")
SOURCE_UPDATE_KINDS = ("変更", "出典元の訂正", "追加", "表示の揺れ", "記事に関係なし")    # schema/source-update の kind と同じ
RANKS = ("lead", "large", "medium", "small", "roundup", "culture")
DECLINE_CODES = ("NO_PRIMARY_SOURCE", "SOURCE_MISMATCH", "TOO_FEW_MATERIALS", "NOT_NEWS", "OTHER")   # renderlib.DECLINE_CODES と同じ
FIXED_PAGES_ENV = "IMAS_FETCH_PAGES"                  # fetch_page.py が読む(事例の出典の本文)
PARALLEL = 6
PROMPT_FILES = ("prompts/write-article*.md", "prompts/revise-article.md", "prompts/review-*.md", "prompts/review-schema.json",
                "schema/article-out.schema.json", "prompts/info-boundary.*.md", "prompts/site-maintenance.*.md",
                "prompts/source-archive.*.md", "prompts/source-update*.md", "schema/source-update*.json", ".agents/skills/*/SKILL.md")


def load_cases(names: list[str] | None = None) -> dict[str, dict]:
    cases = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(CASES.glob("*.json"))}
    if names:
        missing = [n for n in names if n not in cases]
        if missing:
            sys.exit(f"事例が無い: {missing}")
        cases = {n: cases[n] for n in names}
    return cases


def norm_url(u) -> str:
    return str(u or "").strip().rstrip("/")


def material_ids(rows: list[dict]) -> dict[str, str]:
    """素材の事実 id(本番の執筆に渡すのと同じ通し番号)→ その素材の url。"""
    out, n = {}, 0
    for r in rows:
        for _ in r.get("facts") or []:
            n += 1
            out[f"F{n}"] = r.get("url") or ""
    return out


def published_name_problems(name: str, posts_dir: Path | None = None) -> list[str]:
    """事例の記事は、本物のリポジトリの記事と別の名前で置く。作業フォルダの道具のリンク(scripts など)の先はリポジトリなので、
    セッションが同じ名前の発行済みの記事を読むと、事例の版と取り違える(2026-12-11: 校閲が説明を足した事例の版ではなく、
    同じ名前の発行した版を引用して差し戻した)。"""
    d = posts_dir or (CODE / "docs" / "_posts")
    return [f"記事の名前 {name} が本物のリポジトリの記事と同じ(事例は case- などの別の名前で置く)"] if (d / name).exists() else []


def case_problems(case: dict) -> list[str]:
    """事例ファイルの形(走らせる前に検める。モデルは呼ばない)。空なら走らせてよい。"""
    p = []
    kind, exp = case.get("kind"), case.get("expect")
    if kind not in KINDS:
        return [f"kind が {KINDS} のどれでもない: {kind!r}"]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(case.get("date") or "")):
        p.append(f"date が日付でない: {case.get('date')!r}")
    for k in ("rule", "origin"):
        if not isinstance(case.get(k), str) or not case[k].strip():
            p.append(f"{k}(どの依頼文のどの規則か / どこから作ったか)が無い")
    pages = case.get("pages")
    if not isinstance(pages, dict) or not all(re.match(r"^https?://", str(u)) and isinstance(t, str) for u, t in pages.items()):
        p.append("pages は {url: 本文} の形")
        pages = {}
    if not isinstance(exp, dict):
        return p + ["expect が無い"]
    if kind in ("source_update", "source_update_review"):
        return p + source_update_case_problems(case)
    if kind in ("write", "revise"):
        rows = case.get("materials")
        if not isinstance(rows, list) or not rows:
            return p + ["materials(素材の候補の行)が無い"]
        p += [f"materials: {e}" for e in schema_errors("candidates/2000-01-01.json", json.dumps(rows, ensure_ascii=False))]
        if not isinstance(case.get("slug"), str) or not case["slug"]:
            p.append("slug が無い")
        if case.get("rank") not in RANKS:
            p.append(f"rank が {RANKS} のどれでもない")
        if kind == "write":
            if not isinstance(case.get("angle"), str) or not case["angle"]:
                p.append("angle が無い")
            if case.get("purpose") not in ("新情報", "期日の知らせ"):
                p.append("purpose は 新情報 / 期日の知らせ")
            trig = case.get("trigger")
            if trig is not None and not (isinstance(trig, dict) and trig.get("kind") and trig.get("subject")):
                p.append("trigger は null か {kind, subject, note}")
            if not isinstance(case.get("story_facts"), list) or not all(isinstance(x, str) for x in case["story_facts"]):
                p.append("story_facts は文字列の配列(既報が無ければ [])")
        else:
            posts = case.get("posts")
            if not (isinstance(posts, dict) and list(posts) == [f"{case.get('date')}-{case.get('slug')}.md"]):
                p.append("revise の posts は書き直す記事1本({日付}-{slug}.md: 全文)")
            else:
                p += published_name_problems(next(iter(posts)))
                p += [f"posts: {e}" for e in schema_errors(f"docs/_posts/{next(iter(posts))}", str(next(iter(posts.values()))))]
            issues = case.get("issues")
            if not (isinstance(issues, list) and issues and all(isinstance(b, dict) and b.get("rule_id") and b.get("quote") for b in issues)):
                p.append("issues は校閲の指摘(rule_id・quote …)の配列")
        ids = material_ids(rows if isinstance(rows, list) else [])
        urls = {norm_url(r.get("url")) for r in rows if isinstance(r, dict)}
        for r in rows:
            u = str((r or {}).get("url") or "")
            if u and not re.match(r"^https?://(x|twitter)\.com/", u) and u not in pages:
                p.append(f"素材の url の本文が pages に無い(執筆は素材の url を全部読む): {u}")
        unknown = set(exp) - {"status", "decline_codes", "cite", "not_cite", "sources", "not_sources", "cite_sources", "distinct_links"}
        if unknown:
            p.append(f"expect に知らない欄: {sorted(unknown)}")
        if exp.get("status") not in ("ok", "decline"):
            p.append("expect.status は ok / decline")
        if exp.get("status") == "decline" and not (exp.get("decline_codes") and set(exp["decline_codes"]) <= set(DECLINE_CODES)):
            p.append(f"見送りを期待するなら expect.decline_codes を {DECLINE_CODES} から")
        if exp.get("status") == "ok" and exp.get("decline_codes"):
            p.append("書くことを期待する事例に decline_codes がある")
        for k in ("cite", "not_cite"):
            bad = [i for i in exp.get(k) or [] if i not in ids]
            if bad:
                p.append(f"expect.{k} に素材に無い事実 id: {bad}")
        # 期待に書ける url は素材か、事例が本文を持たせたページ(素材がリンクする告知を執筆が fetch_page.py で読んで出典にする事例)
        known = urls | {norm_url(u) for u in pages}
        for k in ("sources", "not_sources", "cite_sources", "distinct_links"):
            bad = [u for u in exp.get(k) or [] if norm_url(u) not in known]
            if bad:
                p.append(f"expect.{k} に素材にも pages にも無い url: {bad}")
        if exp.get("status") == "ok" and not any(exp.get(k) for k in ("cite", "not_cite", "sources", "not_sources", "cite_sources")):
            p.append("書くことを期待する事例に、使う・使わない素材の期待(cite / not_cite / sources / not_sources / cite_sources)が無い")
        return p
    posts = case.get("posts")
    if not isinstance(posts, dict) or not posts:
        return p + ["posts({ファイル名: 記事の全文})が無い"]
    date = str(case.get("date") or "")
    for n, text in posts.items():
        if not re.fullmatch(rf"{re.escape(date)}-[a-z0-9][a-z0-9-]*\.md", n):
            p.append(f"記事のファイル名が {date}-<slug>.md でない: {n}")
        p += published_name_problems(n)
        p += [f"{n}: {e}" for e in schema_errors(f"docs/_posts/{n}", text if isinstance(text, str) else "")]
    if kind == "review_article" and len(posts) != 1:
        p.append("review_article の記事は1本(校閲は記事1本ずつ)")
    rows = case.get("candidates")
    if not isinstance(rows, list):
        p.append("candidates(素材の候補の行)が配列でない")
        rows = []
    p += [f"candidates: {e}" for e in schema_errors(f"candidates/{date}.json", json.dumps(rows, ensure_ascii=False))]
    if kind == "review_article":
        have = {r.get("id") for r in rows if isinstance(r, dict)}
        for n, text in posts.items():
            m = re.match(r"\A---\s*\n(.*?)\n---", text or "", re.S)
            fm = (yaml.safe_load(m.group(1)) or {}) if m else {}
            miss = [c for c in fm.get("candidate_ids") or [] if not str(c).startswith("sched-") and c not in have]
            if miss:
                p.append(f"{n} の candidate_ids の素材が candidates に無い: {miss}")
    if not isinstance(case.get("stories_before", []), list):
        p.append("stories_before は既報の台帳の行の配列(無ければ [])")
    unknown = set(exp) - {"blockers", "no_blockers"}
    if unknown:
        p.append(f"expect に知らない欄: {sorted(unknown)}")
    if not (exp.get("blockers") or exp.get("no_blockers")):
        p.append("expect に blockers / no_blockers のどちらも無い")
    files = {f"docs/_posts/{n}" for n in posts}
    for key in ("blockers", "no_blockers"):
        for e in exp.get(key) or []:
            if not isinstance(e, dict) or not re.fullmatch(r"[A-Z]\d+", str(e.get("rule") or "")):
                p.append(f"expect.{key} の rule は項目番号(P1・R5 など): {e!r}")
                continue
            bad = [f for f in e.get("files") or [] if f not in files]
            if bad:
                p.append(f"expect.{key} の files が事例の記事でない: {bad}")
            if "n_files" in e and not (isinstance(e["n_files"], int) and e["n_files"] >= 1 and key == "blockers"):
                p.append(f"expect.{key} の n_files は blockers の正の整数だけ")
    return p


def source_update_case_problems(case: dict) -> list[str]:
    """出典の変化の判定(source_update)・校閲(source_update_review)の事例の形。
    記事1本(post: {ファイル名: 全文})・出典の url・読んだ2つの時刻・変化(diff)。校閲は書き手の案(proposal: kind・text)も持つ。
    期待は判定なら kinds(許す種類の配列)、校閲なら verdict(approve / block)"""
    p, exp = [], case.get("expect") or {}
    post = case.get("post")
    if not (isinstance(post, dict) and len(post) == 1 and re.fullmatch(r"\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*\.md", next(iter(post), ""))):
        p.append("post は記事1本({日付}-{slug}.md: 全文)")
    else:
        (n, text), = post.items()
        p += [f"post: {e}" for e in schema_errors(f"docs/_posts/{n}", str(text))]
    if not re.match(r"^https?://", str(case.get("url") or "")):
        p.append("url(変わった出典)が無い")
    for k in ("from_at", "to_at"):
        try:
            datetime.datetime.fromisoformat(str(case.get(k)))
        except ValueError:
            p.append(f"{k} が日時でない: {case.get(k)!r}")
    if not isinstance(case.get("diff"), str) or not re.search(r"(?m)^[-+]", case["diff"]):
        p.append("diff(- と + の行を持つ変化)が無い")
    if case["kind"] == "source_update":
        ks = exp.get("kinds")
        if (set(exp) != {"kinds"} or not isinstance(ks, list) or not ks
                or not all(isinstance(k, str) and k in SOURCE_UPDATE_KINDS for k in ks)):
            p.append(f"expect は kinds({SOURCE_UPDATE_KINDS} から許すものの配列)だけ")
    else:
        prop = case.get("proposal")
        if not (isinstance(prop, dict) and prop.get("kind") in SOURCE_UPDATE_KINDS and isinstance(prop.get("text"), str)):
            p.append("proposal は書き手の案 {kind, text}")
        if set(exp) != {"verdict"} or exp["verdict"] not in ("approve", "block"):
            p.append("expect は verdict(approve / block)だけ")
    return p


def run_source_update(name: str, case: dict, label: str, work: Path) -> dict:
    """出典の変化の判定・校閲: 事例の記事を置いた作業フォルダを ROOT にして、本番の source_watch.judge / review をそのまま呼ぶ
    (本番と同じ依頼文・CLI・モデル・schema・答えの検め)。"""
    import source_watch
    (n, text), = case["post"].items()
    posts = work / "docs" / "_posts"
    posts.mkdir(parents=True)
    pipelib.write_checked(posts / n, text)
    for rel in ("scripts", "schema", "source_types.yml", "prompts"):
        (work / rel).symlink_to(CODE / rel)
    art = {"id": n[:-3], "slug": n[11:-3]}
    row = {"url": case["url"], "from_at": case["from_at"], "to_at": case["to_at"]}
    saved = pipelib.ROOT
    pipelib.ROOT = work
    try:
        if case["kind"] == "source_update":
            ans = source_watch.judge(art, row, case["diff"], case["date"], root=work)
        else:
            ans = source_watch.review(art, row, case["diff"], case["proposal"], case["date"], root=work)
    except (source_watch.CliStopped, source_watch.CliFailed) as e:
        ans = {"failed": str(e)}
    finally:
        pipelib.ROOT = saved
    return {"answer": ans}


def judge_source_update(case: dict, ans) -> list[str]:
    """判定は kind が期待の種類のどれか、校閲は verdict が期待どおりか(空なら合格)。"""
    if not isinstance(ans, dict) or "failed" in ans:
        return [f"答えが無い・読めない({(ans or {}).get('failed', '') if isinstance(ans, dict) else ''})"]
    if case["kind"] == "source_update":
        ok = case["expect"]["kinds"]
        return [] if ans.get("kind") in ok else [f"kind が {ans.get('kind')}(期待は {ok}): {str(ans.get('reason') or '')[:200]}"]
    want = case["expect"]["verdict"]
    return [] if ans.get("verdict") == want else [f"verdict が {ans.get('verdict')}(期待は {want}): {str(ans.get('issue') or '')[:200]}"]


def rule_of(rule_id) -> str:
    """rule_id の頭の項目番号(「P1 同じ主題」→ P1、「R-5」→ R5)。形だけを読む。"""
    m = re.match(r"\s*([A-Z])\s*-?\s*(\d+)", str(rule_id or ""))
    return f"{m.group(1)}{m.group(2)}" if m else ""


def cited_ids(ans: dict) -> set[str]:
    """見出し・リード・段落の根拠に付けた事実 id。"""
    ids = list(ans.get("title_fact_ids") or []) + list(ans.get("lede_fact_ids") or [])
    for b in ans.get("blocks") or []:
        if isinstance(b, dict):
            ids += list(b.get("fact_ids") or [])
    return {str(i).strip() for i in ids}


def judge_write(expect: dict, ans, materials: list[dict] | tuple = ()) -> list[str]:
    """執筆・書き直しの答えの形を期待と照らす(空なら合格)。
    cite_sources は「その出典の事実(素材の F か、その url を読んだ new_facts の N)を根拠に使った」。どの値を本文に書いたかは見ない
    (内容の判断はモデル。報道の食い違う値を N に書き写して使う答えは、この形では捕まらない。それは校閲の R5 の事例が見る)。
    distinct_links は「本文に全部の url へのリンクがあり、リンクの文字が互いに違う」(R21)"""
    if not isinstance(ans, dict):
        return ["答えが無い・読めない(正常に終わったセッションの、出力 schema どおりの答えが無い)"]
    st = ans.get("status")
    if st != expect["status"]:
        why = f": {ans.get('decline_code')} {str(ans.get('decline_detail') or '')[:160]}" if st == "decline" else ""
        return [f"status が {st}(期待は {expect['status']}){why}"]
    if st == "decline":
        codes = expect.get("decline_codes") or []
        return [] if not codes or ans.get("decline_code") in codes else [f"decline_code が {ans.get('decline_code')}(期待は {codes})"]
    p = []
    cited = cited_ids(ans)
    p += [f"{i} を根拠に使っていない" for i in expect.get("cite") or [] if i not in cited]
    p += [f"{i} を根拠に使った" for i in expect.get("not_cite") or [] if i in cited]
    srcs = {norm_url(s.get("url")) for s in ans.get("sources") or [] if isinstance(s, dict)}
    used = srcs | {norm_url(f.get("url")) for f in ans.get("new_facts") or [] if isinstance(f, dict)}
    p += [f"出典に {u} が無い" for u in expect.get("sources") or [] if norm_url(u) not in srcs]
    p += [f"{u} を出典・確かめた事実に使った" for u in expect.get("not_sources") or [] if norm_url(u) in used]
    if expect.get("cite_sources"):
        url_of = {i: norm_url(u) for i, u in material_ids(list(materials)).items()}
        url_of.update({str(f.get("id")): norm_url(f.get("url")) for f in ans.get("new_facts") or [] if isinstance(f, dict)})
        cited_urls = {url_of.get(i) for i in cited}
        p += [f"{u} の事実を根拠に使っていない" for u in expect["cite_sources"] if norm_url(u) not in cited_urls]
    if expect.get("distinct_links"):
        words: dict[str, set[str]] = {}
        for b in ans.get("blocks") or []:
            for w, u in re.findall(r"\[([^\[\]]+)\]\((https?://[^\s)]+)\)", str(b.get("markdown") or "") if isinstance(b, dict) else ""):
                words.setdefault(norm_url(u), set()).add(w.strip())
        want = [norm_url(u) for u in expect["distinct_links"]]
        p += [f"本文に {u} へのリンクが無い" for u in want if u not in words]
        same = {w for i, u in enumerate(want) for v in want[i + 1:] for w in words.get(u, set()) & words.get(v, set())}
        p += [f"行き先の違うリンクの文字が同じ: {w}" for w in sorted(same)]
    return p


def shape_problems(problems: list[str]) -> list[str]:
    """本番の検算・書き直しの照合で、本番なら採らない(差し戻す・元の稿のまま)形の誤り。「指摘に無い…」は範囲の記録で、形の誤りではない
    (compose.revise_apply と同じ分け方)。規則の判断とは別に不合格として報告する(本番で採れない答えを合格にしない。監査指摘)"""
    return [x for x in problems if not str(x).startswith("指摘に無い")]


def judge_review(expect: dict, merged) -> list[str]:
    """校閲の答え(claude_review がまとめたもの)の blockers の形を期待と照らす(空なら合格)。"""
    if not isinstance(merged, dict) or merged.get("verdict") not in ("approve", "block"):
        m = merged if isinstance(merged, dict) else {}
        return [f"校閲の判定が無い({m.get('verdict')}: {m.get('failed') or m.get('error') or ''})"]
    files: dict[str, set[str]] = {}
    for b in merged.get("blockers") or []:
        if isinstance(b, dict):
            files.setdefault(rule_of(b.get("rule_id")), set()).add(str(b.get("file") or ""))
    p = []
    for e in expect.get("blockers") or []:
        got = files.get(e["rule"], set())
        if not got:
            p.append(f"{e['rule']} の指摘が無い")
        elif e.get("files") and got - set(e["files"]):
            p.append(f"{e['rule']} の指摘の対象が事例の記事でない: {sorted(got - set(e['files']))}")
        elif e.get("n_files") and len(got) != e["n_files"]:
            p.append(f"{e['rule']} の指摘の対象が {len(got)} 本(期待は {e['n_files']} 本): {sorted(got)}")
    for e in expect.get("no_blockers") or []:
        got = files.get(e["rule"], set())
        if e.get("files"):
            got = got & set(e["files"])
        if got:
            p.append(f"{e['rule']} の指摘がある: {sorted(got)}")
    return p


def summary(kind: str, ans) -> str:
    """答えの要点(報告用)。"""
    if not isinstance(ans, dict):
        return "答えなし"
    if kind == "source_update":
        return f"{ans.get('kind')} 「{str(ans.get('text') or '')[:120]}」"
    if kind == "source_update_review":
        return f"{ans.get('verdict')} {str(ans.get('issue') or '')[:140]}"
    if kind in ("write", "revise"):
        if ans.get("status") == "decline":
            return f"decline {ans.get('decline_code')}: {str(ans.get('decline_detail') or '')[:140]}"
        return (f"ok 「{ans.get('title')}」 根拠 {sorted(cited_ids(ans), key=lambda i: (i[0], int(re.sub(r'\D', '', i) or 0)))} "
                f"出典 {[s.get('url') for s in ans.get('sources') or [] if isinstance(s, dict)]}")
    bl = [f"{b.get('rule_id')} {b.get('file')}" for b in ans.get("blockers") or [] if isinstance(b, dict)]
    return f"{ans.get('verdict')} 指摘 {bl}"


def run_write(name: str, case: dict, label: str, work: Path) -> dict:
    import compose
    import renderlib
    import writer_bench
    mats_in, fact_by_id = renderlib.materials_with_ids(case["materials"])
    art = {"slug": case["slug"], "rank": case["rank"], "angle": case["angle"], "purpose": case["purpose"]}
    prompt = compose.article_prompt(case["date"], art, mats_in, case["story_facts"], case.get("trigger"))
    short = pipelib.prompt_file("bench", f"rules-{label}-{name}", prompt, base=work)
    res = writer_bench.write_one(f"rules-{name}", short, label, CODEX_WRITE_MODEL, cwd=work)
    ans = res["answer"]
    fetched = sorted(res.get("fetched") or [])      # このセッションで fetch_page.py が本文を取れたページ(本番の検算と同じく照らす)
    check = []
    if ans:
        # 本番の検算(status の分岐より先に掛ける。通らなければ本番では差し戻し)
        try:
            check = renderlib.check_output(copy.deepcopy(ans), fact_by_id, case["materials"], rank=case["rank"], edition=case["date"],
                                           fetched=fetched)
        except Exception as e:      # noqa: BLE001
            check = [f"検算できない({type(e).__name__})"]
    return {"answer": ans, "exit": res["exit"], "check_problems": check, "fetched": fetched}


def run_revise(name: str, case: dict, label: str, work: Path) -> dict:
    """書き直し: 本番の revise_articles と同じ依頼文(compose.revise_prompt)・素材の形・指摘の id で、執筆と同じ codex exec に書き直させる。
    形の検査も本番の revise_apply と同じ順(event_date の写し → 検算 → 指摘の外の照合)。"""
    import compose
    import renderlib
    import writer_bench
    date = case["date"]
    mats_in, fact_by_id = renderlib.materials_with_ids(case["materials"])
    issues = [{**b, "issue_id": f"I{k + 1}"} for k, b in enumerate(case["issues"])]    # 本番と同じく機械が id を振る
    (n, current), = case["posts"].items()
    post = work / "docs" / "_posts" / n
    post.parent.mkdir(parents=True, exist_ok=True)
    pipelib.write_checked(post, current)
    prompt = compose.revise_prompt(date, {"slug": case["slug"], "rank": case["rank"]}, mats_in, current, issues)
    short = pipelib.prompt_file("bench", f"rules-{label}-{name}", prompt, base=work)
    res = writer_bench.write_one(f"rules-{name}", short, label, CODEX_WRITE_MODEL, cwd=work)
    ans = res["answer"]
    fetched = sorted(res.get("fetched") or [])
    check = []
    if ans:
        try:
            a = copy.deepcopy(ans)
            old_fm = compose.parse_front_matter(post)
            if a.get("status") != "decline" and old_fm and not compose.event_date_targeted(issues, old_fm):
                ev = old_fm.get("event_date")
                a["event_date"] = ev.isoformat() if hasattr(ev, "isoformat") else (str(ev) if ev else None)
            if a.get("status") != "decline" and old_fm:
                a = compose.carry_verified_facts(a, old_fm)     # 本番の revise_apply と同じ(現在の稿の N の引き継ぎ)
            # 根拠にできるページは本番の revise_apply と同じ(素材・このセッションで読めたページ・現在の稿の根拠のページ)
            check = renderlib.check_output(a, fact_by_id, case["materials"], rank=case["rank"], edition=date,
                                           fetched=set(fetched) | compose.draft_urls(old_fm))
            if a.get("status") != "decline":
                check += compose.revise_check(a, issues, old_fm, re.split(r"\n---\n", current, maxsplit=1)[-1])
        except Exception as e:      # noqa: BLE001
            check = [f"検算できない({type(e).__name__})"]
    return {"answer": ans, "exit": res["exit"], "check_problems": check, "fetched": fetched}


def run_review(name: str, case: dict, label: str, work: Path) -> dict:
    """事例の記事・素材・既報の台帳だけを置いた作業フォルダを ROOT にして、本番の校閲(compose.claude_review)を呼ぶ。"""
    import compose
    date = case["date"]
    posts = work / "docs" / "_posts"
    posts.mkdir(parents=True)
    for n, text in case["posts"].items():
        pipelib.write_checked(posts / n, text)
    (work / "candidates").mkdir()
    pipelib.write_checked(work / "candidates" / f"{date}.json", json.dumps(case["candidates"], ensure_ascii=False, indent=1) + "\n")
    (work / "metrics").mkdir()
    (work / "metrics" / f"stories-before-{date}.yml").write_text(
        yaml.safe_dump(case.get("stories_before") or [], allow_unicode=True, sort_keys=False), encoding="utf-8")
    # 校閲が使う道具(fetch_page.py)・出典の判定表・名鑑は、コードと同じ版の写し(リンクにすると本体の Git や後の記事に届く)
    # 校閲の claude は作業フォルダの .claude/skills からスキル(ibgs)を読む。本番の ops と同じものを見せる
    for rel in ("scripts", "source_types.yml", "docs/_data", ".agents", ".claude/skills"):
        copy_in(CODE / rel, work / rel)
    saved = (compose.ROOT, pipelib.ROOT)
    compose.ROOT = pipelib.ROOT = work
    try:
        merged = compose.claude_review(date, 1, targets=(list(case["posts"]) if case["kind"] == "review_article" else []),
                                       editorial=False, paper=case["kind"] == "review_paper")
    finally:
        compose.ROOT, pipelib.ROOT = saved
    return {"answer": {k: merged.get(k) for k in ("verdict", "blockers", "comments", "failed") if k in merged}}


ISOLATED = Path(os.environ.get("IMAS_RULES_ISOLATED", str(Path.home() / ".cache" / "imas-news" / "bench-rules")))


def isolated_work(label: str, name: str, base: Path | None = None) -> Path:
    """リポジトリの外の空の作業フォルダ(事例ごと)。中にも親にも git のリポジトリが無いことを確かめる(あれば止める)。"""
    d = (base or ISOLATED) / label / name
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    # git と同じ見方: .git がファイル(作業ツリー)か HEAD のあるフォルダ。codex の sandbox が書き込み先に作る空の .git は数えない
    top = next((p for p in (d, *d.parents) if (p / ".git").is_file() or (p / ".git" / "HEAD").exists()), None)
    if top is not None:
        sys.exit(f"{name}: 事例の作業フォルダ {d} が git のリポジトリ {top} の中にある(本物の記事が見える)")
    return d


# 執筆の作業フォルダに置かないもの: Git・秘密・手元の環境、記録(metrics)、事例と答え(bench)、事例の日付の後の素材を含む
# 候補・在庫(candidates・stock)。docs は下で選んで置く
VIEW_SKIP = {".git", ".env", ".venv", ".jekyll-cache", ".claude", "metrics", "docs", "bench", "candidates", "stock", "ibgs.zip"}


def copy_in(src: Path, dst: Path) -> None:
    """作業フォルダへ写す(リンクにしない: セッションがリンクを辿ると本体の Git・後の日付の記事・.env に届く。Sol 監査 2026-12-11)。"""
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def writer_view(label: str, name: str, date: str, base: Path | None = None) -> Path:
    """執筆・書き直しの作業フォルダ: リポジトリの外に、コードと同じ版の写しを置き、本紙の記事(docs/_posts)は事例の日付より前の
    ものだけを写す(本番の組版は 03:00 に走るので、その号と後の号の記事はまだ無い)。秘密(.env)と Git は置かない。
    2026-12-11: 書き手が過去の記事を新しい順に読み、本番にはまだ無い同じ日の記事に当たって、前日の経緯の記事を読まなかった"""
    v = isolated_work(label, name, base)
    for p in CODE.iterdir():
        if p.name not in VIEW_SKIP:
            copy_in(p, v / p.name)
    copy_in(CODE / "docs" / "_data", v / "docs" / "_data")
    (v / "docs" / "_posts").mkdir()
    for p in (CODE / "docs" / "_posts").glob("*.md"):
        if p.name[:10] < date:
            shutil.copy2(p, v / "docs" / "_posts" / p.name)
    (v / "metrics" / "work").mkdir(parents=True)
    return v


def scrub_env() -> None:
    """子(codex・claude とその道具)が引き継ぐ環境から、本体のリポジトリの場所を含む値を外す(PATH は本体を指す要素だけ落とす)。
    残すと、作業フォルダの外へ移っても OLDPWD・PWD などから本体の Git・後の日付の記事・.env に届く(Sol 監査 r4 2026-12-11)。
    このプロセスの中だけを変える(--run は事例ごとに別のプロセスで呼ぶ)。固定ページの指定は残す(出典の変化の事例は作業フォルダが
    リポジトリの中なので、その置き場も本体の場所を含む。消すと fetch_page.py が実ページを取りに行く。Sol 監査 r5)"""
    code = str(CODE)
    for k, v in list(os.environ.items()):
        if k == FIXED_PAGES_ENV:
            continue
        if k == "PATH":
            os.environ[k] = os.pathsep.join(p for p in v.split(os.pathsep) if code not in p)
        elif code in v:
            del os.environ[k]


def run_one(name: str, label: str) -> dict:
    """事例1つを1回走らせて、答えと照らした結果を OUT/<label>/<name>.json に残す(--run が事例ごとに別のプロセスで呼ぶ)。"""
    case = load_cases([name])[name]
    probs = case_problems(case)
    if probs:
        sys.exit(f"{name}: 事例の形が崩れている: {probs[:5]}")
    work = OUT / label / name
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    pages_json = json.dumps(case["pages"], ensure_ascii=False)
    (work / "pages.json").write_text(pages_json, encoding="utf-8")      # 記録
    writes = case["kind"] in ("write", "revise")
    su = case["kind"] in ("source_update", "source_update_review")
    # 作業フォルダを ROOT にするセッション(校閲・出典の変化)は、リポジトリの外のフォルダで走らせる。リポジトリの中に置くと、
    # セッションが git などで本物のリポジトリの発行済みの記事を見つけ、事例の版と取り違える(2026-12-11: 説明を足した事例の記事を
    # 校閲が発行した版の文を引用して差し戻した)。記録の置き場には、そのフォルダへのリンクを残す
    # 執筆・書き直しも外で走らせ、本紙の記事は事例の日付より前のものだけを見せる(writer_view)。
    # 出典の変化は本番の判定(source_watch)が git のリポジトリの中で codex を呼ぶ前提なので、リポジトリの中の作業フォルダのまま
    sess = writer_view(label, name, case["date"]) if writes else work if su else isolated_work(label, name)
    if sess != work:
        (work / "session").symlink_to(sess)
    # 固定ページは作業フォルダの中に置いて、その場所を子(codex・claude とその道具)へ渡す。記録の置き場(リポジトリの中)を渡すと、
    # セッションがその絶対パスから本体の Git・後の日付の記事・.env に届く(Sol 監査 r3 2026-12-11)
    pages = sess / "bench-pages.json"
    pages.write_text(pages_json, encoding="utf-8")
    os.environ[FIXED_PAGES_ENV] = str(pages)
    scrub_env()
    res = {"write": run_write, "revise": run_revise, "source_update": run_source_update,
           "source_update_review": run_source_update}.get(case["kind"], run_review)(name, case, label, sess)
    res.update({"case": name, "kind": case["kind"], "rule": case["rule"],
                "problems": (judge_write(case["expect"], res["answer"], case["materials"]) if writes
                             else judge_source_update(case, res["answer"]) if su
                             else judge_review(case["expect"], res["answer"])),
                "shape_problems": shape_problems(res.get("check_problems") or []) if writes and res["answer"] else []})
    res["pass"] = not res["problems"] and not res["shape_problems"]
    res["summary"] = summary(case["kind"], res["answer"])
    (OUT / label / f"{name}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def prompt_hash() -> str:
    h = hashlib.sha256()
    for pat in PROMPT_FILES:
        for p in sorted(CODE.glob(pat)):
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


def run(names: list[str], label: str) -> int:
    cases = load_cases(names or None)
    bad = {n: case_problems(c) for n, c in cases.items()}
    bad = {n: p for n, p in bad.items() if p}
    if bad:
        sys.exit(f"事例の形が崩れている(走らせない): {bad}")
    d = OUT / label
    d.mkdir(parents=True, exist_ok=True)
    (d / "_meta.json").write_text(json.dumps({"write_model": CODEX_WRITE_MODEL, "review_model": REVIEW_MODEL, "prompt_hash": prompt_hash(),
                                              "cases": sorted(cases)}, ensure_ascii=False), encoding="utf-8")

    def child(n: str) -> dict:
        # 事例ごとに別のプロセス(出典の本文の環境変数と、校閲の作業フォルダを事例ごとに分ける)。子は codex・claude を起こすので、
        # 本番と同じ run_group で起動し、時間切れでは子孫まで止めてその事例だけ不合格にする(2026-10-21 組 P の取り込み)
        try:
            r = pipelib.run_group([sys.executable, str(Path(__file__).resolve()), "--one", n, "--label", label], timeout=3600)
        except subprocess.TimeoutExpired as e:
            so, se = pipelib.partial_output(e)
            r = subprocess.CompletedProcess(e.cmd, 124, so, se)
        (d / f"{n}.log").write_text((r.stdout or "") + (r.stderr or ""), encoding="utf-8")
        f = d / f"{n}.json"
        if r.returncode != 0 or not f.exists():
            return {"case": n, "pass": False, "problems": [f"走らせられない(exit {r.returncode}): {(r.stderr or r.stdout or '')[-300:]}"],
                    "summary": ""}
        return json.loads(f.read_text(encoding="utf-8"))
    with concurrent.futures.ThreadPoolExecutor(PARALLEL) as ex:
        results = list(ex.map(child, cases))
    for r in results:
        print(f"{'合格' if r['pass'] else '不合格'} {r['case']}: {r.get('summary', '')}"
              + (f"\n    → 規則: {' / '.join(r['problems'])}" if r.get("problems") else "")
              + (f"\n    → 形(本番なら差し戻し・元の稿のまま): {' / '.join(r['shape_problems'])}" if r.get("shape_problems") else ""),
              flush=True)
    n_ok = sum(1 for r in results if r["pass"])
    print(f"rule_bench: {n_ok}/{len(results)} 合格(記録 {d.relative_to(ROOT)}/)", flush=True)
    return 0 if n_ok == len(results) else 1


def main() -> int:
    pipelib.exit_on_term()      # SIGTERM でも、起動した事例・執筆・校閲のセッションを子孫ごと止めてから終わる
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", nargs="*", metavar="CASE", help="事例を走らせる(名指しが無ければ全部)")
    ap.add_argument("--label", default=datetime.datetime.now().strftime("%Y%m%dT%H%M%S"))
    ap.add_argument("--one", metavar="CASE", help=argparse.SUPPRESS)
    ap.add_argument("--check", action="store_true", help="事例ファイルの形だけを検める")
    a = ap.parse_args()
    if a.one:
        r = run_one(a.one, a.label)
        print(f"{'合格' if r['pass'] else '不合格'} {a.one}: {r['summary']}")
        return 0
    if a.check:
        bad = {n: case_problems(c) for n, c in load_cases().items()}
        for n, p in bad.items():
            print(f"{n}: " + ("ok" if not p else " / ".join(p)))
        return 1 if any(bad.values()) else 0
    if a.run is not None:
        return run(a.run, a.label)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
