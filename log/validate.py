#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ログCSV検証スクリプト（P0-1）。log/ で python3 validate.py を実行。標準ライブラリのみ。

チェック内容（log/README.md の記録原則を機械化）:
  スキーマ / 数値ゲート / 印の頭数(R15) / 積み上げ検算 / 点数×単価(R16)
  ＋ 宣言と実装の突合（帯域・配分タグ ↔ bets、計画総額 ↔ 実購入、as_of ↔ 確定馬場）
  ＋ 印と買い目の整合（消し馬の採用 / 印を付けた馬の不在 / 消し記号の表記ゆれ）
  ＋ 係数・加算層の分解記録（coef_breakdown の積 ↔ composite_coef、
     additive_breakdown の和 ↔ additive_total。A-1・2026-08-03導入）
  ＋ rule_fires の capture 語彙と rules_master の direction 整合（A-2・同日導入）
  [ERROR] = ゲートFAIL級。予想・買い目を確定してはいけない状態
  [WARN]  = 記録不備。次の追記時に直す
終了コード: ERRORが1件でもあれば 1、なければ 0
"""
import csv
import os
import re
import sys
from collections import defaultdict

# Windows既定コンソール(cp932)では罫線・✕等でUnicodeEncodeErrorを起こし途中で落ちるため強制UTF-8
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = os.path.dirname(os.path.abspath(__file__))

# README記載のバックフィル3レース（数値欠損を例外として容認・集計参考外）
EXEMPT_RACES = {"2026_sakitama_hai", "2026_hakodate_kinen", "2026_radio_nikkei"}

# 予算ガード（log/README.md 記録の原則9）。制定日より前のレースは対象外
# 2026-07-27〜：1レース3,000円。2026-11-12〜（システム v3）：週9,000円（月曜〜日曜）＋1レース6,000円
RACE_BUDGET_CAP = 3000
BUDGET_GUARD_FROM = "2026-07-27"
V3_FROM = "2026-11-12"
WEEK_BUDGET_CAP_V3 = 9000
RACE_BUDGET_CAP_V3 = 6000
WEIGHT_TYPES = ("ハンデ", "別定", "定量", "馬齢")

# 分解記録スキーマ（A-1）と capture 語彙（A-2）の適用開始日。
# 制定日より前のレースは対象外＝遡及入力を強制しない（強制すると再構成＝捏造になる）
SCHEMA_V2_FROM = "2026-08-03"

# 適性タグ（A-3）の適用開始日。`5走距離帯=` は 2026-08-09 に記録原則として導入されたが
# 「運用で担保する」としていた結果、以降3レース（CBC賞・中京記念・札幌記念）すべてで
# 記入されず 187行中0件だった。log/README.md「チェックの置き場所の原則」に従い
# 機械判定できるものを validate.py へ移す（札幌記念2026の #設計 で決定）。
# 遡及は強制しない＝制定日より前のレースは対象外
SCHEMA_V3_FROM = "2026-08-17"
APTITUDE_TAGS = ("5走距離帯=", "父=", "母父=")

# `5走距離帯=` の要素書式（2026-08-17拡張・中京記念2026の #設計）。
#   距離:馬場:着順:格   例) 1600:稍重:6着:G3
# 拡張の理由：準備工程（`脚質認定ルール.md` §1）は近5走の「距離・コース・馬場」を
# 取得する規定だが、同 §6 の出力書式が 4角相対位置しか書き出さないため、
# 距離と馬場が変換の途中で捨てられ予想工程に届いていなかった。
# 中京記念2026の2着⑤ミニトランザット（良[4-0-2-2]/稍重[0-0-0-3]・前走は稍重での6着）を
# 良馬場のレースで base62＝16頭中9位に置いた失点がこれで説明できる。
# 格を併記するのは R25（base70未満＋1年内に重賞4着以内 → 5走精査を必須）の
# **発火対象を機械抽出できるようにするため**。R25 は現行ルールで条文は変更しない
# （「チェックの置き場所の原則」に沿った既存ルールの機械化）。
# 拡張時点で本タグの使用実績は 0行・SCHEMA_V3_FROM 以降のレースも 0件のため移行は発生しない。
RUN5_FIELDS = 4
R25_GRADES = ("G1", "G2", "G3")
R25_AUDITED_TAG = "R25精査="  # 発火対象に対する精査記録のマーカー

# 過去走の単勝1倍台タグ（A-5・仮説32・2026-09-15）。記録専用で、振り返りV6に
# tools/tag_odds1x.py が機械的に付ける（予想工程には出さない＝ブラインド評価）。
# 手で転記する運用にすると 5走距離帯= と同じく記入されない（187行中0件）ため、
# 結果確定済みのレースでタグの欠落・書式崩れを WARN で拾う。起点のセントライト記念2026から適用
ODDS1X_FROM = "2026-09-13"
ODDS1X_RE = re.compile(r"1倍台=(自身\d+;先着\d+;未取得\d+;走数\d+|取得失敗)(?=\s|$)")

# --- 層2: `欠落理由=` の内容照合（2026-09-20 #設計・R40 `消し根拠=` 型へ統一） ---
# gate.py の FAIL を容認するエスケープタグは「存在するか」しか見ておらず、
# 書かれた内容が predictions.csv と整合するかは誰も照合していなかった（層1のみ）。
# オールカマー2026の振り返りで、記録を強制するゲート（R24/R32/R35/R36/R37/R42/R45。2026-10-02 に R24/R32→R49・R36/R37/R42→R48 へ統合）が
# 「記録した内容の正しさ」を保証しないことが論点になり、3層に整理した：
#   層1 存在・書式          → 機械検証可能（従来ここだけ）
#   層2 事実整合            → 機械検証可能（本ブロックで実装）
#   層3 判断（cat）の妥当性 → 機械検証**不能**。cat を閉じた語彙にして
#                             analyze.py のカテゴリ別3着内率で n レース後に測る
# 遡及はしない：施行日より前の13行は自由文のまま（当時の分類の再構成＝捏造になる）。
REASON_TAG_FROM = "2026-09-21"
# cat の閉じた語彙。後ろ3つは R40 `消し根拠=` と同じ語（消しと欠落を同じ軸で集計するため）
REASON_CATS = {
    "妙味閾値未満", "紐頭数上限", "予算上限", "保全済",
    "条件不適合", "展開不適合", "構造フィルタ", "記録不備",
}
# 1項目 = `#<馬番>[-<馬番>]:cat=<語彙>:<事実タグ…>:<自由文>`、項目は `;` 区切り
REASON_ITEM_HEAD = re.compile(r"^\s*#\s*(\d{1,2})(?:\s*-\s*(\d{1,2}))?\s*:")
REASON_CAT = re.compile(r"cat\s*[=＝]\s*([^:：;；\s]+)")
# 事実タグ（任意・書いたら predictions.csv と一致すること＝ERROR）
REASON_FACTS = (
    ("妙味", re.compile(r"(?<![0-9A-Za-z])妙味\s*([0-9]+(?:\.[0-9]+)?)")),
    ("final", re.compile(r"final\s*([0-9]{1,2})\s*位")),
    ("本線", re.compile(r"本線\s*([ABCD])(?![A-Za-z])")),
)


# --- 遵守検証：判断タグの事実照合（2026-10-01 #設計・ロードマップ v2 §11-3 K1〜K3） ---
# スプリンターズS2026 で、発火22件すべて followed=1 なのに台帳の外（評価ルール10-7・
# コース補正表の係数行・R38 の距離帯定義）で適用の逸脱が2件起きていた。プロファイルは
# `当該距離帯経験=あり` と出していたのに、係数の段で未経験扱いにして 1.00 へ保留した形で、
# followed を書く行が無いので自己申告の遵守率には表れない。層2（`欠落理由=`）と同じ作りで、
# 判断を構造化タグに書かせ、その中の事実をプロファイル由来のタグと突き合わせる：
#   K1 事実タグ  base_breakdown の `機械脚質=` `距離帯経験=` `実距離経験=`（tools/tag_profile.py が付ける）
#   K2 判断タグ  races.notes `10-7=`／predictions.notes `適性行=` `減点根拠=`
#   K3 照合      (a)〜(e)。書式は log/README.md「判断タグ」節が正本
# 遡及はしない：施行日より前のレースに判断タグを後付けするのは当時の判断の再構成＝捏造になる。
COMPLIANCE_FROM = "2026-10-03"
# R54（暫定・2026-12-05 #設計・ユーザー指示）：斤量項。tools/tag_profile.py が md の `斤量=` `前走斤量=` から
# `斤量項=` を機械で決め、additive_breakdown の `斤量±X` と一致するかをここで照合する（値の正本は評価ルール第6-2項）。
# 施行日がこの日以降のレースから。設計当日の鳴尾記念2026（12/5）は予想確定後の設計なので対象外（#更新で入れるかは任意）
R54_FROM = "2026-12-06"
# §11-5 要判断1：WARN は 169 件に埋もれて確定を止められないので ERROR で始める。"WARN" にすれば全項目が WARN へ落ちる
COMPLIANCE_LEVEL = "ERROR"
# 係数層（coef_breakdown の 適性 項）を使った馬に `適性行=` を必須にするか。
# 任意にすると書かないことで (a)(b) を素通りできる（`5走距離帯=` が任意のあいだ 187行中0件だったのと同じ）
APT_ROW_REQUIRED = True
PROFILE_FACT_KEYS = ("機械脚質", "距離帯経験", "実距離経験")
# `適性行=<行名>:<事実タグ…>:<自由文>` の事実タグ（任意・書いたら K1 タグと一致すること）
APT_ROW_FACTS = (
    ("機械", re.compile(r"^機械\s*(逃げ|先行|差し|追込|未確定)$")),
    ("r", re.compile(r"^r\s*([0-9]*\.?[0-9]+|不明)$")),
    ("IQR", re.compile(r"^IQR\s*([0-9]*\.?[0-9]+|不明)$")),
    ("距離帯経験", re.compile(r"^距離帯経験\s*[=＝]?\s*(あり|なし)$")),
    ("実距離経験", re.compile(r"^実距離経験\s*[=＝]?\s*(あり|なし)$")),
)
# (b) 距離を「未経験」と書いた自由文。当該レース距離の数字に続く句だけを拾う（道悪・坂・コースの未経験は別次元）。
# 「未経験」の語だけで拾うと適合率 3/8 だった（§11-1）ので、距離の数字と `距離帯経験=あり` の両方を条件にする
UNEXP_WORDS = r"(?:未経験|出走0(?![0-9])|出走ゼロ|出走なし|実走歴なし|初出走|初距離)"
UNEXP_OTHER_SUBJECT = re.compile(r"道悪|重馬場|稍重|不良|坂|コース|競馬場|ダート|重賞|G[123]|回り|洋芝|実距離")
# `10-7=適用:<根拠>` ／ `10-7=不適用:<根拠>`（races.notes・ペーススコア≧7 で必須）
T107_RE = re.compile(r"(?<![0-9A-Za-z\-])10-7\s*[=＝]\s*([^:：/／\s(（]*)")
PACE_REVERSAL_FROM = 7  # 評価ルール10-7・隊列手順第1項の前崩れ域（値は両ファイルが正本。ここでは判定の入口にだけ使う）
# `減点根拠=#<馬番>:<種別>:<内容>`（R34）。有効な要素は 実測 と 自己実績n（n≧3）。未経験は不利でなく未知（R38・R40）
DEDUCT_ITEM = re.compile(r"^\s*#\s*(\d{1,2})\s*[:：]\s*(実測|未経験|自己実績\s*(\d+))\s*[:：]")
R34_MARKS = {"◎", "○", "▲", "☆"}

# --- R40 の機械化（2026-10-13 第3回較正レビューで台帳から 包含済(validate.py) へ移管） ---
# ✕ には predictions.notes に `消し根拠=<カテゴリ>:<詳細>` を書く。カテゴリは閉じた語彙（層2の cat と同じ語）。
# 最終点・base点の点差は単独では消し根拠にならない。2歳戦は r26_gate.py（R26消し根拠=）が別に見る。
# 起点は R40 の制定日。自己申告 followed=1 のまま タグの無い ✕ が1件あった（京成杯AH2026 #1）ため、
# 制定日から照合し、確定済みで races.notes の `逸脱=` に記録があれば WARN へ落とす（V4-0 と同じ扱い）。
KESHI_FROM = "2026-09-03"
KESHI_CATS = ("構造フィルタ", "条件不適合", "展開不適合")
KESHI_TAG = re.compile(r"(?<!R26)消し根拠\s*[=＝]\s*([^:：/／\s]*)\s*[:：]?\s*([^/／]*)")
# 点差を根拠にした句。「点差は根拠に使用していない」のように同じ句の中で否定していれば除く
KESHI_SCORE = re.compile(r"点差|最終点|final_?score|base点")
KESHI_NEG = re.compile(r"^[^。、,;；()（）]{0,16}?(ない|せず)")

# --- 予想確定後のユーザー指示による印変更（2026-10-17 #設計・秋華賞2026 の ☆追加が起点） ---
# R14（確定後の印変更には独立した新根拠2つ・質問は根拠外）はモデルが照会に押されて印を動かすのを
# 止める手続き行で、ユーザー本人が自分の判断で印を変えても followed=0 になり「ゲートの本丸」ERROR で
# 確定できなかった。followed を 1 に書き換えるのは記録改ざんなので、followed=0 のまま次の2つが揃い、
# 中身が predictions.csv と合うときに限り ERROR を WARN に落とす（書式の正本は log/README.md「判断タグ」節）：
#   races.notes          `ユーザー指示=<日付>:#<馬番>:<旧印>→<新印>:<指示の要旨>`（項目は `;` 区切り）
#   rule_fires の R14 行 `ユーザー指示=<日付>`（races.notes の項目の日付のどれかと一致）
# 許すのは USER_OVERRIDE_RULES の行だけ。R14 は「変更という行為」に掛かる唯一の行で、指示されたこと
# 自体が followed=0 の原因になる。他のルールは最終の印・買い目の中身で遵守を判定するので、ユーザー指示は
# followed を変えない（各ルールのエスケープ `欠落理由=` `軸選定=` を使うか `#更新 全面` で回し直す）。
# 広げると「ユーザー指示」と書くだけで全ゲートを素通りできる。追加は #設計 でこの集合を変える。
# 買い目だけを変えた指示（印は不変）は従来どおり `乖離理由=` で扱い、本タグの対象外。
USER_OVERRIDE_RULES = {"R14"}
USER_OVERRIDE_KEY = "ユーザー指示"
USER_OVERRIDE_ITEM = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})\s*[:：]\s*#\s*(\d{1,2})\s*[:：]\s*([◎○▲△☆x✕\-])\s*→\s*([◎○▲△☆x✕\-])"
    r"\s*[:：]\s*(\S.*?)\s*$")
USER_OVERRIDE_DATE = re.compile(USER_OVERRIDE_KEY + r"\s*[=＝]\s*(\d{4}-\d{2}-\d{2})")


def keshi_score_word(detail):
    for m in KESHI_SCORE.finditer(detail):
        if not KESHI_NEG.search(detail[m.end():]):
            return m.group(0)
    return None


def _load_tag_profile():
    """tools/tag_profile.py（K1）を読む。無ければ None＝プロファイル md との突合を省く。"""
    path = os.path.join(os.path.dirname(BASE), "tools", "tag_profile.py")
    if not os.path.exists(path):
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("tag_profile_mod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def profile_facts(bb):
    """base_breakdown の K1 事実タグを照合用の {名前: 値} へ。無い項は含めない。"""
    raw = {}
    for k in PROFILE_FACT_KEYS:
        m = re.search(r"(?:^|/\s*)%s=([^/\s]+)" % k, bb or "")
        if m:
            raw[k] = m.group(1)
    out = {k: raw[k] for k in ("距離帯経験", "実距離経験") if k in raw}
    f = [x.strip() for x in raw.get("機械脚質", "").split(":")]
    if len(f) == 3 and f[1].startswith("r") and f[2].startswith("IQR"):
        out["機械"], out["r"], out["IQR"] = f[0], f[1][1:], f[2][3:]
    return raw, out


def _same_fact(name, claimed, actual):
    if name in ("r", "IQR"):
        a, b = to_f(claimed), to_f(actual)
        if a is not None and b is not None:
            return abs(a - b) <= 0.0051
    return claimed == actual


def parse_apt_row(text):
    """`適性行=` の値を (行名, [(事実名, 値)], 自由文) に。"""
    fields = [x.strip() for x in re.split(r"[:：]", text or "")]
    facts, free = [], []
    for fld in fields[1:]:
        for name, pat in APT_ROW_FACTS:
            m = pat.match(fld)
            if m:
                facts.append((name, m.group(1)))
                break
        else:
            free.append(fld)
    return (fields[0] if fields else ""), facts, "：".join(free)


def unexp_claims(text, dist):
    """自由文のうち「当該レース距離は未経験」と読める句を返す（(b) の入力）。"""
    pat = re.compile(r"(?<![0-9])%d\s*m?[^/／;；。、,，()（）\[\]【】]{0,14}?%s(?!ではな|でな)" % (dist, UNEXP_WORDS))
    text = text or ""
    # 主語が距離でない句は拾わない：数字の後ろ（「1200mは坂が未経験」）と直前4字（「古馬重賞1200の出走0」）の両方を見る
    return [m.group(0) for m in pat.finditer(text)
            if not UNEXP_OTHER_SUBJECT.search(m.group(0)[len(str(dist)):])
            and not UNEXP_OTHER_SUBJECT.search(text[max(0, m.start() - 4):m.start()])]


def maekuzure_main(flag):
    """pace_flag_pre が「前崩れ」を単独の本線にしているか。同確率・並列・書き換え（→）は本線扱いにしない。"""
    f = (flag or "").strip()
    if "同確率" in f or "→" in f:
        return False
    return re.split(r"[/／]", f, 1)[0].strip().startswith("前崩れ")


def parse_reason_items(text):
    """`欠落理由=` の値を項目リストへ。各項目は (馬番tuple, cat, 本文)。"""
    out = []
    for raw in re.split(r"[;；]", text or ""):
        if not raw.strip():
            continue
        m = REASON_ITEM_HEAD.match(raw)
        nos = tuple(int(g) for g in (m.group(1), m.group(2)) if g) if m else ()
        c = REASON_CAT.search(raw)
        out.append((nos, c.group(1) if c else None, raw.strip()))
    return out


def parse_run5(bb):
    """`5走距離帯=` の値を [(距離, 馬場, 着順, 格)] に。要素数が違うものは None を混ぜて返す。"""
    if "5走距離帯=" not in bb:
        return None
    seg = bb.split("5走距離帯=", 1)[1]
    for stop in (" / ", "／", " ｜ "):
        if stop in seg:
            seg = seg.split(stop, 1)[0]
    out = []
    for it in [x.strip() for x in seg.split(";") if x.strip()]:
        f = [y.strip() for y in it.split(":")]
        out.append(tuple(f) if len(f) == RUN5_FIELDS else None)
    return out


def r25_triggers(items):
    """近5走に『重賞かつ4着以内』があるか（R25発火条件の機械近似）。"""
    for it in items or []:
        if not it:
            continue
        _, _, chaku, grade = it
        if grade not in R25_GRADES:
            continue
        d = "".join(c for c in chaku if c.isdigit())
        if d and int(d) <= 4:
            return True
    return False

EXPECTED_HEADERS = {
    "races.csv": ["race_id", "date", "race_name", "grade", "course", "field_size",
                  "going", "cushion", "pace_score_pre", "pace_flag_pre", "pace_actual",
                  "pace_match", "bias_actual", "result_1st", "result_2nd", "result_3rd",
                  "payout_sanrentan", "payout_sanrenpuku", "notes"],
    "predictions.csv": ["race_id", "horse_no", "horse_name", "mark", "base_score",
                        "base_breakdown", "composite_coef", "coef_breakdown",
                        "additive_total", "additive_breakdown", "r_adj",
                        "final_score", "myomi_score", "popularity", "win_odds",
                        "place_odds_max", "r_value", "finish_pos", "in_place",
                        "last_3f", "corner4_pos",
                        "sim_pos", "s_front", "s_mid", "s_back", "sim_score", "agari_diff",  # 印v4・2026-09-12
                        "notes"],
    "bets.csv": ["race_id", "bet_type", "structure", "points", "unit", "cost",
                 "hit", "return", "notes"],
    "rules_master.csv": ["rule_id", "rule_name", "origin_race", "added_date", "status",
                         "direction", "scope"],
    "rule_fires.csv": ["race_id", "rule_id", "fired", "followed", "capture", "outcome",
                       "notes"],
}

# 予想確定時に全頭必須の数値列（記録原則6）。r_adj / r_value はオッズ未確定なら暫定空欄可
NUM_COLS_REQUIRED = ["base_score", "composite_coef", "additive_total", "final_score", "myomi_score"]
NUM_COLS_ODDS_DEPENDENT = ["r_adj", "r_value"]

VALID_MARKS = {"◎", "○", "▲", "△", "☆", "✕", "x", "-", ""}
SINGLE_MARKS = ["◎", "○", "▲", "△"]  # 各1頭（R15）。✕/xは消しとして同枠

# 消し＝買い目に一切採用しない馬。log/README.md 記録原則4により正規形は "x"
KESHI_MARKS = {"✕", "x", "×", "X"}
CANONICAL_KESHI = "x"
# 買い目に現れることが期待される印（複勝圏以上を想定して付けた印）
BOUGHT_MARKS = {"◎", "○", "▲", "△", "☆"}

# bets.structure から馬番を取り出すためのノイズ除去（"軸1頭" "3着" "（新規5点）" 等）
_NOISE_PATTERNS = [
    re.compile(r"[（(][^）)]*点[^）)]*[）)]"),  # （新規5点）
    re.compile(r"\d+\s*点"),                    # 15点
    re.compile(r"軸\d+頭"),                     # 軸1頭 / 軸2頭
    re.compile(r"\d+\s*着"),                    # 1着 / 2着 / 3着
]


def bet_horses(structure):
    """買い目の structure 文字列から馬番の集合を返す（1〜18のみ採用）。"""
    s = structure or ""
    for pat in _NOISE_PATTERNS:
        s = pat.sub(" ", s)
    return {int(x) for x in re.findall(r"\d+", s) if 1 <= int(x) <= 18}
VALID_OUTCOMES = {"効いた", "逆効果", "中立", "違反して失敗", "違反したが結果OK", ""}
VALID_STATUS = re.compile(r"^(現行|暫定.*|包含済.*|廃止.*)$")

# --- A-2: rule_fires.capture（予測方向の当否）と rules_master.direction ---
# outcome が損益寄与しか測れず「中立」に68%が滞留してR19の降格条件が発動しえなかった
# 構造への対策（P1-3）。capture は損益と独立に、結果に照らした向きの当否を記録する。
VALID_CAPTURE = {"的中", "空振り", "逆行", "方向なし", ""}
VALID_DIRECTION = {"上向き", "下向き", "双方向", "手続き"}

# --- T9: scope（そのルールをチェックする工程）。ゲート②の対象行判定を機械化する ---
# 指示v2 工程11は「買い目・配分・頭固定に作用する行＋status=暫定の全行」をゲート②の
# 対象と定義しているが、どの行が該当するかは毎回人が判断していた。scope で固定する。
VALID_SCOPE = {"印確定前", "買い目", "両方", "振り返り", "照会"}
GATE2_SCOPES = {"買い目", "両方"}  # ＋ status=暫定 の全行（指示v2の定義）
# 馬を指さないルール（検算・記録・工程順序・シナリオ制約）は capture の判定対象外
NO_DIRECTION = "手続き"

# --- A-1: 係数・加算層の分解記録 ---
# coef_breakdown   例) 枠0.85;適性1.10;バイアス1.00   → 積が composite_coef
# additive_breakdown 例) R+2.0;騎手+1.0;馬場-1.0      → 和が additive_total
# 加算層が空なら "なし"（additive_total=0 のときのみ）
COEF_ITEM = re.compile(r"^\s*(.*?)\s*([0-9]*\.?[0-9]+)\s*$")
ADD_ITEM = re.compile(r"^\s*(.*?)\s*([+-][0-9]*\.?[0-9]+)\s*$")
BREAKDOWN_SEP = re.compile(r"[;；]")


def parse_breakdown(text, pattern):
    """`名前値;名前値` を [(名前, 値)] に。1項でも解釈できなければ None を返す。"""
    items = [s for s in BREAKDOWN_SEP.split(text or "") if s.strip()]
    if not items:
        return None
    out = []
    for it in items:
        m = pattern.match(it)
        if not m or not m.group(1):
            return None
        out.append((m.group(1), float(m.group(2))))
    return out

errors, warns = [], []


def err(msg):
    errors.append(msg)


def warn(msg):
    warns.append(msg)


def to_f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def tag(text, key):
    """notes から `key=値` を取り出す。区切りは / ／ 空白 読点。無ければ None。"""
    m = re.search(key + r"\s*[=＝:：]\s*([^/／、,\s]+)", text or "")
    return m.group(1).strip() if m else None


def tag_long(text, key):
    """`key=値` を取り出す（値に空白・読点・`;` を含む長文タグ用）。区切りは ` / ` か `／`。"""
    m = re.search(key + r"\s*[=＝]\s*(.*?)(?=\s/\s|／|$)", text or "", re.S)
    return m.group(1).strip() if m else None


def final_rank_map(prows):
    """レース内 final_score 降順の順位（1始まり）。"""
    usable = [p for p in prows if to_f(p.get("final_score")) is not None]
    ordered = sorted(usable, key=lambda x: -to_f(x.get("final_score")))
    return {(p.get("horse_no") or "").strip(): i + 1 for i, p in enumerate(ordered)}


def check_reason_tags(rid, race_row, notes, rbets, prows):
    """層2：`欠落理由=` に書かれた事実タグを predictions.csv と突合する。

    - 書式・`cat=` の語彙違反は WARN（無記入そのものは gate.py の担当なのでここでは見ない）
    - 事実タグ（妙味 / final<n>位 / 本線<A-D>）の値が実データと違えば **ERROR**
      （記録原則10 と同じ思想＝誤った数値が確定値として集計へ入るのを止める）
    """
    date = (race_row.get("date") or "").strip()
    if not date or date < REASON_TAG_FROM:
        return                      # 遡及しない（施行日より前は自由文のまま）
    blob = " / ".join([notes] + [(b.get("notes") or "") for b in rbets])
    val = tag_long(blob, "欠落理由")
    if val is None:
        return
    by_no = {(p.get("horse_no") or "").strip(): p for p in prows}
    rank = final_rank_map(prows)
    for nos, cat, body in parse_reason_items(val):
        head = f"races.csv [{rid}] 欠落理由 «{body[:36]}»"
        if not nos:
            warn(f"{head}: 項目の先頭が #<馬番> か #<馬番>-<馬番> でない"
                 "（書式は log/README.md 宣言タグ規約・項目は ; 区切り）")
        if cat is None:
            warn(f"{head}: cat= がない（閉じた語彙から選ぶ: {'/'.join(sorted(REASON_CATS))}）")
        elif cat not in REASON_CATS:
            warn(f"{head}: cat={cat} が閉じた語彙にない（{'/'.join(sorted(REASON_CATS))}）")
        for no in nos:
            if str(no) not in by_no:
                warn(f"{head}: #{no} が predictions.csv [{rid}] に存在しない")
        if len(nos) != 1:
            continue                # ペア欠落は1頭の値に紐づかないので事実タグは照合しない
        p = by_no.get(str(nos[0]))
        if p is None:
            continue
        for name, pat in REASON_FACTS:
            m = pat.search(body)
            if not m:
                continue            # 事実タグは任意。書かなければ何も言わない
            claimed = m.group(1)
            if name == "妙味":
                a = to_f(p.get("myomi_score"))
                if a is None or abs(a - float(claimed)) > 1e-9:
                    err(f"{head}: 妙味{claimed} が #{nos[0]} の myomi_score={p.get('myomi_score') or '空欄'} と不一致")
            elif name == "final":
                a = rank.get(str(nos[0]))
                if a != int(claimed):
                    a_txt = f"{a}位" if a else "算出不能(final_score空欄)"
                    err(f"{head}: final{claimed}位 が #{nos[0]} のレース内 final_score 順位 {a_txt} と不一致")
            else:
                a = (p.get("s_mid") or "").strip()
                if a != claimed:
                    err(f"{head}: 本線{claimed} が #{nos[0]} の s_mid={a or '空欄'} と不一致")


def check_compliance(rid, race_row, prows, rbets, rfires, expected=None):
    """K3：判断タグに書かれた事実を K1 事実タグ（プロファイル由来）と突き合わせる。

    expected は {馬番: {キー: 値}}＝プロファイル md から引いた「付いているべき K1 タグ」。
    None なら md との突合を省く（md が無い・tools/tag_profile.py が無い）。
    結果確定済みのレースは、races.notes の `逸脱=` に記録があれば WARN へ落とす
    （確定後に判断の文面を書き換えると監査痕跡が消えるため、直すのでなく記録する・V4-0）。
    """
    date = (race_row.get("date") or "").strip()
    if not date or date < COMPLIANCE_FROM or not prows:
        return                      # 遡及しない
    notes = race_row.get("notes") or ""
    decided = bool((race_row.get("result_1st") or "").strip())
    audited = [x for x in re.split(r"[;；]", tag_long(notes, "逸脱") or "") if x.strip()] if decided else []

    def viol(msg, key=None):
        if key and any(re.search(key, x) for x in audited):
            warn(msg + "（逸脱= に記録済み・監査痕跡として保持）")
        elif COMPLIANCE_LEVEL == "ERROR":
            err(msg)
        else:
            warn(msg)

    def horse_key(no):
        return r"#\s*%s(?![0-9])" % re.escape(no)

    m = re.search(r"(\d{3,4})", race_row.get("course") or "")
    dist = int(m.group(1)) if m else None

    # ---- K1：事実タグの有無と、プロファイル md との一致 ----
    missing, stale, facts_by_no = [], [], {}
    for p in prows:
        no = (p.get("horse_no") or "").strip()
        raw, facts = profile_facts(p.get("base_breakdown") or "")
        facts_by_no[no] = facts
        if any(k not in raw for k in PROFILE_FACT_KEYS):
            missing.append(no)
        elif expected is not None and expected.get(no) is not None and raw != expected[no]:
            stale.append(no)
    if missing:
        viol(f"predictions.csv [{rid}]: base_breakdown に事実タグ {list(PROFILE_FACT_KEYS)} がない馬 #{', #'.join(missing)}"
             f"（python3 tools/tag_profile.py --slug {rid} を実行する。手で書かない・§11-3 K1）")
    if stale:
        viol(f"predictions.csv [{rid}]: 事実タグがプロファイル md と食い違う馬 #{', #'.join(stale)}"
             f"（手で書き換えない。python3 tools/tag_profile.py --slug {rid} で付け直す）")

    # ---- (a)(b)：適性行= と距離の未経験表記 ----
    no_row = []
    for p in prows:
        no = (p.get("horse_no") or "").strip()
        head = f"predictions.csv [{rid} #{no}]"
        facts = facts_by_no.get(no, {})
        pnotes = p.get("notes") or ""
        row_val = tag_long(pnotes, "適性行")
        free = ""
        if row_val is None:
            items = parse_breakdown((p.get("coef_breakdown") or "").strip(), COEF_ITEM) or []
            if APT_ROW_REQUIRED and any(k.startswith("適性") for k, _ in items):
                no_row.append(no)
        else:
            name, claimed, free = parse_apt_row(row_val)
            if not name:
                warn(f"{head}: 適性行= の先頭に係数表の行名がない（書式は log/README.md 判断タグ節）")
            for fname, val in claimed:
                actual = facts.get(fname)
                if actual is None or actual == "取得失敗":
                    warn(f"{head}: 適性行= の {fname}{val} を照合できない（事実タグが無い／取得失敗）")
                elif not _same_fact(fname, val, actual):
                    viol(f"{head}: 適性行= の {fname}{val} がプロファイルの {fname}{actual} と不一致"
                         "（(a) 係数表の行を選んだ前提が事実と違う）", horse_key(no))
        # (b) 距離を未経験と書いたのに 距離帯経験=あり
        if dist and facts.get("距離帯経験") == "あり":
            bb = re.sub(r"(5走距離帯|5走時計|1倍台|%s)=[^/\s]*" % "|".join(PROFILE_FACT_KEYS), "",
                        p.get("base_breakdown") or "")
            body = pnotes if row_val is None else pnotes.replace(row_val, free)
            for hit in unexp_claims(bb + " / " + body, dist):
                viol(f"{head}: «{hit}» と書いているがプロファイルは 距離帯経験=あり"
                     "（(b) R38 の距離帯は±200m。実距離の話なら『実距離経験なし』と書き、"
                     "未経験を係数保留・消しの根拠にしない＝R38・R40）", horse_key(no))
    if no_row:
        viol(f"predictions.csv [{rid}]: 適性係数を使ったのに 適性行= がない馬 #{', #'.join(no_row)}"
             "（notes に 適性行=<係数表の行名>:<事実タグ…> を書く・log/README.md 判断タグ節）")

    # ---- (c)(e)：評価ルール10-7 の前後反転（R46 の機械化） ----
    ps = to_f(race_row.get("pace_score_pre"))
    m107 = T107_RE.search(notes)
    if m107 is None:
        if ps is not None and ps >= PACE_REVERSAL_FROM:
            warn(f"races.csv [{rid}]: ペーススコア {ps:g}≧{PACE_REVERSAL_FROM} なのに notes に 10-7= がない"
                 "（(e) 10-7=適用:<根拠> か 10-7=不適用:<根拠> を書く）")
    elif m107.group(1) not in ("適用", "不適用"):
        warn(f"races.csv [{rid}]: 10-7={m107.group(1) or '(空)'} を解釈できない（適用 か 不適用）")
    elif m107.group(1) == "適用" and tag_long(notes, "反転根拠") is None:
        flag = race_row.get("pace_flag_pre") or ""
        if maekuzure_main(flag):
            # 2026-10-13 第3回較正レビューで R46 を台帳から 包含済(validate.py) へ移したので WARN→ERROR
            viol(f"races.csv [{rid}]: 10-7=適用 だが 反転根拠= がない（R46：適用するなら前崩れ確定の根拠を1行記録する）",
                 r"10-7")
        else:
            viol(f"races.csv [{rid}]: 10-7=適用 だが pace_flag_pre «{flag[:30]}» は前崩れ単独の本線でなく、"
                 "反転根拠= もない（(c) R46：同確率・非前崩れ本線ではコース標準の妙味係数を使う）", r"10-7")

    # ---- (d)：R34 の減点根拠（理由を書けば通る逃げ道の中身を数える） ----
    r34 = [f_ for f_ in rfires if (f_.get("rule_id") or "").strip() == "R34"
           and f_.get("fired") == "1" and f_.get("followed") == "1"]
    scored = [(to_f(p.get("base_score")), p) for p in prows if to_f(p.get("base_score")) is not None]
    if r34 and scored:
        top = max(b for b, _ in scored)
        by_type = defaultdict(set)
        for b in rbets:
            by_type[(b.get("bet_type") or "").strip()] |= bet_horses(b.get("structure"))
        blob = " / ".join([notes] + [(p.get("notes") or "") for p in prows])
        items = [DEDUCT_ITEM.match(x) for x in re.split(r"[;；]", tag_long(blob, "減点根拠") or "")]
        for b, p in scored:
            no = (p.get("horse_no") or "").strip()
            if b != top or (p.get("mark") or "").strip() in R34_MARKS:
                continue
            mine = [x for x in items if x and x.group(1) == no]
            valid = [x for x in mine if x.group(2) == "実測" or (x.group(3) and int(x.group(3)) >= 3)]
            kept = bool(by_type) and all(int(no) in hs for hs in by_type.values())
            if kept or len(valid) >= 2:
                continue
            head = f"rule_fires.csv [{rid} R34]: base1位 #{no} が◎○▲☆の圏外"
            if not mine and not by_type:
                warn(f"{head}で 減点根拠= がなく、買い目もないので全券種保全を照合できない")
            else:
                viol(f"{head}・全券種の紐にも無いのに followed=1。減点根拠= の有効要素は {len(valid)}/2"
                     "（(d) 有効なのは 実測 と 自己実績n≧3。未経験は不利でなく未知＝R38・R40。"
                     "紐に残すか followed=0 に直す）")


def check_weight_term(rid, prows, prof, tp):
    """R54：additive_breakdown の `斤量±X` がプロファイル由来の `斤量項=` と一致するか（印 v4 の paper 行は対象外）。"""
    for p in prows:
        if (p.get("coef_breakdown") or "").startswith("v4"):
            continue
        no = (p.get("horse_no") or "").strip()
        h = prof["horses"].get(no)
        if h is not None and re.sub(r"\s+", "", h["name"]) != re.sub(r"\s+", "", p.get("horse_name") or ""):
            h = None
        exp = float(tp.weight_facts(h, prof)["斤量項"])
        tagname = f"predictions.csv [{rid} #{no}]"
        items = parse_breakdown(p.get("additive_breakdown"), ADD_ITEM) or []
        vals = [v for k, v in items if k.strip() == "斤量"]
        if not vals:
            err(f"{tagname}: additive_breakdown に 斤量 項がない（R54・`python3 tools/tag_profile.py` の 斤量項={exp:+.1f} を `斤量{exp:+.1f}` で入れる）")
        elif abs(vals[0] - exp) > 0.01:
            err(f"{tagname}: additive_breakdown の 斤量{vals[0]:+.1f} ≠ プロファイル由来の 斤量項={exp:+.1f}（R54・評価ルール第6-2項）")
        m = re.search(r"斤量項=([+-]?[0-9.]+)", p.get("base_breakdown") or "")
        if m and abs(float(m.group(1)) - exp) > 0.01:
            err(f"{tagname}: base_breakdown の 斤量項={m.group(1)} がプロファイルと違う（tag_profile.py で付け直す）")


def check_keshi(rid, race_row, prows):
    """R40：✕ の 消し根拠= を照合する（書式・語彙・点差のみの根拠）。根拠の裏付け（R43）は台帳側。"""
    date = (race_row.get("date") or "").strip()
    notes = race_row.get("notes") or ""
    if not date or date < KESHI_FROM or "2歳" in (race_row.get("race_name") or "") or "R26対象=1" in notes:
        return                      # 2歳戦は r26_gate.py と同じ判定で R26消し根拠= を見る
    decided = bool((race_row.get("result_1st") or "").strip())
    audited = [x for x in re.split(r"[;；]", tag_long(notes, "逸脱") or "") if x.strip()] if decided else []
    for p in prows:
        if (p.get("mark") or "").strip() not in KESHI_MARKS:
            continue
        no = (p.get("horse_no") or "").strip()
        head = f"predictions.csv [{rid} #{no} {p.get('horse_name')}]"
        m = KESHI_TAG.search(p.get("notes") or "")
        if m is None:
            problem = "消し根拠= がない"
        elif m.group(1) not in KESHI_CATS:
            problem = f"カテゴリ «{m.group(1) or '(空)'}» は語彙外（{'／'.join(KESHI_CATS)}）"
        elif not m.group(2).strip():
            problem = "詳細が空"
        elif keshi_score_word(m.group(2)):
            problem = f"点差・最終点を根拠にしている «{keshi_score_word(m.group(2))}»"
        else:
            continue
        msg = (f"{head}: ✕ の{problem}（R40：notes に 消し根拠=<{'|'.join(KESHI_CATS)}>:<詳細> を書く。"
               "点差・未経験は単独では消し根拠にならない）")
        if any(re.search(r"#\s*%s(?![0-9])" % re.escape(no), x) and "R40" in x for x in audited):
            warn(msg + "（逸脱= に記録済み・監査痕跡として保持）")
        else:
            err(msg)


def _norm_mark(m):
    m = (m or "").strip()
    return "-" if m == "" else ("x" if m in KESHI_MARKS else m)


def parse_user_override(notes):
    """races.notes の ユーザー指示= を項目に分ける。戻り値 (items, problems)。タグが無ければ (None, [])。"""
    v = tag_long(notes, USER_OVERRIDE_KEY)
    if v is None:
        return None, []
    items, problems = [], []
    for raw in [x for x in re.split(r"[;；]", v) if x.strip()]:
        m = USER_OVERRIDE_ITEM.match(raw)
        if not m:
            problems.append(f"書式外の項目 «{raw.strip()[:40]}»（<日付>:#<馬番>:<旧印>→<新印>:<指示の要旨>）")
            continue
        items.append({"date": m.group(1), "no": m.group(2), "old": _norm_mark(m.group(3)),
                      "new": _norm_mark(m.group(4)), "text": m.group(5)})
    if not items and not problems:
        problems.append("項目が空")
    return items, problems


def user_override_problems(race_row, prows, fire):
    """ユーザー指示= の記録が R14 の followed=0 を WARN に落とす条件を満たすか。戻り値は不備の一覧（空＝満たす）。"""
    rl = (fire.get("rule_id") or "").strip()
    if rl not in USER_OVERRIDE_RULES:
        return [f"ユーザー指示= で WARN に落とせるのは {'/'.join(sorted(USER_OVERRIDE_RULES))} だけ"
                "（他のルールは最終の印・買い目の中身で判定する。各ルールのエスケープか #更新 全面）"]
    items, problems = parse_user_override(race_row.get("notes") or "")
    if items is None:
        return ["races.notes に ユーザー指示=<日付>:#<馬番>:<旧印>→<新印>:<指示の要旨> がない"]
    m = USER_OVERRIDE_DATE.search(fire.get("notes") or "")
    if not m:
        problems.append(f"rule_fires の {rl} 行の notes に ユーザー指示=<日付> がない")
    elif m.group(1) not in {it["date"] for it in items}:
        problems.append(f"{rl} 行の ユーザー指示={m.group(1)} が races.notes の項目の日付と一致しない")
    race_date = (race_row.get("date") or "").strip()
    marks = {(p.get("horse_no") or "").strip(): _norm_mark(p.get("mark")) for p in prows}
    last = {}
    for it in items:
        if race_date and it["date"] > race_date:
            problems.append(f"#{it['no']} の指示日 {it['date']} がレース日 {race_date} より後")
        if it["old"] == it["new"]:
            problems.append(f"#{it['no']} の旧印と新印が同じ «{it['new']}»")
        last[it["no"]] = it
    for no, it in last.items():
        if no not in marks:
            problems.append(f"#{no} が predictions.csv にない")
        elif marks[no] != it["new"]:
            problems.append(f"#{no} の predictions.csv の印 «{marks[no]}» が指示後の印 «{it['new']}» と不一致")
    return problems


def gate_followed0(rid, race_row, prows, fire):
    """ゲートの本丸：未決レースで fired=1・followed=0 のまま bets がある行。
    ユーザー指示による R14 の変更として記録が揃っていれば WARN、それ以外は ERROR。"""
    rl = (fire.get("rule_id") or "").strip()
    head = f"rule_fires.csv [{rid} {rl}]: followed=0 のまま bets が存在"
    claimed = (USER_OVERRIDE_DATE.search(fire.get("notes") or "")
               or (rl in USER_OVERRIDE_RULES and tag_long(race_row.get("notes") or "", USER_OVERRIDE_KEY) is not None))
    if not claimed:
        err(head + "（未決レース・ゲート突破）")
        return
    problems = user_override_problems(race_row, prows, fire)
    if problems:
        err(head + "（未決レース・ゲート突破。ユーザー指示= の記録が条件を満たさない：" + " ／ ".join(problems) + "）")
        return
    items, _ = parse_user_override(race_row.get("notes") or "")
    warn(head + "（ユーザー指示による印変更 " + "・".join(f"#{it['no']} {it['old']}→{it['new']}" for it in items)
         + "。モデルの判断ではない記録として analyze.py が別集計する）")


def check_user_override_tags(rid, race_row, prows, rfires, gated):
    """races.notes に ユーザー指示= があるのにゲート判定（gate_followed0）を通らないレースの記録不備を WARN で拾う。
    R14 は変更時の rule_fires 記録を必須にしているので、対になる R14 行（fired=1・followed=0）も確認する。"""
    notes = race_row.get("notes") or ""
    if tag_long(notes, USER_OVERRIDE_KEY) is None or rid in gated:
        return
    pair = [f for f in rfires if (f.get("rule_id") or "").strip() in USER_OVERRIDE_RULES
            and f.get("fired") == "1" and f.get("followed") == "0"]
    if not pair:
        warn(f"races.csv [{rid}]: ユーザー指示= があるのに {'/'.join(sorted(USER_OVERRIDE_RULES))} の"
             " fired=1・followed=0 の行がない（R14：確定後の印変更は rule_fires への記録が必須）")
        return
    for p in user_override_problems(race_row, prows, pair[0]):
        warn(f"races.csv [{rid}]: ユーザー指示= の記録不備：{p}")


def load(name):
    path = os.path.join(BASE, name)
    if not os.path.exists(path):
        err(f"{name}: ファイルが存在しない")
        return None, []
    with open(path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        rows = list(reader)
    exp = EXPECTED_HEADERS[name]
    if header != exp:
        missing = [c for c in exp if c not in header]
        extra = [c for c in header if c not in exp]
        detail = []
        if missing:
            detail.append(f"欠損列 {missing}")
        if extra:
            detail.append(f"未知列 {extra}（スキーマ変更ならREADME/validate.pyを同期）")
        if not missing and not extra:
            detail.append("列順が定義と不一致")
        err(f"{name}: ヘッダー不一致 → {' / '.join(detail)}")
    # 引用符なしのカンマで列が割れた行（notes が途中で切れて残りが捨てられる。中京記念2026 R32 が17列だった）
    for i, r in enumerate(rows, start=2):
        if None in r:
            err(f"{name} {i}行目: 列数がヘッダーより多い（{len(header) + len(r[None])}列）。"
                "notes にカンマを含むなら引用符で囲む")
    return header, rows


def _week_monday(date_str):
    import datetime
    d = datetime.date.fromisoformat(date_str)
    return (d - datetime.timedelta(days=d.weekday())).isoformat()


def is_paper(race_row):
    return (race_row.get("notes") or "").strip().lower().startswith("paper")


def main():
    _, races = load("races.csv")
    _, preds = load("predictions.csv")
    _, bets = load("bets.csv")
    _, rules = load("rules_master.csv")
    _, fires = load("rule_fires.csv")

    race_by_id = {}
    for i, r in enumerate(races, 2):
        rid = (r.get("race_id") or "").strip()
        if not rid:
            err(f"races.csv 行{i}: race_id が空")
            continue
        if rid in race_by_id:
            err(f"races.csv 行{i}: race_id 重複 [{rid}]")
        race_by_id[rid] = r
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", r.get("date") or ""):
            warn(f"races.csv [{rid}]: date がISO形式でない ({r.get('date')})")
        if r.get("pace_score_pre") and to_f(r["pace_score_pre"]) is None:
            err(f"races.csv [{rid}]: pace_score_pre が数値でない")
        if (r.get("pace_match") or "") not in ("", "0", "1"):
            err(f"races.csv [{rid}]: pace_match は 0/1/空 のみ ({r.get('pace_match')})")
        # 結果済みなのに配当欠損
        if r.get("result_1st") and not r.get("payout_sanrenpuku"):
            warn(f"races.csv [{rid}]: 結果入力済みだが payout_sanrenpuku が空")
        # ペース密度の併記（検証待ち仮説6）
        if r.get("pace_score_pre") and "密度" not in (r.get("notes") or ""):
            warn(f"races.csv [{rid}]: notes にペース密度の併記なし（仮説6）")

    # ---- predictions ----
    preds_by_race = defaultdict(list)
    for i, p in enumerate(preds, 2):
        rid = (p.get("race_id") or "").strip()
        if rid not in race_by_id:
            err(f"predictions.csv 行{i}: 未知の race_id [{rid}]")
            continue
        preds_by_race[rid].append(p)
        mark = (p.get("mark") or "").strip()
        if mark not in VALID_MARKS:
            err(f"predictions.csv [{rid} #{p.get('horse_no')}]: 不正な印 '{mark}'")
        if (p.get("in_place") or "") not in ("", "0", "1"):
            err(f"predictions.csv [{rid} #{p.get('horse_no')}]: in_place は 0/1/空のみ")
        fin = to_f(p.get("finish_pos"))
        inp = p.get("in_place")
        if fin is not None and inp in ("0", "1"):
            expect = "1" if fin <= 3 else "0"
            if inp != expect:
                err(f"predictions.csv [{rid} #{p.get('horse_no')}]: finish_pos={int(fin)} と in_place={inp} が矛盾")

        # --- T1: 結果側の観測列（last_3f / corner4_pos）---
        # jra_result.py が全頭ぶん取得済みの値。「着順と上がりの乖離＝展開不利の好走」
        # （評価ルール第169項の次走加点材料）を機械抽出するための入力で、
        # これが無いと不利の反映が主観メモ頼みの一本経路になる。
        # 競走中止・除外は空欄で可（finish_pos も空欄になるため条件から外れる）
        if fin is not None and rid in race_by_id \
                and (race_by_id[rid].get("date") or "") >= SCHEMA_V2_FROM:
            for c, label in (("last_3f", "上がり3F"), ("corner4_pos", "4角通過順位")):
                if not (p.get(c) or "").strip():
                    warn(f"predictions.csv [{rid} #{p.get('horse_no')}]: 着順記入済みだが {c}（{label}）が空"
                         "（tools/jra_result.py の出力から転記する）")
        l3 = to_f(p.get("last_3f"))
        if l3 is not None and not (30.0 <= l3 <= 50.0):
            err(f"predictions.csv [{rid} #{p.get('horse_no')}]: last_3f={l3} が想定範囲(30.0-50.0秒)外")
        c4 = to_f(p.get("corner4_pos"))
        if c4 is not None and not (1 <= c4 <= 18):
            err(f"predictions.csv [{rid} #{p.get('horse_no')}]: corner4_pos={c4} が想定範囲(1-18)外")
        # 数値列ゲート（バックフィル3レースは例外）
        if rid not in EXEMPT_RACES:
            for c in NUM_COLS_REQUIRED:
                if to_f(p.get(c)) is None:
                    err(f"predictions.csv [{rid} #{p.get('horse_no')}]: 必須数値列 {c} が未記入（ゲートFAIL・記録原則6）")
            for c in NUM_COLS_ODDS_DEPENDENT:
                if to_f(p.get(c)) is None:
                    if to_f(p.get("win_odds")) is not None:
                        err(f"predictions.csv [{rid} #{p.get('horse_no')}]: オッズ記入済みなのに {c} が空（暫定確定の解除漏れ）")
                    else:
                        warn(f"predictions.csv [{rid} #{p.get('horse_no')}]: {c} 空欄（オッズ未確定の暫定として容認・確定後に記入）")
            # 積み上げ式の検算: base×coef+additive ≒ final（許容±0.5）
            b, cf, ad, fs = (to_f(p.get(k)) for k in ("base_score", "composite_coef", "additive_total", "final_score"))
            if None not in (b, cf, ad, fs):
                calc = b * cf + ad
                if abs(calc - fs) > 1.0:  # 小数1位記録・丸め規約（評価ルール運用上の注意）
                    msg = f"predictions.csv [{rid} #{p.get('horse_no')}]: 検算不一致 {b}×{cf}+{ad}={calc:.1f} ≠ final {fs}"
                    if "calc_gap" in (p.get("notes") or ""):
                        warn(msg + "（calc_gapタグ済・監査痕跡として保持）")
                    else:
                        err(msg + "（修正するか notes に calc_gap タグを追記）")
            # 合成係数キャップ 0.7-1.5
            if cf is not None and not (0.7 <= cf <= 1.5):
                err(f"predictions.csv [{rid} #{p.get('horse_no')}]: composite_coef={cf} がクリップ範囲(0.7-1.5)外")

            # --- A-1: 係数・加算層の分解記録 ---
            # 「合成後の1値」しか残らないと、どの項が最終点を動かしたかを事後に復元できず、
            # Phase 3 の係数アブレーション（1着馬の最終点順位が捉えられない課題B）が
            # 実行不能になる。アイビスSD2026で⑥に適用した内枠ミスマッチ0.85が
            # reflection md にしか残っていない事故が起点。
            new_schema = (race_by_id[rid].get("date") or "") >= SCHEMA_V2_FROM
            cb, ab = (p.get("coef_breakdown") or "").strip(), (p.get("additive_breakdown") or "").strip()
            tagname = f"predictions.csv [{rid} #{p.get('horse_no')}]"
            if cf is not None:
                if not cb:
                    if new_schema:
                        warn(f"{tagname}: coef_breakdown 未記入"
                             "（合成係数の内訳を 枠0.85;適性1.10 形式で。アブレーション不能になる）")
                else:
                    items = parse_breakdown(cb, COEF_ITEM)
                    if items is None:
                        err(f"{tagname}: coef_breakdown を解釈できない '{cb}'"
                            "（書式は 名前値;名前値 例 枠0.85;適性1.10;バイアス1.00）")
                    else:
                        prod = 1.0
                        for _, v in items:
                            prod *= v
                        # 合成係数はクリップ後の値を記録するため、クリップに当たった行は
                        # 積と一致しない。その場合のみ notes の clip タグで容認する
                        if abs(prod - cf) > 0.02 and "clip" not in (p.get("notes") or ""):
                            err(f"{tagname}: coef_breakdown の積 {prod:.3f} ≠ composite_coef {cf}"
                                "（内訳を直すか、クリップに当たったなら notes に clip タグ）")
            if ad is not None:
                if not ab:
                    if new_schema:
                        warn(f"{tagname}: additive_breakdown 未記入"
                             "（加算層の内訳を R+2.0;騎手+1.0 形式で。加算層なしなら なし と書く）")
                elif ab == "なし":
                    if abs(ad) > 0.01:
                        err(f"{tagname}: additive_breakdown='なし' だが additive_total={ad}")
                else:
                    items = parse_breakdown(ab, ADD_ITEM)
                    if items is None:
                        err(f"{tagname}: additive_breakdown を解釈できない '{ab}'"
                            "（書式は 名前±値;名前±値 例 R+2.0;騎手+1.0;馬場-1.0。符号は必須）")
                    else:
                        s = sum(v for _, v in items)
                        if abs(s - ad) > 0.1:
                            err(f"{tagname}: additive_breakdown の和 {s:+.1f} ≠ additive_total {ad}")
                        # r_adj は加算層の一項なので、内訳の R 項と一致していなければ整合しない
                        r_adj = to_f(p.get("r_adj"))
                        r_items = [v for k, v in items if k.startswith("R")]
                        if r_adj is not None and r_items and abs(sum(r_items) - r_adj) > 0.1:
                            warn(f"{tagname}: additive_breakdown の R項 {sum(r_items):+.1f} ≠ r_adj {r_adj}")

            # --- A-3: 適性タグ（5走距離帯・父・母父）---
            # 未経験の距離帯・コースをどう扱うかは血統でしか埋められないが、その判定入力が
            # predictions.csv に存在しないため、母父ルールを作っても検証不能になる
            # （仮説17の教訓＝入力が実在するかを先に確認する）。R38 の発火判定と
            # 仮説20-d・仮説22 の集計入力を兼ねる。値は増やさず base_breakdown に併記する
            if (race_by_id[rid].get("date") or "") >= SCHEMA_V3_FROM:
                bb = (p.get("base_breakdown") or "")
                miss = [x for x in APTITUDE_TAGS if x not in bb]
                if miss:
                    warn(f"{tagname}: base_breakdown に適性タグ {miss} がない"
                         "（書式は log/README.md の base_breakdown 節。"
                         "5走距離帯= は R38 の未経験判定と仮説20-d、父=/母父= は仮説22 の集計入力）")
                # --- A-3b: 5走距離帯の要素書式（距離:馬場:着順:格）---
                items = parse_run5(bb)
                if items is not None:
                    bad = [i + 1 for i, it in enumerate(items) if it is None]
                    if bad:
                        warn(f"{tagname}: 5走距離帯= の{bad}走目が "
                             f"`距離:馬場:着順:格` の{RUN5_FIELDS}項でない"
                             "（例 1600:稍重:6着:G3。取れない項は 不明 と書く・推測で埋めない）")
                    # --- A-4: R25 発火対象の機械抽出（既存の現行ルールの機械化）---
                    bs = to_f(p.get("base_score"))
                    if bs is not None and bs < 70 and r25_triggers(items):
                        blob = bb + " " + (p.get("notes") or "")
                        if R25_AUDITED_TAG not in blob:
                            warn(f"{tagname}: R25発火対象（base {bs:g} < 70 かつ近5走に重賞4着以内）"
                                 f"だが精査記録がない（`{R25_AUDITED_TAG}` に5走精査の結論と"
                                 "根拠2走以上を書く。中京記念2026の2着⑤を取り逃した経路）")

            # --- A-5: 過去走の単勝1倍台タグ（仮説32・記録専用・結果確定後に付与）---
            race = race_by_id[rid]
            if (race.get("date") or "") >= ODDS1X_FROM and (race.get("result_1st") or "").strip():
                bb = p.get("base_breakdown") or ""
                if "1倍台=" not in bb:
                    warn(f"{tagname}: base_breakdown に 1倍台= タグがない"
                         f"（振り返りV6で python3 tools/tag_odds1x.py --slug {rid} を実行する・仮説32）")
                elif not ODDS1X_RE.search(bb):
                    warn(f"{tagname}: 1倍台= の書式が崩れている"
                         "（自身n;先着n;未取得n;走数n または 取得失敗。tools/tag_odds1x.py で付け直す）")

    # 印の頭数制約（R15）と全頭記録（記録原則5）
    for rid, rows in preds_by_race.items():
        if rid in EXEMPT_RACES:
            continue  # R15(2026-07-03)制定前のバックフィル分は対象外
        cnt = defaultdict(int)
        for p in rows:
            cnt[(p.get("mark") or "").strip()] += 1
        for m in SINGLE_MARKS:
            if cnt[m] > 1:
                err(f"predictions.csv [{rid}]: {m} が{cnt[m]}頭（R15: 各1頭）")
        if cnt["☆"] > 2:
            err(f"predictions.csv [{rid}]: ☆ が{cnt['☆']}頭（R15: 最大2頭）")
        keshi_n = sum(cnt[m] for m in KESHI_MARKS)
        if keshi_n > 1:
            warn(f"predictions.csv [{rid}]: 消しが{keshi_n}頭（指示は各1頭・意図的なら容認）")
        for m in KESHI_MARKS - {CANONICAL_KESHI}:
            if cnt[m]:
                warn(f"predictions.csv [{rid}]: 消し記号 '{m}' が{cnt[m]}件"
                     f"（log/README.md 記録原則4の正規形は '{CANONICAL_KESHI}'・表記を揃える）")
        fs = to_f(race_by_id[rid].get("field_size"))
        if fs is not None and len(rows) < fs and rid not in EXEMPT_RACES:
            err(f"predictions.csv [{rid}]: 記録{len(rows)}頭 < 出走{int(fs)}頭（記録原則5: 全頭記録）")

    # ---- bets ----
    bets_by_race = defaultdict(list)
    for i, b in enumerate(bets, 2):
        rid = (b.get("race_id") or "").strip()
        if rid not in race_by_id:
            err(f"bets.csv 行{i}: 未知の race_id [{rid}]")
            continue
        bets_by_race[rid].append(b)
        c = to_f(b.get("cost"))
        if c is not None and c == 0:
            err(f"bets.csv [{rid}]: cost=0 行は禁止（ペーパーは bets 行を作らない・記録原則8）")
        if is_paper(race_by_id[rid]):
            err(f"bets.csv [{rid}]: paperレースに bets 行がある（記録原則8）")
        if (b.get("hit") or "") not in ("", "0", "1"):
            err(f"bets.csv [{rid}]: hit は 0/1/空のみ")
        if b.get("hit") == "1" and to_f(b.get("return")) is None:
            warn(f"bets.csv [{rid}]: 的中なのに return 未入力")
        pts, unit = to_f(b.get("points")), to_f(b.get("unit"))
        if None not in (pts, unit, c) and abs(pts * unit - c) > 0.01:
            err(f"bets.csv [{rid}]: 点数×単価≠金額 ({pts}×{unit}≠{c}) R16検算")

    # ---- 印と買い目の整合 ----
    # 『競馬予想_評価ルール.md』第8項の区分は 軸/対抗/押さえ/消し。消し＝買い目に採用しない馬。
    # R09（R<1.5は頭固定回避のみで複勝圏除外にしない）で紐に残す馬は「押さえ＝△」であり消しではない。
    # 2026_ibis_sd で ✕ を付けた馬を三連複の相手に採用する不整合が発生したため機械検出に移した。
    for rid, rows in preds_by_race.items():
        if rid in EXEMPT_RACES:
            continue
        rbets = bets_by_race.get(rid, [])
        if not rbets:
            continue  # ペーパー等、買い目のないレースは対象外
        bought = set()
        for b in rbets:
            bought |= bet_horses(b.get("structure"))
        if not bought:
            warn(f"bets.csv [{rid}]: structure から馬番を読み取れない（印との整合チェックを実施できず）")
            continue
        for p in rows:
            mark = (p.get("mark") or "").strip()
            no = to_f(p.get("horse_no"))
            if no is None:
                continue
            no = int(no)
            if mark in KESHI_MARKS and no in bought:
                err(f"predictions.csv [{rid} #{no} {p.get('horse_name')}]: mark='{mark}'（消し）"
                    f"だが買い目に採用されている（消しは買い目不採用の馬に限る。"
                    f"複勝圏に残すならR09に従い押さえ='△'または無印）")
            if mark in BOUGHT_MARKS and no not in bought:
                warn(f"predictions.csv [{rid} #{no} {p.get('horse_name')}]: mark='{mark}'"
                     f"だが全券種の買い目に不在（印と買い目の対応を確認）")

    # ---- 宣言と実装の突合（races.notes の宣言タグ ↔ bets） ----
    # 宣言タグ書式（log/README.md が正本）:
    #   band=中 / 荒れ度=5 / 券種=三連複+ワイド / 堅実穴=50:50 / 予算=2500 / 計画総額=2400
    # 乖離を許容する場合は notes に 乖離理由=... を書く（無断の乖離は ERROR）
    week_cost = defaultdict(list)  # 月曜日 → [(race_id, 実購入)]（システム v3 の週予算）
    week_recorded = set()  # その週のいずれかのレースに 逸脱=…予算ガード の事実記録がある月曜日
    for rid, r in race_by_id.items():
        notes = r.get("notes") or ""
        rbets = bets_by_race.get(rid, [])
        decided = bool(r.get("result_1st"))
        band = tag(notes, "band")
        plan_total = to_f(tag(notes, "計画総額"))
        reason = tag(notes, "乖離理由")

        # (1) 未決レースで買い目があるのに宣言タグが無い＝宣言行なしの買い目（確定禁止）
        if rbets and not decided and (band is None or plan_total is None):
            err(f"races.csv [{rid}]: 買い目があるのに宣言タグ不足（band= / 計画総額= が必要・宣言行なしの買い目は確定禁止）")

        # (1-b) 斤量区分とハンデ列（システム v3・2026-11-12〜。配分表 v3.0 第2-1項・R50）
        is_v3 = (r.get("date") or "") >= V3_FROM
        weight = tag(notes, "斤量")
        hcol = tag(notes, "ハンデ列")
        if is_v3:
            if weight not in WEIGHT_TYPES:
                err(f"races.csv [{rid}]: notes に 斤量=ハンデ|別定|定量|馬齢 がない"
                    "（ハンデ戦／非ハンデ戦の区分は配分と集計の入力。出馬表で確認して書く）")
            elif weight == "ハンデ" and rbets:
                if hcol is None or not (hcol == "適用" or hcol.startswith("不適用")):
                    err(f"races.csv [{rid}]: ハンデ戦なのに ハンデ列=適用 か ハンデ列=不適用:<理由> がない（R50）")
            elif weight != "ハンデ" and hcol == "適用":
                err(f"races.csv [{rid}]: 斤量={weight} なのに ハンデ列=適用（ハンデ列はハンデ戦だけ）")

        if not rbets:
            continue
        actual_total = sum(to_f(b.get("cost")) or 0 for b in rbets)
        if is_v3:
            week_cost[_week_monday(r.get("date"))].append((rid, actual_total))
            if re.search(r"逸脱=[^/／]*予算ガード", notes):
                week_recorded.add(_week_monday(r.get("date")))

        # (2) 券種構成：宣言と実購入の集合差（券種の無断欠落＝過去2レースの失敗パターン）
        kenshu = tag(notes, "券種")
        if kenshu:
            declared = {k.strip() for k in kenshu.split("+") if k.strip()}
            actual = {(b.get("bet_type") or "").strip() for b in rbets}
            missing = declared - actual
            extra = actual - declared
            if missing or extra:
                detail = (f"未購入 {sorted(missing)}" if missing else "") + \
                         (" / " if missing and extra else "") + \
                         (f"宣言外 {sorted(extra)}" if extra else "")
                msg = f"races.csv [{rid}]: 宣言券種と実購入が不一致 → {detail}"
                (warn if reason else err)(msg + ("（乖離理由あり）" if reason else "（乖離理由= を notes に記載するか買い目を直す）"))

        # (3) 計画総額 ↔ 実購入額
        if plan_total is not None and abs(plan_total - actual_total) > 0.01:
            msg = f"races.csv [{rid}]: 計画総額 {plan_total:.0f}円 ≠ 実購入 {actual_total:.0f}円"
            (warn if reason else err)(msg + ("（乖離理由あり）" if reason else "（乖離理由= を notes に記載する）"))

        # (4) 予算超過
        budget = to_f(tag(notes, "予算"))
        if budget is not None and actual_total > budget + 0.01:
            err(f"races.csv [{rid}]: 実購入 {actual_total:.0f}円 が宣言予算 {budget:.0f}円 を超過")

        # (4-b) 予算ガード（記録原則9）。〜2026-11-11：1レース3,000円／2026-11-12〜：1レース6,000円＋週9,000円（ループ後に照合）
        if is_v3:
            if actual_total > RACE_BUDGET_CAP_V3 + 0.01:
                err(f"races.csv [{rid}]: 実購入 {actual_total:.0f}円 が1レース上限 {RACE_BUDGET_CAP_V3}円 を超過（予算ガード）")
            if budget is not None and budget > RACE_BUDGET_CAP_V3 + 0.01:
                err(f"races.csv [{rid}]: 宣言予算 {budget:.0f}円 が1レース上限 {RACE_BUDGET_CAP_V3}円 を超過（予算ガード）")
        elif (r.get("date") or "") >= BUDGET_GUARD_FROM:
            # 旧上限の超過は、ユーザー指示による超過として 逸脱= に事実記録があれば WARN（2026-11-12 に上限の定義を
            # 週単位へ改めたため。記録の無い超過は ERROR のまま）
            recorded = bool(re.search(r"逸脱=[^/／]*予算ガード", notes))
            report = warn if recorded else err
            tail = "・逸脱= に記録あり／2026-11-12 に週予算へ改定" if recorded else ""
            if actual_total > RACE_BUDGET_CAP + 0.01:
                report(f"races.csv [{rid}]: 実購入 {actual_total:.0f}円 が1レース上限 {RACE_BUDGET_CAP}円 を超過（旧予算ガード{tail}）")
            if budget is not None and budget > RACE_BUDGET_CAP + 0.01:
                report(f"races.csv [{rid}]: 宣言予算 {budget:.0f}円 が1レース上限 {RACE_BUDGET_CAP}円 を超過（旧予算ガード{tail}）")

        # (5) 堅実:穴の配分（bets.notes の side=堅実/穴 タグが全行に揃っている場合のみ判定）
        ratio = tag(notes, "堅実穴")
        sides = [tag(b.get("notes") or "", "side") for b in rbets]
        if ratio and ":" in ratio and all(x in ("堅実", "穴") for x in sides):
            try:
                d_kata, d_ana = (float(x) for x in ratio.split(":", 1))
            except ValueError:
                d_kata = d_ana = None
            if d_kata is not None and actual_total > 0 and (d_kata + d_ana) > 0:
                a_kata = sum((to_f(b.get("cost")) or 0) for b, s_ in zip(rbets, sides) if s_ == "堅実")
                act_pct = a_kata / actual_total * 100
                dec_pct = d_kata / (d_kata + d_ana) * 100
                if abs(act_pct - dec_pct) > 10:
                    warn(f"races.csv [{rid}]: 堅実:穴の宣言 {dec_pct:.0f}% と実配分 {act_pct:.0f}% が10ポイント超乖離")

        # (6) 馬場の確定表記と notes の未確定表記の食い違い
        if r.get("going") and re.search(r"(未確定|暫定)", notes) and not decided:
            warn(f"races.csv [{rid}]: going={r.get('going')} を確定値で記録しつつ notes に未確定/暫定の記述あり（どちらかに揃える）")

        # (7) 一次ソース未確認のまま確定列に入った going の検出
        #     関屋記念2026で going=重 と記録したがJRA公式の発表馬場は不良だった事故への対策。
        #     notes に取得失敗系の語が残っているレースは、馬場を何で確定したかを
        #     `馬場ソース=` タグで明示させる（タグがあれば確認済みとみなす）。
        if r.get("going") and not tag(notes, "馬場ソース") \
                and re.search(r"(取得失敗|ブロック|据え置き|未確認)", notes):
            warn(f"races.csv [{rid}]: going={r.get('going')} が一次ソース未確認の疑い"
                 "（notesに取得失敗/ブロック等の記述あり）。"
                 "tools/jra_result.py で発表馬場を確認し notes に 馬場ソース= を付ける")

        # (8) 層2: `欠落理由=` の内容照合（2026-09-20 #設計・REASON_TAG_FROM 以降）
        check_reason_tags(rid, r, notes, rbets, preds_by_race.get(rid, []))

    # (9) 週予算（システム v3・月曜〜日曜の実購入合計）
    for monday, items in sorted(week_cost.items()):
        total = sum(c for _, c in items)
        if total > WEEK_BUDGET_CAP_V3 + 0.01:
            # ユーザー指示による超過は、週内のいずれかのレースの 逸脱= に「予算ガード」の事実記録があれば WARN
            #（旧1レース上限と同じ扱い・2026-12-13 #設計。記録の無い超過は ERROR のまま）
            recorded = monday in week_recorded
            (warn if recorded else err)(
                f"races.csv [{monday}週]: 実購入の合計 {total:.0f}円 が週上限 {WEEK_BUDGET_CAP_V3}円 を超過"
                f"（予算ガード・{' / '.join(f'{rid} {c:.0f}円' for rid, c in items)}"
                f"{'・逸脱= に記録あり' if recorded else ''}）")

    # ---- rules_master ----
    rule_ids = set()
    rule_dir = {}
    rule_scope = {}
    gate2_rules = set()
    for i, r in enumerate(rules, 2):
        rid = (r.get("rule_id") or "").strip()
        if rid in rule_ids:
            err(f"rules_master.csv 行{i}: rule_id 重複 [{rid}]")
        rule_ids.add(rid)
        if not VALID_STATUS.match((r.get("status") or "").strip()):
            err(f"rules_master.csv [{rid}]: 不正な status '{r.get('status')}'")
        d = (r.get("direction") or "").strip()
        rule_dir[rid] = d
        if d not in VALID_DIRECTION:
            err(f"rules_master.csv [{rid}]: 不正な direction '{d}'"
                f"（{'/'.join(sorted(VALID_DIRECTION))} のいずれか。capture 判定の入力・A-2）")
        sc = (r.get("scope") or "").strip()
        if sc not in VALID_SCOPE:
            err(f"rules_master.csv [{rid}]: 不正な scope '{sc}'"
                f"（{'/'.join(sorted(VALID_SCOPE))} のいずれか。ゲート②の対象行判定・T9）")
        st = (r.get("status") or "").strip()
        if st.startswith(("現行", "暫定")):
            rule_scope[rid] = sc
            if sc in GATE2_SCOPES or st.startswith("暫定"):
                gate2_rules.add(rid)

    # ---- rule_fires ----
    override_gated = set()   # R14 の followed=0 をゲート判定に掛けたレース（check_user_override_tags で二重に出さない）
    for i, f_ in enumerate(fires, 2):
        rid, rl = (f_.get("race_id") or "").strip(), (f_.get("rule_id") or "").strip()
        if rid not in race_by_id:
            err(f"rule_fires.csv 行{i}: 未知の race_id [{rid}]")
        if rl not in rule_ids:
            err(f"rule_fires.csv 行{i}: 台帳にない rule_id [{rl}]")
        for c in ("fired", "followed"):
            if (f_.get(c) or "") not in ("", "0", "1"):
                err(f"rule_fires.csv 行{i}: {c} は 0/1/空のみ")
        if (f_.get("outcome") or "") not in VALID_OUTCOMES:
            warn(f"rule_fires.csv 行{i}: 未知の outcome '{f_.get('outcome')}'")
        # --- A-2: capture（予測方向の当否）。outcome（損益寄与）と独立の第2軸 ---
        cap = (f_.get("capture") or "").strip()
        if cap not in VALID_CAPTURE:
            err(f"rule_fires.csv 行{i}: 不正な capture '{cap}'"
                f"（{'/'.join(x for x in sorted(VALID_CAPTURE) if x)} のいずれか）")
        d = rule_dir.get(rl, "")
        if d == NO_DIRECTION and cap and cap != "方向なし":
            warn(f"rule_fires.csv [{rid} {rl}]: direction={NO_DIRECTION} のルールに capture='{cap}'"
                 "（馬を指さないルールは capture=方向なし。判定は遵守率で行う）")
        if d and d != NO_DIRECTION and f_.get("fired") == "1" and not cap \
                and rid in race_by_id and race_by_id[rid].get("result_1st") \
                and (race_by_id[rid].get("date") or "") >= SCHEMA_V2_FROM:
            warn(f"rule_fires.csv [{rid} {rl}]: 結果確定済み・direction={d} なのに capture 未記入"
                 "（R19の降格/昇格判定の入力・振り返りV4で埋める）")
        # 鮮度: 参照した馬場宣言(as_of=)が確定馬場と食い違ったまま残っていないか
        if rid in race_by_id:
            as_of = tag(f_.get("notes") or "", "as_of")
            going = (race_by_id[rid].get("going") or "").strip()
            # as_of は「重(暫定)」「良(確定)」のように但し書きを伴うことがある。
            # 比較対象は馬場そのものなので、先頭の馬場語だけを取り出して突合する
            m_going = re.match(r"\s*(不良|稍重|重|良)", as_of or "")
            as_of_going = m_going.group(1) if m_going else as_of
            if as_of and going and as_of_going != going:
                warn(f"rule_fires.csv [{rid} {rl}]: as_of={as_of} が確定馬場 {going} と不一致（旧前提のnotesが残存）")
        # ゲートの本丸: followed=0 のまま買おうとしていないか。
        # 結果確定済みレースの違反は「記録された過去」であり outcome 列で追跡済み → スキップ
        # ユーザー本人の指示による R14 の印変更は、記録が揃えば WARN（gate_followed0・log/README.md「判断タグ」節）
        if (f_.get("fired") == "1" and f_.get("followed") == "0"
                and bets_by_race.get(rid)
                and rid in race_by_id
                and not race_by_id[rid].get("result_1st")):
            gate_followed0(rid, race_by_id[rid], preds_by_race.get(rid, []), f_)
            if rl in USER_OVERRIDE_RULES:
                override_gated.add(rid)

    # ---- ゲート②の網羅チェック（T9・scope列の実効化） ----
    # 指示v2 工程11：買い目確定直前に「買い目・配分・頭固定に作用する行＋status=暫定の全行」を
    # 再チェックする。どの行が該当するかを scope 列で固定し、rule_fires に記録が無い行を検出する。
    # 買い目のあるレース（＝実際に確定まで進んだレース）だけを対象にする。
    fired_by_race = defaultdict(set)
    for f_ in fires:
        fired_by_race[(f_.get("race_id") or "").strip()].add((f_.get("rule_id") or "").strip())
    for rid in sorted(bets_by_race):
        if rid in EXEMPT_RACES or rid not in race_by_id:
            continue
        # ルールは追加日以降にしか適用できない。レース日より後に生まれた行は対象外
        race_date = (race_by_id[rid].get("date") or "")
        target = {r["rule_id"].strip() for r in rules
                  if r["rule_id"].strip() in gate2_rules
                  and (r.get("added_date") or "9999") <= race_date}
        missing = sorted(target - fired_by_race.get(rid, set()))
        if missing:
            warn(f"rule_fires.csv [{rid}]: ゲート②の対象ルールに記録が無い {missing}"
                 "（scope=買い目/両方 と status=暫定 の行は買い目確定直前に再評価して記録する・指示v2工程11）")

    # ---- 遵守検証 K3（COMPLIANCE_FROM 以降・判断タグの事実照合） ----
    fires_by_race = defaultdict(list)
    for f_ in fires:
        fires_by_race[(f_.get("race_id") or "").strip()].append(f_)
    tp = None
    for rid, r in race_by_id.items():
        prows = preds_by_race.get(rid, [])
        if (r.get("date") or "") < COMPLIANCE_FROM or not prows:
            continue
        tp = tp or _load_tag_profile()
        expected = None
        path = tp.profile_path(r.get("date"), r.get("race_name")) if tp else None
        if path and os.path.exists(path):
            prof = tp.parse_profile(path)
            if prof["horses"]:
                expected = {(p.get("horse_no") or "").strip():
                            tp.expected_facts(prof, p.get("horse_no"), p.get("horse_name"))[0] for p in prows}
        if expected is None:
            warn(f"predictions.csv [{rid}]: プロファイル md を読めないので事実タグを突合できない"
                 f"（references/脚質認定_{r.get('date')}_{r.get('race_name')}.md）")
        check_compliance(rid, r, prows, bets_by_race.get(rid, []), fires_by_race.get(rid, []), expected)
        if (r.get("date") or "") >= R54_FROM and expected is not None and hasattr(tp, "weight_facts"):
            check_weight_term(rid, prows, prof, tp)

    # ---- ユーザー指示= の記録不備（ゲート判定に掛からなかったレース） ----
    for rid, r in race_by_id.items():
        check_user_override_tags(rid, r, preds_by_race.get(rid, []), fires_by_race.get(rid, []), override_gated)

    # ---- R40（KESHI_FROM 以降・✕ の 消し根拠=） ----
    for rid, r in race_by_id.items():
        check_keshi(rid, r, preds_by_race.get(rid, []))

    # ---- report ----
    print("=" * 60)
    print("■ validate.py 検証結果")
    print("=" * 60)
    for m in errors:
        print(f"[ERROR] {m}")
    for m in warns:
        print(f"[WARN]  {m}")
    print("-" * 60)
    print(f"ERROR {len(errors)}件 / WARN {len(warns)}件"
          + ("" if not EXEMPT_RACES else f"（バックフィル例外: {len(EXEMPT_RACES)}レース）"))
    if errors:
        print("→ ゲートFAIL級の不整合あり。修正するまで新規の印・買い目を確定しない")
        sys.exit(1)
    print("→ OK（構造チェック通過）")
    sys.exit(0)


if __name__ == "__main__":
    main()
