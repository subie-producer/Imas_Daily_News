#!/usr/bin/env python3
"""アイマスNEWS(α) 紙面 lint(required check)。

REQUIREMENTS.md 4.4 の実装。赤なら auto-merge 不可。

  python3 scripts/lint.py                 # 構造検査のみ(ネットワーク検査は変更ファイルが対象)
  python3 scripts/lint.py --base <sha>    # append-only 検査・変更ファイル特定の基準コミット
  python3 scripts/lint.py --full          # 全記事の URL 生存確認を含む(定期監査用)
  python3 scripts/lint.py --no-net        # URL 生存確認を行わない(ローカル用)

CI では BASE_SHA 環境変数(PR の base)を渡す。
エラーは exit 1(マージ不可)、警告は annotation のみ。
"""
import argparse
import collections
import datetime
import json
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pipelib import (classify_source, is_discovery_only,  # noqa: E402  出典種別は URL から判定する
                     has_editorial, EDITORIAL_UNTIL, browser_only)

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
POSTS = DOCS / "_posts"
EDITIONS = DOCS / "_editions"
EDITORIALS = DOCS / "_editorials"
CANDIDATES = ROOT / "candidates"
IDOLS = DOCS / "_data" / "idols.json"

# ---- 紙面の定数(REQUIREMENTS.md に由来。変更時は要件書と要同期) -------------
TITLE_MAX = 45          # 見出し上限(警告)
# リード文は上限だけ見る(規程9)。本文と同じ理由で、字数のために言葉を足させない。上限と文末の検査は執筆の検算と同じ
# renderlib.lede_problem(上限は renderlib.LEDE_MAX。以前の LEDE_RANGE=(0, 140) と同じ値を1つの定義で持つ)。
# 赤にするのは、執筆の検算が差し戻すようになった号から(それより前の号は警告)
LEDE_CONTRACT_FROM = "2026-10-31"
EXCERPT_MAX = 80        # 社説抜粋の目安(警告)
# 枠(rank)と本文の長さの対応(編集規程9)。
#
# **枠は書き上がりから機械が決める**(compose.assign_ranks)。字数を枠に合わせさせると
# 「large なのに medium 2本ぶんしかない記事」が出る(2026-08-27号の実測: large の
# 中央値 527字)。順序を逆にし、水増しの動機をなくした。
# ここでは「付いている枠が長さと合っているか」だけを検査する。
BODY_RANGE = {
    # lead は長さではなく話題の大きさで決まる枠なので、下限で縛らない
    # (その日最大の話題が、出典の情報量ゆえに短くなることはある)
    "lead": (0, 99999),
    "large": (700, 99999),   # 一面は号内1本なので、1000字超でも lead 以外は large に入る
    "medium": (450, 699),
    "small": (0, 449),
    "roundup": (0, 99999),   # 面の種類であって大小ではない
    "culture": (0, 99999),
}
# 「字数を先に決めるのをやめ、書き上がりから枠を当てる」に切り替えた最初の号。
# これより前は字数を先に決めて書かせていたので、上の範囲では測れない
BODY_RANGE_FROM = "2026-08-28"
# 残り日数の言い方(renderlib.countdown_phrase)を赤にする最初の号。それより前の号は当時の依頼文で書かれている
COUNTDOWN_FROM = "2026-12-02"
RANK_BELOW = {"lead": "large", "large": "medium", "medium": "small", "small": "small",
              "roundup": "roundup", "culture": "culture"}  # roundup/culture は規程2の減格対象外
# 記事本数の下限(編集規程11)。lead 欠落はエラー、下限割れは警告(publish が Discord 通知)
# roundup は本数に数えない(まとめで下限を満たしたことにすると、単独記事の不足が隠れる)
ARTICLE_MIN = 8
# SP ダイジェスト 1画面制約(2.1)。モック実測(4+3+2+2=11行)から導出した暫定値。
DIGEST_MAX_ROWS_PER_GROUP = 4
DIGEST_MAX_TOTAL_ROWS = 12
DIGEST_LABELS = ["本日", "昨日", "継続中", "明日"]
ISSUE_TIME = "T06:00:00+09:00"
WEEKDAYS = "月火水木金土日"

RELATIVE_WORDS = {"本日": 0, "今日": 0, "昨日": -1, "明日": +1}
ABS_DATE_RE = re.compile(r"(\d{1,2})月(\d{1,2})日")

# 出典バッジの信頼順(強い順)。記事 src は引用出典の最弱種別(compose と同一規則)。
# 以前は「2026-07-14 以前は旧規則(最強種別)で発行済み」として検査から外していたが、
# 最強種別を名乗ることは過大表示そのものであり、除外は誤りを守っていた。
# scripts/retag_sources.py で全号を最弱規則へ揃えたので、除外はもう無い
SRC_ORDER = ["公式", "準公式", "当事者", "演者", "報道", "ファン", "二次情報", "もちより", "未確認"]

URL_TIMEOUT = 15
URL_UA = "Mozilla/5.0 (compatible; ImasNewsLint/1.0; +https://github.com/subie-producer/Imas_Daily_News)"
# ログイン必須で機械的な生存確認ができないホスト(候補照合・出典明示は通常どおり)
URL_CHECK_SKIP_HOSTS = {"x.com", "twitter.com", "www.x.com", "www.twitter.com"}


class Report:
    def __init__(self):
        self.errors = 0
        self.warnings = 0

    def _emit(self, kind, path, msg):
        rel = str(Path(path).relative_to(ROOT)) if str(path) != "-" else ""
        print(f"::{kind} file={rel}::{msg}" if rel else f"::{kind}::{msg}")
        print(f"  [{kind.upper()}] {rel}: {msg}", file=sys.stderr)

    def error(self, path, msg):
        self.errors += 1
        self._emit("error", path, msg)

    def warn(self, path, msg):
        self.warnings += 1
        self._emit("warning", path, msg)

    def notice(self, msg):
        print(f"::notice::{msg}")


def check_lede(rep, path, fm: dict) -> None:
    """リードは上限の字数までの1文で、文末まで書き切る(執筆の検算と同じ renderlib.lede_problem)。執筆の出力の上限は広く取ってあり
    (黙って切らない)、超えた・切れたリードは検算が差し戻す。それでも紙面に来たものは黙って載せない(LEDE_CONTRACT_FROM からの号は赤)。"""
    why = lede_problem(fm.get("lede"))
    if why:
        (rep.error if str(fm.get("edition") or "") >= LEDE_CONTRACT_FROM else rep.warn)(path, why)


def load_schema(name):
    return Draft202012Validator(
        json.loads((ROOT / "schema" / name).read_text(encoding="utf-8"))
    )


def _norm(v):
    """YAML が date 型に解釈した値を ISO 文字列へ戻す(スキーマは文字列契約)。"""
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def parse_frontmatter(path):
    """--- で挟まれた frontmatter と本文を返す。不正なら (None, None)。"""
    text = path.read_text(encoding="utf-8")
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", text, re.DOTALL)
    if not m:
        return None, None
    return _norm(yaml.safe_load(m.group(1))), m.group(2)


def schema_check(rep, path, validator, data):
    ok = True
    for err in validator.iter_errors(data):
        loc = "/".join(str(p) for p in err.absolute_path) or "(root)"
        rep.error(path, f"スキーマ違反 {loc}: {err.message}")
        ok = False
    return ok


WITHDRAWN = ROOT / "withdrawn.yml"
LATE_ADDED = ROOT / "late_additions.yml"


def _is_date(s: str) -> bool:
    """YYYY-MM-DD の実在する日付か(打ち間違いの 2026-02-30 を通さない。監査指摘 r96)。"""
    try:
        return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s)) and bool(datetime.date.fromisoformat(s))
    except ValueError:
        return False


REWRITES = ROOT / "rewrites.yml"
# 編集長が書き直しを認めた範囲(記録の at と、対象の号の範囲)。記録を足すだけでは例外にならない: 認める範囲はここ
# (コードの変更=監査を通る)で決める。2026-10-08: GPT-6-Luna が調整前の依頼文で書いた 10/3〜10/7 号の記事
REWRITE_AUTHORIZATIONS = ({"at": "2026-10-08", "from": "2026-10-03", "to": "2026-10-07"},)
# 書き直しで変えてよい欄(本文と内容の欄)。rank は本文の長さで付け直す分だけ(一面・まとめ・ファン面は動かさない)。
# corrections は既にある記録を残したまま。それ以外(candidate_ids など素材との系譜)は変えられない
REWRITE_KEYS = {"src", "title", "lede", "tags", "sources", "event_date", "title_fact_ids", "lede_fact_ids", "verified_facts", "rank"}


def load_rewrites(text: str | None = None) -> tuple[list[dict], list[str]]:
    """編集長の判断で、訂正の注記なしに書き直した過去の記事の記録(2026-10-08「今回に限っては免責なしに全部やって良い」)。
    形は取り下げの記録と同じ(post・at・by・reason)。append-only の例外として通すのは、**この差分で記録を足した**記事の
    書き直しだけ(記録を恒久的な許可証にしない)。slug・号・面は変えられず、既にある訂正の記録は消せない。"""
    if text is None:
        if not REWRITES.exists():
            return [], []
        text = REWRITES.read_text(encoding="utf-8")
    return load_withdrawn(text)


def rewrite_record_errors(old_rows: list, rows: list, modified_now: set[str]) -> list[str]:
    """書き直しの記録の差分の検査: 末尾への追記だけ・追記した記録はこの差分で実際に変えた記事のもの。"""
    errs = []
    if rows[:len(old_rows)] != old_rows:
        errs.append("書き直しの記録が消された・書き換えられた・並べ替えられた(記録は末尾への追記だけ)")
    for r in rows[len(old_rows):]:
        if not isinstance(r, dict):
            continue
        if r.get("post") not in modified_now:
            errs.append(f"書き直しの記録 {r.get('post')} に対応する記事の変更が、この差分に無い")
        ed = str(r.get("post") or "")[:10]
        if not any(str(r.get("at")) == a["at"] and a["from"] <= ed <= a["to"] for a in REWRITE_AUTHORIZATIONS):
            errs.append(f"書き直しの記録 {r.get('post')}(at {r.get('at')})は、編集長が認めた書き直しの範囲"
                        "(lint.REWRITE_AUTHORIZATIONS)に無い")
    return errs


def rewrite_change_errors(old: dict, new: dict) -> list[str]:
    """書き直した記事の frontmatter の変更の検査: 変えてよい欄(REWRITE_KEYS)だけ・訂正の記録は残す・一面などの枠は動かさない。"""
    errs = []
    for k in sorted(set(old) | set(new)):
        if k in REWRITE_KEYS or k == "corrections" or old.get(k) == new.get(k):
            continue
        errs.append(f"書き直しで {k} は変えられない")
    if (new.get("corrections") or [])[:len(old.get("corrections") or [])] != (old.get("corrections") or []):
        errs.append("書き直しで既にある訂正の記録を消した・変えた")
    fixed = {"lead", "roundup", "culture"}
    if old.get("rank") != new.get("rank") and (old.get("rank") in fixed or new.get("rank") in fixed):
        errs.append(f"書き直しで枠を {old.get('rank')} → {new.get('rank')} に変えた(長さで付け直すのは一面・まとめ・ファン面以外だけ)")
    return errs


def correction_change_errors(old: dict, new: dict) -> list[str]:
    """訂正した過去の記事・社説の frontmatter の変更の検査: 訂正の記録は末尾への追記だけ・号や面などの枠は変えない。
    2026-10-14 監査指摘: 件数の増加だけを見ていたので、既にある訂正の記録を書き換えて1件足しても通った
    (初出の表記や訂正の経緯が読者から消える。第1号以降は append-only・訂正ボックス)"""
    errs = []
    o, n = old.get("corrections") or [], new.get("corrections") or []
    if n[:len(o)] != o:
        errs.append("append-only 違反: 既にある訂正の記録を変えた・消した・並べ替えた(訂正の記録は末尾への追記だけ)")
    if len(n) <= len(o):
        errs.append("append-only 違反: 過去紙面の変更には corrections の追記が必要")
    for k in ("slug", "edition", "brand", "rank"):  # src はソース再分類の訂正を許容
        if k in old and old.get(k) != new.get(k):
            errs.append(f"append-only 違反: 訂正で {k} は変更できない")
    return errs


REVOKED_UPDATES = ROOT / "revoked_updates.yml"
# 発行済みの記事の「その後の動き」(updates)への追記は止めた(編集長 2026-11-01「追記ではなく、間違った情報の修正だけ。追記するなら
# 記事を出せ」)。この時刻より前に自動の追記(source_watch。最後は 2026-11-01 07:30 の収集)が足した分だけ、まだ main に入っていない
# 号のブランチの差分として通す。それより後の at の追記は通さない
UPDATES_APPEND_UNTIL = "2026-11-01T08:00:00+09:00"


def _before_append_cutoff(at) -> bool:
    try:
        t = datetime.datetime.fromisoformat(str(at))
        return t.tzinfo is not None and t < datetime.datetime.fromisoformat(UPDATES_APPEND_UNTIL)
    except ValueError:
        return False


def update_change_errors(old: dict, new: dict, old_body: str, new_body: str, revoked: set[str] = frozenset()) -> list[str]:
    """その後の動き(updates)だけが変わった過去の記事の検査。通すのは、取り消しの台帳(revoked_updates.yml)に載った at の更新を
    外したことだけ(残りの更新の順と中身・本文・ほかの欄は1字も変えない)。revoked はこの記事について台帳に載った at の集合。
    新しい追記は通さない(編集長 2026-11-01「追記するなら記事を出せ」。UPDATES_APPEND_UNTIL より前の自動の追記だけは通す)。
    訂正欄(corrections)はこちらの誤りだけに使うので、ここでは触らせない"""
    errs = []
    o, n = old.get("updates") or [], new.get("updates") or []
    kept = [u for u in o if not (isinstance(u, dict) and str(u.get("at")) in revoked)]
    if n[:len(kept)] != kept:
        errs.append("append-only 違反: 既にあるその後の動き(updates)を変えた・消した・並べ替えた"
                    "(外せるのは revoked_updates.yml に post・at・reason を載せた更新だけ)")
    for u in n[len(kept):]:
        if not (isinstance(u, dict) and _before_append_cutoff(u.get("at"))):
            errs.append("append-only 違反: その後の動き(updates)への追記は止めた(編集長 2026-11-01「追記するなら記事を出せ」。"
                        f"出典の変化は続報の記事にする): at {u.get('at') if isinstance(u, dict) else u}")
    for k in sorted((set(old) | set(new)) - {"updates"}):
        if old.get(k) != new.get(k):
            errs.append(f"append-only 違反: その後の動きの変更で {k} を変えた")
    # 本文はそのまま比べる(前後の空白の違いも Markdown の字下げを変えうる。末尾の改行の有無だけはならす。Sol 監査 b5)
    if (old_body or "").rstrip("\n") != (new_body or "").rstrip("\n"):
        errs.append("append-only 違反: その後の動きの変更で本文を変えた")
    return errs


def load_revoked_updates(text: str | None = None) -> tuple[list[dict], list[str]]:
    """発行済みの記事から外した、誤った「その後の動き」の記録(取り下げの withdrawn.yml と同じ考え方)。戻りは (記録の並び, 形式の誤り)。
    1行 = post(docs/_posts のファイル名。拡張子なし)・at(外した更新の at の文字列そのまま。時差つきの ISO 8601)・reason(理由)。
    どれも空でない文字列。記録は末尾への追記しかできない。形式に誤りがあれば、どの取り消しも通さない"""
    if text is None:
        if not REVOKED_UPDATES.exists():
            return [], []
        text = REVOKED_UPDATES.read_text(encoding="utf-8")
    try:
        rows = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [], [f"YAML として読めない: {e}"]
    rows = [] if rows is None else rows
    if not isinstance(rows, list):
        return [], ["先頭が配列でない"]
    errs, seen = [], set()
    for i, r in enumerate(rows):
        ok = (isinstance(r, dict) and set(r) == {"post", "at", "reason"}
              and all(isinstance(r[k], str) and r[k].strip() for k in r)
              and re.fullmatch(r"\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*", r["post"]))
        if ok:
            try:
                ok = datetime.datetime.fromisoformat(r["at"]).tzinfo is not None
            except ValueError:
                ok = False
        if not ok:
            errs.append(f"{i + 1}件目の形式が違う(post・at・reason の3項目、どれも空でない文字列。at は外した更新の at を"
                        "引用符で囲んだ時差つきの文字列のまま)")
        elif (r["post"], r["at"]) in seen:
            errs.append(f"{r['post']} の {r['at']} が二重に記録されている")
        else:
            seen.add((r["post"], r["at"]))
    return rows, errs


def revoked_record_errors(old_rows: list, rows: list, removed_now: set[tuple[str, str]]) -> list[str]:
    """取り消しの記録の差分の検査(基準版の並び → 現行の並び)。記録は末尾への追記だけで、追記した記録はこの差分で実際に外した更新
    (記事・at)のものに限る(取り下げの記録と同じ。記録を恒久的な許可証にしない)。"""
    errs = []
    if rows[:len(old_rows)] != old_rows:
        errs.append("その後の動きの取り消しの記録が消された・書き換えられた・並べ替えられた(記録は末尾への追記だけ)")
    for r in rows[len(old_rows):]:
        if isinstance(r, dict) and (r.get("post"), r.get("at")) not in removed_now:
            errs.append(f"その後の動きの取り消しの記録 {r.get('post')}(at {r.get('at')})に対応する更新の取り消しが、この差分に無い")
    return errs


def load_withdrawn(text: str | None = None, path: Path | None = None) -> tuple[list[dict], list[str]]:
    """取り下げた記事の記録(編集長の判断で紙面から外した記事)。戻りは (記録の並び, 形式の誤り)。
    append-only の例外: 記録のある記事の削除と、**同じ差分で**その号の機械算出値(記事数・面数)の更新を通す。
    1行 = post(docs/_posts のファイル名。拡張子なし)・at(取り下げた日)・by(判断した人)・reason(理由)。どれも空でない文字列。
    記録は末尾への追記しかできない(黙って消したことにしない)。text を渡せばそれを読む(基準コミットの版との照合用)。
    後からの追加掲載の記録(late_additions.yml。load_late_added)も同じ形で、path を変えて読む。"""
    if text is None:
        path = WITHDRAWN if path is None else path   # 呼び出し時に解決する(テストが WITHDRAWN を差し替えられるように)
        if not path.exists():
            return [], []
        text = path.read_text(encoding="utf-8")
    try:
        rows = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [], [f"YAML として読めない: {e}"]
    rows = [] if rows is None else rows
    if not isinstance(rows, list):
        return [], ["先頭が配列でない"]
    errs, seen = [], set()
    for i, r in enumerate(rows):
        ok = (isinstance(r, dict) and set(r) == {"post", "at", "by", "reason"}
              and all(isinstance(r[k], str) and r[k].strip() for k in r)
              and re.fullmatch(r"\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*", r["post"])
              and _is_date(r["at"]))
        if not ok:
            errs.append(f"{i + 1}件目の形式が違う(post・at・by・reason の4項目、どれも空でない文字列。at は YYYY-MM-DD)")
        elif r["post"] in seen:
            errs.append(f"{r['post']} が二重に記録されている")
        else:
            seen.add(r["post"])
    return rows, errs


def withdrawal_record_errors(old_rows: list, rows: list, deleted_now: set[str]) -> list[str]:
    """取り下げの記録の差分の検査(基準版の並び → 現行の並び)。記録は末尾への追記だけで(消す・書き換える・並べ替えると、
    記事が消えた理由が失われる)、追記した記録はこの差分で実際に消した記事のものに限る(監査指摘 r91・r92)。"""
    errs = []
    if rows[:len(old_rows)] != old_rows:
        errs.append("取り下げの記録が消された・書き換えられた・並べ替えられた(記録は末尾への追記だけ)")
    for r in rows[len(old_rows):]:
        if isinstance(r, dict) and r.get("post") not in deleted_now:
            errs.append(f"取り下げの記録 {r.get('post')} に対応する記事の削除が、この差分に無い")
    return errs


# 取り下げに伴って号スナップショットで変わってよい項目(本文は1字も変えない)
WITHDRAWAL_EDITION_KEYS = {"article_count", "pages", "corrected_count", "digest", "lead_slug"}


def edition_withdrawal_ok(old: dict, new: dict, old_raw: str, new_raw: str, gone: set[str]) -> str:
    """取り下げ(gone = この差分でこの号から消した記事の slug)に伴う号スナップショットの変更か。"" なら認める、でなければ理由。
    - 変わってよいのは WITHDRAWAL_EDITION_KEYS だけ。本文(frontmatter の後ろ)は生の文字列で完全一致
    - 目次(digest)は、消した記事を指す行を除いただけ(ほかの行・群・並びは変えない)
    - 一面(lead_slug)は、一面を消したときだけ変えてよい(立て直した記事の検査は promotion_ok)
    記事数・面数の値そのものは、号の照合(実記事数・ブランド数)で確かめる。"""
    diff_keys = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    if diff_keys - WITHDRAWAL_EDITION_KEYS:
        return f"取り下げで変えてよい項目の外を変えている: {sorted(diff_keys - WITHDRAWAL_EDITION_KEYS)}"
    if old_raw.partition("\n---")[2] != new_raw.partition("\n---")[2]:
        return "取り下げで号の本文を変えている"
    want = [{**g, "rows": [r for r in (g.get("rows") or []) if r.get("slug") not in gone]} for g in (old.get("digest") or [])]
    if (new.get("digest") or []) != want:
        return "目次(digest)の変更が、取り下げた記事の行を除くことだけになっていない"
    if new.get("lead_slug") != old.get("lead_slug") and old.get("lead_slug") not in gone:
        return "取り下げていない一面(lead_slug)を差し替えている"
    return ""


def load_late_added(text: str | None = None) -> tuple[list[dict], list[str]]:
    """発行済みの号へ後から足した記事の記録(編集長の判断。発行に間に合わなかった記事を、読者に効くうちに同じ号へ戻す)。
    形は取り下げの記録と同じ: post・at(足した日)・by(判断した人)・reason。末尾への追記だけ。"""
    return load_withdrawn(text, LATE_ADDED)


def late_added_record_errors(old_rows: list, rows: list, added_now: set[str]) -> list[str]:
    """追加掲載の記録の差分の検査。記録は末尾への追記だけで、追記した記録はこの差分で実際に足した記事のものに限る。"""
    errs = []
    if rows[:len(old_rows)] != old_rows:
        errs.append("追加掲載の記録が消された・書き換えられた・並べ替えられた(記録は末尾への追記だけ)")
    for r in rows[len(old_rows):]:
        if isinstance(r, dict) and r.get("post") not in added_now:
            errs.append(f"追加掲載の記録 {r.get('post')} に対応する記事の追加が、この差分に無い")
    return errs


# 追加掲載に伴って号スナップショットで変わってよい項目。目次・一面・ランキングは発行時のまま(足した記事は本文の面にだけ出る)
LATE_ADDED_EDITION_KEYS = {"article_count", "pages"}


def edition_late_addition_ok(old: dict, new: dict, old_raw: str, new_raw: str) -> str:
    """追加掲載に伴う号スナップショットの変更か。"" なら認める、でなければ理由。
    変わってよいのは記事数・面数だけ(値は号の照合で実記事数・ブランド数と確かめる)。本文は生の文字列で完全一致。"""
    diff_keys = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    if diff_keys - LATE_ADDED_EDITION_KEYS:
        return f"追加掲載で変えてよい項目(記事数・面数)の外を変えている: {sorted(diff_keys - LATE_ADDED_EDITION_KEYS)}"
    if old_raw.partition("\n---")[2] != new_raw.partition("\n---")[2]:
        return "追加掲載で号の本文を変えている"
    return ""


def promotion_ok(old: dict, new: dict, old_body: str, new_body: str) -> bool:
    """一面を取り下げた号で、残りの記事を一面へ立て直す変更か: frontmatter で変わったのは rank だけで lead になり、本文は同じ。"""
    diff_keys = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    # roundup・culture は一面に立てない(段を上書きすると、まとめ・ファン面だったことが失われる。監査指摘 r99)
    return (diff_keys == {"rank"} and new.get("rank") == "lead" and old.get("rank") not in ("lead", "roundup", "culture")
            and old_body == new_body)


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True
    )


# ---- 出典種別 lint -----------------------------------------------------------

def src_rank(t):
    return SRC_ORDER.index(t) if t in SRC_ORDER else len(SRC_ORDER)


# 見出し・リード・ダイジェストの行は、テンプレートが**そのまま文字として**出す欄。
# ここに Markdown 記法が混ざると、読者には `**強調**` がそのまま見える。
# 本文(Markdown)では正しく太字になるので、混同しやすい。
from renderlib import countdown_phrase, lede_problem, markdown_in_plain, strip_notice  # noqa: E402  検算(執筆の答えの検め)と同じ基準を1つの定義で持つ


def check_plain_text(rep, path, label, value):
    """プレーンテキストとして出る欄に、記法が残っていないか。

    書き手は Markdown で考えるので、見出しやリードにも `**` を書いてしまう。
    テンプレートはそれを解釈しないため、記号がそのまま紙面に出る
    (他所のサイトで、本文に `**…**` が32か所そのまま出ているのを見た。
    誰も一度も通し読みしていない、という形で読者に伝わってしまう)。
    """
    v = str(value or "")
    m = markdown_in_plain(v)
    if m:
        rep.error(path, f"{label} に Markdown 記法が残っている(この欄は記号がそのまま紙面に出る): "
                        f"…{v[max(0, m.start() - 12):m.end() + 12]}…")


def check_source_types(rep, path, fm):
    """出典の種別が **URL からの判定**と合っているか。記事 src は最弱種別か。

    照合の相手は `source_types.yml` であって、収集役の申告ではない。
    申告同士を突き合わせていたころは、攻略サイトを「公式」と申告すれば
    候補も記事も最弱も「公式」で揃い、過大表示を1件も止められなかった。
    """
    if not fm.get("sources"):
        return
    resolved = []
    for s in fm["sources"]:
        # リンク集・RSSミラーは**出典にできない**。中身を持たないので、
        # そこを開いても記事の事実は確認できない。リンク先を出典にする
        if is_discovery_only(s["url"]):
            rep.error(path, f"出典にできないサイト: {s['url']} は他所の記事の見出しと"
                            f"リンクを並べているだけで、中身を持たない。"
                            f"リンク先を開いて、そちらを出典にすること")
        # **未確認を素通りさせない。**
        # 以前は「未確認は確認状態だから種別で上書きしない」として例外にしていたが、
        # そのせいで判定表が知っている出典まで未確認のまま紙面に残った(実測7件)。
        # 未確認でよいのは、判定表がそのドメイン・アカウントを知らないときだけで、
        # そのときは classify_source も未確認を返すので、下の照合が通る(規程2.5)
        want = classify_source(s["url"])
        if s.get("type") != want:
            d = "過大表示" if src_rank(s.get("type")) < src_rank(want) else "過小表示"
            rep.error(path, f"出典 type が URL の判定と不一致({d}。{s['url']}: "
                            f"記事 {s.get('type')} / 判定 {want})")
        resolved.append(want)
    # 記事バッジは引用出典の**最弱**種別(compose の検収と同一規則)
    want = max(resolved, key=src_rank)
    got = fm.get("src")
    if got != want:
        d = "過大表示" if src_rank(got) < src_rank(want) else "過小表示"
        rep.error(path, f"src は引用出典の最弱種別 {want} にする(現: {got}。{d})")


# ---- 時制 lint ---------------------------------------------------------------

# 紙面が読者に届く時刻。号日付でもこれより前に終わることは、読む時点では終わっている
ISSUE_HOUR = 6
# 「これから終わる/まだ間に合う」と読める語。過去形(終了した・締め切られた)は含めない
UPCOMING_WORDS = ("終了する", "終了予定", "まで開催", "まで実施", "開催されている", "開催中",
                  "受付中", "受け付けている", "販売中", "お見逃しなく", "間に合", "急ぎ",
                  "できる", "本日まで", "まもなく")


def check_before_issue(rep, path, text, edition_date, where):
    """号日付の 06:00 より前に終わることを、これからのこととして書いていないか。

    紙面は 06:00 に出る。4時59分に終わるものを当日号で「本日未明に終了する」と
    書くと、読者が読む時点では既に終わっており、できることは何も無い
    (2026-08-30号の実例)。ゲームの締切は 4:59 が定番なので、繰り返し起きる。
    """
    md = rf"{edition_date.month}月{edition_date.day}日"
    # 全角の数字・コロンで書かれることがあるので揃えてから見る
    flat = unicodedata.normalize("NFKC", text or "")
    for sentence in re.split(r"[。\n]", flat):
        # 発行前を指す言い方は2通り。号日付+06:00より前の時刻か、「本日未明」の類
        marks = [m.group(0) for m in re.finditer(rf"{md}[^\d]{{0,8}}(\d{{1,2}})[:時](\d{{2}})", sentence)
                 if int(m.group(1)) < ISSUE_HOUR]
        marks += [w for w in ("本日未明", "今日未明", "本日早朝", "今朝未明") if w in sentence]
        if not marks:
            continue
        hit = [w for w in UPCOMING_WORDS if w in sentence]
        if hit:
            # 語の近接で見るヒューリスティック。引用や複数の催しが混ざる文を理解しないので、
            # **赤にせず所見として校閲へ渡す**(監査指摘)。校閲が文脈を確かめて判定する
            rep.warn(path, f"[所見] 発行前の時刻({where}): 「{marks[0]}」は発行 {ISSUE_HOUR}:00 より前なのに"
                           f"「{'/'.join(hit)}」と、これからのこととして書いている可能性。"
                           f"当たっていれば過去として書くか、前日の号で扱う(規程12)")


def check_countdown(rep, path, edition: str, text, where):
    """残り日数の言い方(renderlib.countdown_phrase。執筆の検算と同じ基準)。その規則で書かれた号(COUNTDOWN_FROM 以降)だけを見る
    (枠の検査と同じく、発行済みの号を当時無かった基準で叱らない)。"""
    if str(edition) >= COUNTDOWN_FROM and countdown_phrase(text):
        rep.error(path, f"{where}に残り日数の言い方「{countdown_phrase(text)}」がある。期日は日付で書く"
                        f"(「12月2日17時59分に販売終了」。write-article.md 4)")


def check_tense(rep, path, text, edition_date, where):
    """相対表現(本日/昨日/明日)と絶対日付(M月D日)が同一文内で矛盾しないか。"""
    for sentence in re.split(r"[。\n]", text or ""):
        rels = [w for w in RELATIVE_WORDS if w in sentence]
        if not rels:
            continue
        for m in ABS_DATE_RE.finditer(sentence):
            month, day = int(m.group(1)), int(m.group(2))
            expected = {
                (edition_date + datetime.timedelta(days=RELATIVE_WORDS[w])) for w in rels
            }
            if not any(e.month == month and e.day == day for e in expected):
                # 相対語と日付の共起だけで見るヒューリスティック(「本日発表、9月19日開催」の
                # ような正しい文も引っかかる)。**赤にせず所見として校閲へ渡す**(監査指摘)
                rep.warn(
                    path,
                    f"[所見] 時制矛盾({where}): 「{'/'.join(rels)}」と「{m.group(0)}」が同一文に共起するが"
                    f"号日付 {edition_date} と整合しない可能性。文脈を確かめて判定すること",
                )


# ---- URL 生存確認 -------------------------------------------------------------

def url_alive(url):
    """(ok, detail, verdict) を返す。verdict は結果の種類:
      "alive"       生きている(ok=True)
      "dead"        サーバがページの不在を明言した(HTTP 404/410)。リンク切れ・捏造の signal
      "unreachable" ネットワーク層の失敗(DNS 解決不能・接続不能・タイムアウト等)
      "blocked"     サーバは応答したが機械での死活確認を拒んだ/確定できない
                    (HTTP 403 の WAF・bot 遮断、401 認証要求、429 レート制限、5xx 等)
      "skipped"     叩かなかった(ok=True)。素の取得に 429 を返すサイト(pipelib.BROWSER_ONLY_HOSTS)

    ページの不在を明言する 404/410 だけを "dead"(発行を止める error)とし、それ以外の
    HTTP 応答は "blocked" として警告に格下げする。403 等はサーバがアクセスを拒んだだけで
    ページが死んでいる/URL が捏造された証拠ではない(amiami 等の実在ページが WAF で
    ブラウザ以外を弾く)。x.com のようなログイン必須ホスト(URL_CHECK_SKIP_HOSTS)を
    機械確認から外しているのと同じ理由で、機械で死活を確かめられないだけである。
    一過性の回線事故(unreachable)も同様に警告どまり。実物を開いて内容が記事と一致するかは
    校閲(ブロック項目2)が確かめ、捏造 URL の検査は collect の verify と candidates 系譜検査も
    担っており、ここが最後の砦ではない。
    """
    # 素の取得に 429 を返すサイト(browser_only)は叩かない。1件に3回まで取り直すので、ここが 429 を招く(2026-10-26 編集長
    # 「429を出すようなアクセスはするな」)。出典は執筆・校閲が fetch_page.py の描画で読んでいる。生きている扱いで通す(x.com を外すのと同じ)
    if browser_only(url):
        return True, "描画でしか読まないサイト(機械の死活確認をしない)", "skipped"
    req = urllib.request.Request(url, headers={"User-Agent": URL_UA})
    last = (False, "unreachable", "unreachable")
    for attempt in (1, 2, 3):
        if attempt > 1:
            time.sleep(5 * (attempt - 1))  # 5秒 → 10秒
        try:
            with urllib.request.urlopen(req, timeout=URL_TIMEOUT) as res:
                return res.status < 400, f"HTTP {res.status}", "alive"
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return False, f"HTTP {e.code}", "dead"   # 不在の明言は待っても変わらない。やり直さない(当番の保管 58a4884df9)
            last = (False, f"HTTP {e.code}", "blocked")    # 403 等は間欠的なことがあるので、やり直す
        except Exception as e:  # DNS・接続・タイムアウト等のネットワーク層
            last = (False, str(e), "unreachable")
    return last


# ---- メイン -------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=None, help="append-only/変更検出の基準コミット")
    ap.add_argument("--full", action="store_true", help="全記事の URL 生存確認")
    ap.add_argument("--no-net", action="store_true", help="URL 生存確認をスキップ")
    args = ap.parse_args()
    import os
    base = args.base or os.environ.get("BASE_SHA") or None
    if base and set(base) == {"0"}:  # push イベントの新規ブランチ等(ゼロSHA)
        base = None

    rep = Report()
    article_schema = load_schema("article.schema.json")
    edition_schema = load_schema("edition.schema.json")
    editorial_schema = load_schema("editorial.schema.json")
    candidates_schema = load_schema("candidates.schema.json")
    idols = json.loads(IDOLS.read_text(encoding="utf-8")) if IDOLS.exists() else []
    idol_by_name = {i["name"]: i for i in idols}
    if not idols:
        rep.warn(IDOLS, "名鑑 idols.json が空または未生成(scripts/build_idols.py)")

    # -- 変更ファイルの特定(URL 検査・append-only の対象) --
    changed = set()
    if base:
        # base とワーキングツリーを比較(CI では HEAD=ワーキングツリー。ローカルの未コミット変更も拾う)
        r = git("diff", "--name-status", "--no-renames", base)
        if r.returncode != 0:
            rep.error("-", f"git diff 失敗: {r.stderr.strip()}")
            diff_entries = []
        else:
            diff_entries = [l.split("\t") for l in r.stdout.splitlines() if l.strip()]
            changed = {e[1] for e in diff_entries}
    else:
        diff_entries = []
        # 基準が無い場合は未コミット/未追跡ファイルを「変更」とみなす
        r = git("status", "--porcelain", "-uall")
        for line in r.stdout.splitlines():
            changed.add(line[3:].strip())
        rep.notice("--base/BASE_SHA 未指定: append-only 検査はスキップ")

    # -- 記事 --
    posts = {}  # slug -> (path, fm, body)
    by_edition = {}  # date str -> [fm]
    for path in sorted(POSTS.glob("*.md")):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})-([a-z0-9][a-z0-9-]*)\.md$", path.name)
        if not m:
            rep.error(path, "ファイル名が YYYY-MM-DD-<slug>.md 形式でない")
            continue
        fdate, fslug = m.group(1), m.group(2)
        fm, body = parse_frontmatter(path)
        if fm is None:
            rep.error(path, "frontmatter を解釈できない")
            continue
        if not schema_check(rep, path, article_schema, fm):
            continue
        if fm["slug"] != fslug:
            rep.error(path, f"slug '{fm['slug']}' がファイル名 '{fslug}' と不一致")
        if fm["edition"] != fdate:
            rep.error(path, f"edition '{fm['edition']}' がファイル名日付 '{fdate}' と不一致")
        pkey = f"{fm['edition']}/{fm['slug']}"  # URL は日付込みのため一意性は号内のみ要求
        if pkey in posts:
            rep.error(path, f"slug '{fm['slug']}' が同一号内で重複({posts[pkey][0].name})")
        posts[pkey] = (path, fm, body)
        by_edition.setdefault(fm["edition"], []).append(fm)

        if len(fm["title"]) > TITLE_MAX:
            rep.warn(path, f"見出しが{len(fm['title'])}字(上限目安{TITLE_MAX}字)")
        check_lede(rep, path, fm)
        if fm["corrected"] != bool(fm["corrections"]):
            rep.error(path, "corrected と corrections の有無が矛盾")
        if not body.strip():
            rep.error(path, "本文が空")
        else:
            # 分量基準: 中見出し行を除いた本文の非空白文字数
            prose = re.sub(r"^#{1,6} .*$", "", body, flags=re.MULTILINE)
            # 段落末の根拠 id コメント(<!-- F1 N2 -->。renderlib が付ける)は字数に入れない
            prose = re.sub(r"<!--\s*(?:[FN]\d+\s*)+-->", "", prose)
            # 末尾の断り書き(公式ポータルのメンテナンス。コードが付ける)も入れない(枠は書き手の本文で決める。compose.body_length と同じ)
            prose = strip_notice(prose)
            body_len = len(re.sub(r"\s", "", prose))
            # 枠と長さの整合は、**その規則で組まれた号だけ**に適用する。
            # それ以前は字数を先に決めて書かせていたので、いまの範囲には収まらない。
            #
            # 以前はこれを「変更されたファイルか」で代用していたが、それだと
            # 出典種別の付け直しのように**過去記事を正当に触ったとき**に、
            # 当時存在しなかった基準で古い号を叱り出す(実測: 19件が一斉に出て
            # 発行を止めかけた)。基準の適用範囲は号の日付で決める。
            if fm["edition"] >= BODY_RANGE_FROM:
                lo, hi = BODY_RANGE[fm["rank"]]
                if not (lo <= body_len <= hi):
                    rep.error(path, f"本文{body_len}字と枠 {fm['rank']} が不一致"
                                    f"({fm['rank']} は {lo}〜{hi}字。枠は compose.assign_ranks が"
                                    f"書き上がりから決める)")
        for h in re.finditer(r"^(#{1,6}) ", body, re.MULTILINE):
            if len(h.group(1)) != 2:
                rep.warn(path, f"本文の中見出しは h2(##)のみ(h{len(h.group(1))} を検出)")
        edate = datetime.date.fromisoformat(fm["edition"])
        for where, text in (("title", fm["title"]), ("lede", fm["lede"]), ("本文", body)):
            check_tense(rep, path, text, edate, where)
            check_before_issue(rep, path, text, edate, where)
            check_countdown(rep, path, fm["edition"], text, where)
        # 本文は Markdown として解釈されるが、見出しとリードは文字のまま出る
        check_plain_text(rep, path, "title", fm["title"])
        check_plain_text(rep, path, "lede", fm["lede"])
        for s in fm.get("sources") or []:
            check_plain_text(rep, path, "出典の label", s.get("label"))
        # 鮮度検査(編集規程12): 号日付より大きく過去の event_date は「終了済み・過年度の
        # 話題の新報扱い」の徴候(第0号期に2025年の話題を2本発行した事故に由来)。
        # 継続中キャンペーンの開始日を event_date に持つ正当な記事が既存最大21日過去のため、
        # 警告 >21日・エラー >30日とする
        if fm.get("event_date"):
            try:
                behind = (edate - datetime.date.fromisoformat(str(fm["event_date"]))).days
            except ValueError:
                behind = None
            if behind is not None and behind > 30:
                rep.error(path, f"event_date {fm['event_date']} が号日付より{behind}日過去"
                                "(終了済み・過年度の話題は記事化しない。編集規程12)")
            elif behind is not None and behind > 21:
                rep.warn(path, f"event_date {fm['event_date']} が号日付より{behind}日過去"
                               "(過去の話題の新報扱いでないか確認。編集規程12)")

    # -- 社説 --
    editorials = {}
    for path in sorted(EDITORIALS.glob("*.md")):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\.md$", path.name)
        if not m:
            rep.error(path, "ファイル名が YYYY-MM-DD.md 形式でない")
            continue
        fm, body = parse_frontmatter(path)
        if fm is None:
            rep.error(path, "frontmatter を解釈できない")
            continue
        if not schema_check(rep, path, editorial_schema, fm):
            continue
        if fm["edition"] != m.group(1):
            rep.error(path, f"edition '{fm['edition']}' がファイル名日付と不一致")
        if not body.strip():
            rep.error(path, "社説本文が空")
        if len(fm["excerpt"]) > EXCERPT_MAX:
            rep.warn(path, f"社説抜粋が{len(fm['excerpt'])}字(目安{EXCERPT_MAX}字)")
        if fm["corrected"] != bool(fm["corrections"]):
            rep.error(path, "corrected と corrections の有無が矛盾")
        check_tense(rep, path, fm["title"] + "。" + fm["excerpt"] + "。" + body,
                    datetime.date.fromisoformat(m.group(1)), "社説")
        editorials[m.group(1)] = fm

    # -- 号スナップショット --
    editions = {}
    for path in sorted(EDITIONS.glob("*.md")):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\.md$", path.name)
        if not m:
            rep.error(path, "ファイル名が YYYY-MM-DD.md 形式でない")
            continue
        fm, body = parse_frontmatter(path)
        if fm is None:
            rep.error(path, "frontmatter を解釈できない")
            continue
        if not schema_check(rep, path, edition_schema, fm):
            continue
        date_s = m.group(1)
        if fm["date"] != date_s:
            rep.error(path, f"date '{fm['date']}' がファイル名日付と不一致")
        editions[date_s] = (path, fm)
        edate = datetime.date.fromisoformat(date_s)

        if fm["weekday"] != WEEKDAYS[edate.weekday()]:
            rep.error(path, f"weekday '{fm['weekday']}' が実際の曜日 '{WEEKDAYS[edate.weekday()]}' と不一致")
        if fm["number"] >= 1 and fm["issued_at"] != date_s + ISSUE_TIME:
            rep.warn(path, f"issued_at が定時 {date_s}{ISSUE_TIME} でない")

        # 機械算出フィールドの照合
        arts = by_edition.get(date_s, [])
        if fm["article_count"] != len(arts):
            rep.error(path, f"article_count {fm['article_count']} ≠ 実記事数 {len(arts)}")
        n_news = sum(1 for a in arts if a["rank"] not in ("roundup", "culture"))
        if fm["number"] >= 1 and n_news < ARTICLE_MIN:
            rep.warn(path, f"記事本数が{n_news}本(下限{ARTICLE_MIN}本。roundup/culture は不算入。発行は可・Discord 通知対象)")
        pages = len({a["brand"] for a in arts})
        if fm["pages"] != pages:
            rep.error(path, f"pages {fm['pages']} ≠ ブランド異なり数 {pages}")
        corrected = sum(1 for a in arts if a["corrected"])
        if fm["corrected_count"] != corrected:
            rep.error(path, f"corrected_count {fm['corrected_count']} ≠ corrected 記事数 {corrected}")

        # lead
        leads = [a for a in arts if a["rank"] == "lead"]
        if len(leads) != 1:
            rep.error(path, f"rank: lead の記事が{len(leads)}本(号内1本であること)")
        elif fm["lead_slug"] != leads[0]["slug"]:
            rep.error(path, f"lead_slug '{fm['lead_slug']}' が lead 記事 '{leads[0]['slug']}' と不一致")

        # roundup(編集規程13の例外)はブランドあたり号内1本まで
        rup = collections.Counter(a["brand"] for a in arts if a["rank"] == "roundup")
        for b, n in rup.items():
            if n > 1:
                rep.error(path, f"rank: roundup の記事が {b} 面に{n}本(ブランドあたり号内1本であること)")


        # ダイジェスト
        slugs_in_edition = {a["slug"] for a in arts}
        labels = [g["label"] for g in fm["digest"]]
        if labels != DIGEST_LABELS:
            rep.error(path, f"digest の群構成 {labels} が {DIGEST_LABELS} でない")
        total_rows = 0
        for g in fm["digest"]:
            total_rows += len(g["rows"])
            if len(g["rows"]) > DIGEST_MAX_ROWS_PER_GROUP:
                rep.error(path, f"digest 群「{g['label']}」が{len(g['rows'])}行(SP 1画面制約: 群{DIGEST_MAX_ROWS_PER_GROUP}行まで)")
            for r_ in g["rows"]:
                if r_.get("slug") and r_["slug"] not in slugs_in_edition:
                    rep.error(path, f"digest 行「{r_['t']}」の slug '{r_['slug']}' が同号の記事に存在しない")
                check_plain_text(rep, path, f"digest「{g['label']}」の見出し", r_.get("t"))
                check_plain_text(rep, path, f"digest「{g['label']}」の説明", r_.get("d"))
                check_tense(rep, path, f"{r_['t']}。{r_.get('d', '')}", edate, f"digest「{g['label']}」")
        if total_rows > DIGEST_MAX_TOTAL_ROWS:
            rep.error(path, f"digest 全体が{total_rows}行(SP 1画面制約: 全体{DIGEST_MAX_TOTAL_ROWS}行まで)")

        # ランキング(スコア算出一致の検査は compose スクリプト実装後に追加 = Step 4)
        names = [r_["name"] for r_ in fm["ranking"]]
        if len(set(names)) != len(names):
            rep.error(path, "ranking にアイドル名の重複")
        for i, r_ in enumerate(fm["ranking"]):
            if r_["n"] != i + 1:
                rep.error(path, f"ranking {i + 1}位の n が {r_['n']}")
            idol = idol_by_name.get(r_["name"])
            if idol is None:
                rep.error(path, f"ranking「{r_['name']}」が名鑑に存在しない")
            elif idol["brand"] != r_["brand"]:
                rep.error(path, f"ranking「{r_['name']}」の brand '{r_['brand']}' が名鑑 '{idol['brand']}' と不一致")

        # 誕生日(名鑑から機械算出)
        mmdd = f"{edate.month:02d}-{edate.day:02d}"
        expected = {(i["name"], i["brand"]) for i in idols if i["birthday"] == mmdd}
        actual = {(b["name"], b["brand"]) for b in fm["birthdays"]}
        if expected != actual:
            rep.error(path, f"birthdays が名鑑と不一致(名鑑: {sorted(n for n, _ in expected)})")

        # 社説は EDITORIAL_UNTIL 号まで。それより後の号には求めない(pipelib を参照)
        if has_editorial(date_s) and date_s not in editorials:
            rep.error(path, "同日の社説(docs/_editorials/)が存在しない")
        elif not has_editorial(date_s) and date_s in editorials:
            rep.error(path, f"社説は {EDITORIAL_UNTIL} 号で終了しているのに docs/_editorials/{date_s}.md がある")

    # -- 記事側から号への整合 --
    for _k, (path, fm, _) in posts.items():
        if fm["edition"] not in editions:
            rep.error(path, f"号スナップショット docs/_editions/{fm['edition']}.md が存在しない")

    # -- 号数の連番と delta の前号整合 --
    dated = sorted(editions.items())  # date 順
    numbered = [(d, fm) for d, (p, fm) in dated if fm["number"] >= 1]
    seen_no = {}
    for d, (p, fm) in dated:
        if fm["number"] >= 1 and fm["number"] in seen_no:
            rep.error(p, f"号数 {fm['number']} が重複({seen_no[fm['number']]})")
        seen_no.setdefault(fm["number"], d) if fm["number"] >= 1 else None
    for i, (d, fm) in enumerate(numbered):
        if fm["number"] != i + 1:
            rep.error(editions[d][0], f"号数が連番でない: {d} は {i + 1} 号であるべきところ {fm['number']} 号")
    for i, (d, (p, fm)) in enumerate(dated):
        prev_rank = dated[i - 1][1][1]["ranking"] if i > 0 else None
        prev_pos = {r_["name"]: r_["n"] for r_ in prev_rank} if prev_rank else {}
        for r_ in fm["ranking"]:
            if r_["name"] not in prev_pos:
                if r_["delta"] != "new":
                    rep.error(p, f"ranking「{r_['name']}」は前号圏外なので delta は new(現: {r_['delta']})")
            else:
                want = ("up" if r_["n"] < prev_pos[r_["name"]]
                        else "down" if r_["n"] > prev_pos[r_["name"]] else "stay")
                if r_["delta"] != want:
                    rep.error(p, f"ranking「{r_['name']}」の delta は前号比 {want}(現: {r_['delta']})")

    # -- candidates スキーマ+出典照合(突合は記事の発行日±1日の窓のみ参照) --
    candidate_urls_by_day = {}
    candidate_items_by_day = {}
    candidate_files = sorted(CANDIDATES.glob("*.json"))
    for path in candidate_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        schema_check(rep, path, candidates_schema, data)
        candidate_urls_by_day[path.stem] = {c.get("url", "") for c in data}
        candidate_items_by_day[path.stem] = {c["id"]: c for c in data if c.get("id")}
    # 続報予約(素材スナップショット)は発行日の素材として candidates と同格に扱う
    scheduled_schema = load_schema("scheduled.schema.json")
    for path in sorted((ROOT / "stock" / "scheduled").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        schema_check(rep, path, scheduled_schema, data)
        day = path.stem
        candidate_urls_by_day.setdefault(day, set()).update(s.get("url", "") for s in data)
        candidate_items_by_day.setdefault(day, {}).update({s["id"]: s for s in data if s.get("id")})

    # 出典種別の照合は**常に全記事**を見る。ネットを使わないので安い。
    #
    # 以前は「記事の type == 候補の source_type」「記事の src == 出典の最弱種別」と、
    # ラベル同士を突き合わせていた。収集役が攻略サイトを「公式」と申告すれば
    # 候補も記事も最弱も「公式」で揃うため、**過大表示を1件も防げない検査が
    # 「過大表示防止」と名乗っていた**(実測 26件・18記事が素通り)。
    # 照合の相手を source_types.yml へ移した。
    #
    # 変更ファイルだけを見ると、`source_types.yml` の判定を直したときに
    # 既存記事が再検査されず、過大表示が残ったまま通る(監査指摘)。
    # 判定表は全記事に一斉に効くものなので、対象を変更差分で絞ってはいけない。
    for _k, (path, fm, _) in sorted(posts.items()):
        check_source_types(rep, path, fm)

    net_targets = [
        (path, fm) for _k, (path, fm, _) in posts.items()
        if args.full or str(path.relative_to(ROOT)) in changed
    ]
    # 2026-07-14 号から candidates は号日付キー(1号=1ファイル)。それ以前は収集日キーで
    # 1つの号の素材が2ファイルに割れていたため、旧号の検査のみ前日窓を残す
    EDITION_KEYED_FROM = "2026-07-14"
    for path, fm in net_targets:
        ed_day = datetime.date.fromisoformat(fm["edition"])
        if fm["edition"] >= EDITION_KEYED_FROM:
            window = {fm["edition"]}
        else:
            window = {fm["edition"], (ed_day - datetime.timedelta(days=1)).isoformat()}
        allowed = set()
        for day in window:
            allowed |= candidate_urls_by_day.get(day, set())
        # 系譜(candidates 由来か)は**警告**にとどめる。
        # この検査は URL 捏造の代理指標にすぎず、執筆が出典を読みに行けるようになった今
        # (scripts/fetch_page.py)、自力で見つけた正しい公式ページも弾いてしまう
        # (2026-08-28号でツアマス公式の実在ページを系譜外として落とし、発行が止まった)。
        # 捏造の判定は「URL が生きているか」(この下の生存確認・エラー)と
        # 「開いて内容が記事と一致するか」(校閲のブロック項目2)が担う。
        # 実物を開いて確かめられるのは校閲だけであり、そこが判断すべき検査である。
        if allowed:
            for s in fm["sources"]:
                if s["url"] not in allowed:
                    rep.warn(path, f"出典 URL が candidates に無い(執筆が追加した出典。"
                                   f"校閲が内容を照合すること): {s['url']}")

        # 系譜検査: candidate_ids がある記事は、出典 URL がその候補群の URL に限定される
        if fm.get("candidate_ids"):
            window_items = {}
            for day in window:
                window_items.update(candidate_items_by_day.get(day, {}))
            own_urls = set()
            for cid in fm["candidate_ids"]:
                item = window_items.get(cid)
                if item is None:
                    rep.error(path, f"candidate_ids の {cid} が発行日前後の candidates に存在しない")
                else:
                    own_urls.add(item.get("url", ""))
            if own_urls:
                for s in fm["sources"]:
                    if s["url"] not in own_urls:
                        rep.warn(path, f"出典 URL が candidate_ids の候補群に無い(系譜外。"
                                       f"校閲が内容を照合すること): {s['url']}")
        if not args.no_net:
            for s in fm["sources"]:
                host = urllib.parse.urlparse(s["url"]).hostname or ""
                if host in URL_CHECK_SKIP_HOSTS:
                    continue
                ok, detail, verdict = url_alive(s["url"])
                if not ok:
                    if verdict == "dead":
                        rep.error(path, f"出典 URL 生存確認に失敗({detail}): {s['url']}")
                    elif verdict == "blocked":
                        rep.warn(path, f"出典 URL の死活を機械確認できない(アクセス拒否・レート制限等: "
                                       f"{detail})。死活未確認のまま通過: {s['url']}")
                    else:  # unreachable(ネットワーク層)
                        rep.warn(path, f"出典 URL に到達できない(ネットワーク層の失敗: {detail})。"
                                       f"死活未確認のまま通過: {s['url']}")
    if not candidate_files and net_targets:
        rep.notice("candidates が空のため出典照合(candidates 突合)はスキップ(collect 稼働後に有効化)")

    # -- 取り下げの記録の形式(基準の有無に関係なく検める。監査指摘 r93) --
    rows, errs = load_withdrawn()
    for e in errs:
        rep.error(WITHDRAWN, f"取り下げの記録: {e}")
    la_rows, la_errs = load_late_added()
    for e in la_errs:
        rep.error(LATE_ADDED, f"追加掲載の記録: {e}")
    rv_rows, rv_errs = load_revoked_updates()
    for e in rv_errs:
        rep.error(REVOKED_UPDATES, f"その後の動きの取り消しの記録: {e}")

    # -- append-only(基準コミットとの diff) --
    if base:
        watched = ("docs/_posts/", "docs/_editions/", "docs/_editorials/")
        # 試験発行(number: 0)の号は検証用のため append-only 検査の対象外(REQUIREMENTS 2.1)
        test_dates = {d for d, (_p, efm) in editions.items() if efm.get("number") == 0}
        # 取り下げ(withdrawn.yml に記録のある記事)だけは削除を通し、その号の記事数・面数の更新も通す
        withdrawn = {r["post"] for r in rows if not errs}      # 形式に誤りがあれば、どの削除も通さない
        deleted_now = {Path(e[1]).stem for e in diff_entries if e[0] == "D" and e[1].startswith("docs/_posts/")}
        # 号の機械算出値の更新を通すのは、**この差分で**記録のある記事を消した号だけ(記録を恒久的な許可証にしない。監査指摘 r91)
        withdrawn_dates = {k[:10] for k in deleted_now & withdrawn}
        for k in withdrawn:
            if (POSTS / f"{k}.md").exists():
                rep.error(POSTS / f"{k}.md", "withdrawn.yml で取り下げた記事が残っている")
        r_old = git("show", f"{base}:withdrawn.yml")
        old_rows = load_withdrawn(r_old.stdout)[0] if r_old.returncode == 0 else []
        for e in withdrawal_record_errors(old_rows, rows, deleted_now):
            rep.error(WITHDRAWN, e)
        # 追加掲載(late_additions.yml): この差分で記録を足し、記事も足した号だけ、記事数・面数の更新を通す
        added_now = {Path(e[1]).stem for e in diff_entries if e[0] == "A" and e[1].startswith("docs/_posts/")}
        r_la_old = git("show", f"{base}:late_additions.yml")
        la_old_rows = load_late_added(r_la_old.stdout)[0] if r_la_old.returncode == 0 else []
        for e in late_added_record_errors(la_old_rows, la_rows, added_now):
            rep.error(LATE_ADDED, e)
        late_added_dates = set() if la_errs else {
            r["post"][:10] for r in la_rows[len(la_old_rows):] if isinstance(r, dict) and r.get("post") in added_now}
        # 書き直し(rewrites.yml): この差分で記録を足した記事だけ、訂正の注記なしの書き直しを通す
        rw_rows, rw_errs = load_rewrites()
        for e in rw_errs:
            rep.error(REWRITES, e)
        r_rw_old = git("show", f"{base}:rewrites.yml")
        rw_old_rows = load_rewrites(r_rw_old.stdout)[0] if r_rw_old.returncode == 0 else []
        modified_now = {Path(e[1]).stem for e in diff_entries if e[0] == "M" and e[1].startswith("docs/_posts/")}
        for e in rewrite_record_errors(rw_old_rows, rw_rows, modified_now):
            rep.error(REWRITES, e)
        rewritten_now = set() if rw_errs else {r["post"] for r in rw_rows[len(rw_old_rows):] if isinstance(r, dict)}
        # その後の動きの取り消し(revoked_updates.yml): 記録のある (記事, at) の更新だけ、外すのを通す。形式に誤りがあれば、どれも通さない
        revoked: dict[str, set[str]] = collections.defaultdict(set)
        for r in ([] if rv_errs else rv_rows):
            revoked[r["post"]].add(r["at"])
        # この差分で実際に外した (記事, at)。試験発行の号の記事も数える(記録の照合は号を問わない)
        removed_now: set[tuple[str, str]] = set()
        ats = lambda fm: {str(u.get("at")) for u in (fm or {}).get("updates") or [] if isinstance(u, dict)}
        for e in diff_entries:
            if e[0] != "M" or not e[1].startswith("docs/_posts/"):
                continue
            r_b = git("show", f"{base}:{e[1]}")
            m_b = re.match(r"\A---\s*\n(.*?)\n---", r_b.stdout, re.DOTALL) if r_b.returncode == 0 else None
            try:
                old_fm = _norm(yaml.safe_load(m_b.group(1))) if m_b else {}
            except yaml.YAMLError:
                continue
            removed_now |= {(Path(e[1]).stem, a) for a in ats(old_fm) - ats(parse_frontmatter(ROOT / e[1])[0])}
        # 号ごとの「この差分で取り下げた記事の slug」と、一面を取り下げた号で立て直した記事の slug
        gone_by_date: dict[str, set[str]] = collections.defaultdict(set)
        for k in deleted_now & withdrawn:
            gone_by_date[k[:10]].add(k[11:])
        promoted: dict[str, str] = {}
        for d, gone in gone_by_date.items():
            r_ed = git("show", f"{base}:docs/_editions/{d}.md")
            m_ed = re.match(r"\A---\s*\n(.*?)\n---", r_ed.stdout, re.DOTALL) if r_ed.returncode == 0 else None
            old_lead = (yaml.safe_load(m_ed.group(1)) or {}).get("lead_slug") if m_ed else None
            if old_lead in gone and d in editions:
                promoted[d] = editions[d][1].get("lead_slug")
        for entry in diff_entries:
            status, p = entry[0], entry[1]
            if not p.startswith(watched):
                continue
            dm = re.search(r"(\d{4}-\d{2}-\d{2})", p)
            if dm and dm.group(1) in test_dates:
                continue
            if status == "D" and p.startswith("docs/_posts/") and Path(p).stem in withdrawn:
                continue
            if status == "D":
                rep.error(ROOT / p, "append-only 違反: 紙面ファイルの削除は禁止"
                          "(取り下げるなら withdrawn.yml に post・at・by・reason を記録する)")
            elif status == "M":
                r = git("show", f"{base}:{p}")
                if r.returncode != 0:
                    rep.error(ROOT / p, f"基準版の取得に失敗: {r.stderr.strip()}")
                    continue
                m = re.match(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", r.stdout, re.DOTALL)
                old = _norm(yaml.safe_load(m.group(1))) if m else {}
                new_fm, _ = parse_frontmatter(ROOT / p)
                if new_fm is None:
                    continue
                if p.startswith("docs/_editions/"):
                    diff_keys = {k for k in set(old) | set(new_fm) if old.get(k) != new_fm.get(k)}
                    if dm and dm.group(1) in withdrawn_dates:
                        # 取り下げに伴う変更(記事数・面数・目次の行・一面)。値は上の照合(実記事数・lead 記事との一致)で確かめている
                        why = edition_withdrawal_ok(old, new_fm, r.stdout, (ROOT / p).read_text(encoding="utf-8"),
                                                    gone_by_date[dm.group(1)])
                        if why:
                            rep.error(ROOT / p, f"append-only 違反: {why}")
                        continue
                    if dm and dm.group(1) in late_added_dates:
                        why = edition_late_addition_ok(old, new_fm, r.stdout, (ROOT / p).read_text(encoding="utf-8"))
                        if why:
                            rep.error(ROOT / p, f"append-only 違反: {why}")
                        continue
                    if diff_keys - {"corrected_count"}:
                        rep.error(ROOT / p, f"append-only 違反: 過去号の変更は corrected_count 加算のみ許可(変更: {sorted(diff_keys)})")
                    elif new_fm.get("corrected_count", 0) <= old.get("corrected_count", 0):
                        rep.error(ROOT / p, "append-only 違反: corrected_count が加算されていない")
                else:  # 記事・社説: 訂正(corrections 追記)を伴う変更のみ許可
                    # 例外: この差分で書き直しの記録(rewrites.yml。認めた範囲のもの)を足した記事。変えてよいのは本文と内容の欄だけ
                    if p.startswith("docs/_posts/") and Path(p).stem in rewritten_now:
                        for e in rewrite_change_errors(old, new_fm):
                            rep.error(ROOT / p, e)
                        continue
                    # 例外: 一面を取り下げた号で、残りの記事1本を一面へ立て直す(rank だけ lead に。本文は同じ)
                    if (p.startswith("docs/_posts/") and dm and promoted.get(dm.group(1))
                            and Path(p).stem == f"{dm.group(1)}-{promoted[dm.group(1)]}"
                            and promotion_ok(old, new_fm, m.group(2) if m else "", parse_frontmatter(ROOT / p)[1] or "")):
                        continue
                    # 例外: 出典の**種別だけ**の付け直し(src と sources[].type)。種別は判定表から機械で
                    # 決まる派生値で、記事の中身ではない(「この表が知っている出典に未確認を残さない」)。
                    # url・label・本文が同じで type だけ違うなら、訂正ボックス無しで通す
                    diff_keys = {k for k in set(old) | set(new_fm) if old.get(k) != new_fm.get(k)}
                    if diff_keys and diff_keys <= {"src", "sources"}:
                        o_s, n_s = old.get("sources") or [], new_fm.get("sources") or []
                        old_body = (m.group(2) if m else "")
                        _, new_body = parse_frontmatter(ROOT / p)
                        # 本文が1バイトも変わっていない・出典は type 以外の全項目が同じ、のときだけ(監査指摘:
                        # 種別の付け直しに紛れて本文を書き換える抜け道を塞ぐ)
                        if (old_body or "").strip() == (new_body or "").strip() and len(o_s) == len(n_s) and all(
                                isinstance(a, dict) and isinstance(b, dict)
                                and {k: v for k, v in a.items() if k != "type"} == {k: v for k, v in b.items() if k != "type"}
                                for a, b in zip(o_s, n_s)):
                            continue
                    # 例外: その後の動き(updates)だけの変更。取り消しの記録に載った更新を外すことだけを通す(追記は止めた。
                    # 訂正欄・corrected_count は使わない)
                    if p.startswith("docs/_posts/") and diff_keys == {"updates"}:
                        # 本文は区切りの行だけを外して比べる(frontmatter の読み方は本文の先頭の空白まで外し、字下げの変化が届かない。
                        # Sol 監査 b6)
                        raw_body = lambda t: (lambda mm: t[mm.end():] if mm else t)(re.match(r"\A---\n.*?\n---\n", t, re.S))
                        for e in update_change_errors(old, new_fm, raw_body(r.stdout), raw_body((ROOT / p).read_text(encoding="utf-8")),
                                                      revoked.get(Path(p).stem, set())):
                            rep.error(ROOT / p, e)
                        continue
                    for e in correction_change_errors(old, new_fm):
                        rep.error(ROOT / p, e)
        r_rv_old = git("show", f"{base}:revoked_updates.yml")
        rv_old_rows = load_revoked_updates(r_rv_old.stdout)[0] if r_rv_old.returncode == 0 else []
        for e in revoked_record_errors(rv_old_rows, rv_rows, removed_now):
            rep.error(REVOKED_UPDATES, e)

    print(f"\nlint: {rep.errors} errors, {rep.warnings} warnings "
          f"(posts={len(posts)}, editions={len(editions)}, editorials={len(editorials)})")
    return 1 if rep.errors else 0


if __name__ == "__main__":
    sys.exit(main())
