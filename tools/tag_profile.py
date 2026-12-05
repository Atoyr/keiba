#!/usr/bin/env python3
"""
tag_profile.py — predictions.csv の base_breakdown にプロファイル事実タグを付ける（ロードマップ v2 §11-3 K1）

  機械脚質=逃げ:r0.00:IQR0.04 / 距離帯経験=あり / 実距離経験=なし

機械脚質＝『脚質認定ルール.md』§3 の機械認定区分と r_med・IQR（小数2位）／
距離帯経験＝プロファイルの `当該距離帯経験=`（近5走に当該距離±200m の走があるか＝R38 の定義）／
実距離経験＝近5走に当該レース距離ちょうどの走があるか（ロードマップ §10-3 B6。R38 の判定には使わない）。
前走馬場差＝前走（5走距離帯= の先頭）の馬場と着順を、races.notes の `想定馬場=` の主シナリオ（先頭の馬場）と並べた記録専用タグ
（仮説38・第4回較正レビュー 2026-12-02）。`前走馬場差=稍重→良:2着` ／ 同じ馬場なら `前走馬場差=同:良:2着` ／
取れなければ `前走馬場差=取得失敗`。validate の事実照合（FACT_KEYS）には入れない。ベース点・印の判断には使わない。
斤量差・前走斤量差・斤量項＝R54（暫定・2026-12-05 #設計・ユーザー指示）。プロファイルの `斤量=` `前走斤量=` から機械で決める：
  `斤量差=+1.0:中央値57.0:最重量` ／ `前走斤量差=+1.0:57.0→58.0`（`対象外:海外` 等・`取得失敗`）／ `斤量項=-2.0`
  斤量項＝前走比（+2kg以上で−2・−2kg以下で+2）＋レース内最重量（最も重く、かつ中央値より重い馬で−2）を −2〜+2 に収めた値。
  validate.py が additive_breakdown の `斤量±X` と照合する（R54_FROM 以降）。値の正本は『競馬予想_評価ルール.md』第6-2項。

入力は `references/脚質認定_<日付>_<レース名>.md`（コミット済みの正本）だけで、`cache/` を読まない
（クラウドには cache/ が引き継がれず、validate の事実照合が動かなくなるため）。

**工程12 のログ追記後・validate の前に実行する。** 予想工程が「プロファイルに出ていた事実」と
食い違う判断（距離帯を未経験扱いにする等）を書いていないかを validate.py が照合するための入力で、
LLM が手で転記しない（手で書いた値は validate.py がプロファイル md と突き合わせて ERROR にする）。
プロファイルに馬番が無い／馬名が predictions.csv と一致しない馬は `取得失敗`（推測で埋めない）。

使い方:
  python3 tools/tag_profile.py --slug 2026_sprinters_stakes [--dry-run] [--profile <md>]
"""
import argparse
import csv
import io
import os
import re
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FACT_KEYS = ("機械脚質", "距離帯経験", "実距離経験")
FAILED = "取得失敗"
# 付け直しのときに既存タグを外す（` / キー=値` の単位。`当該距離帯経験=` は ` / ` の直後に来ないので巻き込まない）
WEIGHT_KEYS = ("斤量差", "前走斤量差", "斤量項")
TAG_RE = re.compile(r"\s*/\s*(?:%s)=[^/\s]*" % "|".join(FACT_KEYS + ("前走馬場差",) + WEIGHT_KEYS))
WEIGHT_RE = re.compile(r"(?<!前走)斤量=([0-9]+(?:\.[0-9]+)?)")
PREV_WEIGHT_RE = re.compile(r"前走斤量=(\S+)")
GOINGS = ("不良", "稍重", "重", "良")
ASSUMED_RE = re.compile(r"想定馬場=(不良|稍重|重|良)")

HEAD_RE = re.compile(r"^#(\d{1,2})\s+(.+?)\s*(?:[（(][^）)]*[）)])?\s*｜4角r\s*\[[^\]]*\]\s*r_med=(\S+)\s+IQR=(\S+)")
STYLE_RE = re.compile(r"機械=(未確定|逃げ|先行|差し|追込)")
RUN5_RE = re.compile(r"5走距離帯=(\S+)")
DIST_EXP_RE = re.compile(r"当該距離帯経験=(あり|なし)")
RACE_DIST_RE = re.compile(r"[芝ダ障]\s*(\d{3,4})\s*m")


def norm(s):
    return re.sub(r"\s+", "", s or "")


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def profile_path(date, race_name):
    return os.path.join(BASE, "references", f"脚質認定_{date}_{race_name}.md")


def parse_profile(path):
    """プロファイル md を {distance, horses{馬番: {...}}} に。build_profile.py の §6 書式が対象。"""
    lines = open(path, encoding="utf-8").read().splitlines()
    m = RACE_DIST_RE.search(lines[0]) if lines else None
    prof = {"distance": int(m.group(1)) if m else None, "horses": {}}
    cur = None
    for ln in lines:
        h = HEAD_RE.match(ln)
        if h:
            cur = {"name": h.group(2).strip(), "r_med": _num(h.group(3)), "iqr": _num(h.group(4)),
                   "style": None, "dists": None, "dist_exp": None, "last_run": None,
                   "weight": None, "prev_weight": None}
            prof["horses"][h.group(1)] = cur
            continue
        if cur is None:
            continue
        if ln.startswith("---") or ln.startswith("## "):
            cur = None
            continue
        if cur["style"] is None:
            s = STYLE_RE.search(ln)
            if s:
                cur["style"] = s.group(1)
        if cur["dists"] is None:
            r = RUN5_RE.search(ln)
            if r:
                cur["dists"] = [int(x.split(":")[0]) for x in r.group(1).split(";")
                                if x.split(":")[0].isdigit()]
                first = r.group(1).split(";")[0].split(":")
                if len(first) >= 3 and first[1] in GOINGS:
                    cur["last_run"] = (first[1], first[2])
        if cur["dist_exp"] is None:
            d = DIST_EXP_RE.search(ln)
            if d:
                cur["dist_exp"] = d.group(1)
        if cur["weight"] is None and "父=" in ln:
            w = WEIGHT_RE.search(ln)
            if w:
                cur["weight"] = float(w.group(1))
            pw = PREV_WEIGHT_RE.search(ln)
            cur["prev_weight"] = pw.group(1) if pw else None
    ws = sorted(h["weight"] for h in prof["horses"].values() if h["weight"] is not None)
    if ws:
        n = len(ws)
        prof["weight_median"] = ws[n // 2] if n % 2 else (ws[n // 2 - 1] + ws[n // 2]) / 2
        prof["weight_max"] = ws[-1]
    return prof


def _sg(x):
    return f"{x:+.1f}"


def weight_facts(h, prof):
    """R54（暫定）の事実タグと斤量項。md に無い値は 取得失敗（推測で埋めない）。"""
    if h is None or h.get("weight") is None or prof.get("weight_median") is None:
        return {"斤量差": FAILED, "前走斤量差": FAILED, "斤量項": "+0.0"}
    w, med, mx = h["weight"], prof["weight_median"], prof["weight_max"]
    top = (w == mx and mx > med)
    out = {"斤量差": f"{_sg(w - med)}:中央値{med:.1f}:{'最重量' if top else '-'}"}
    pv = h.get("prev_weight")
    diff = None
    if pv is None:
        out["前走斤量差"] = FAILED   # 2026-12-05 より前に作った md には 前走斤量= が無い
    elif pv.startswith("対象外") or pv == "なし":
        out["前走斤量差"] = pv if pv != "なし" else "対象外:初出走"
    else:
        try:
            p = float(pv)
            diff = w - p
            out["前走斤量差"] = f"{_sg(diff)}:{p:.1f}→{w:.1f}"
        except ValueError:
            out["前走斤量差"] = FAILED
    term = (-2.0 if diff is not None and diff >= 2 else 2.0 if diff is not None and diff <= -2 else 0.0)
    term += -2.0 if top else 0.0
    out["斤量項"] = _sg(max(-2.0, min(2.0, term)))
    return out


def facts_for(h, distance):
    """1頭ぶんの事実タグ {キー: 値}。md に無い項は 取得失敗（推測で埋めない）。"""
    if h is None:
        return {k: FAILED for k in FACT_KEYS}
    r = f"r{h['r_med']:.2f}" if h["r_med"] is not None else "r不明"
    q = f"IQR{h['iqr']:.2f}" if h["iqr"] is not None else "IQR不明"
    out = {"機械脚質": f"{h['style']}:{r}:{q}" if h["style"] else FAILED}
    out["距離帯経験"] = h["dist_exp"] or FAILED
    if h["dists"] is None or not distance:
        out["実距離経験"] = FAILED
    else:
        out["実距離経験"] = "あり" if distance in h["dists"] else "なし"
    return out


def going_diff(h, assumed):
    """前走馬場差（記録専用・仮説38）。前走の馬場・着順と当日の想定馬場（主シナリオ）を並べる。"""
    if h is None or not h.get("last_run") or not assumed:
        return FAILED
    g, place = h["last_run"]
    return f"同:{g}:{place}" if g == assumed else f"{g}→{assumed}:{place}"


def facts_str(f):
    return " / ".join(f"{k}={f[k]}" for k in FACT_KEYS)


def read_facts(bb):
    """base_breakdown から事実タグを {キー: 値} で取り出す（無いキーは含めない）。"""
    out = {}
    for k in FACT_KEYS:
        m = re.search(r"(?:^|/\s*)%s=([^/\s]+)" % k, bb or "")
        if m:
            out[k] = m.group(1)
    return out


def expected_facts(prof, horse_no, horse_name):
    """predictions.csv の1行に付くべき事実タグと、取得失敗にした理由。"""
    h = prof["horses"].get(str(horse_no).strip())
    if h is None:
        return facts_for(None, None), "プロファイルに馬番なし"
    if norm(h["name"]) != norm(horse_name):
        return facts_for(None, None), f"馬名不一致（プロファイル={h['name']}）"
    return facts_for(h, prof["distance"]), ""


def main():
    ap = argparse.ArgumentParser(description="predictions.csv にプロファイル事実タグを付ける（§11-3 K1）")
    ap.add_argument("--slug", required=True, help="log/races.csv の race_id")
    ap.add_argument("--profile", help="プロファイル md のパス（省略時は races.csv の date と race_name から決める）")
    ap.add_argument("--dry-run", action="store_true", help="書き込まずに表示だけ")
    a = ap.parse_args()

    races = {r["race_id"]: r for r in csv.DictReader(open(os.path.join(BASE, "log", "races.csv"), encoding="utf-8"))}
    race = races.get(a.slug)
    if race is None:
        sys.exit(f"[ERROR] log/races.csv に {a.slug} の行が無い（工程12 のログ追記後に実行する）")
    path = a.profile or profile_path(race["date"], race["race_name"])
    if not os.path.exists(path):
        sys.exit(f"[取得失敗] {path} が無い（#収録 <レース名> 種別:出走馬プロファイル が先。--profile で指定も可）")
    prof = parse_profile(path)
    if not prof["horses"]:
        sys.exit(f"[取得失敗] {path} から馬を読み取れない（build_profile.py の §6 書式でない・または枠順未確定の仮番）")
    m = re.search(r"(\d{3,4})", race.get("course") or "")
    if prof["distance"] and m and int(m.group(1)) != prof["distance"]:
        sys.exit(f"[ERROR] 距離が食い違う：races.csv course={race['course']} ／ プロファイル {prof['distance']}m（別レースの md を読んでいる）")

    am = ASSUMED_RE.search(race.get("notes") or "")
    assumed = am.group(1) if am else None
    pp = os.path.join(BASE, "log", "predictions.csv")
    raw = open(pp, encoding="utf-8", newline="").read()
    nl = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(nl)
    header = next(csv.reader([lines[0]]))
    out, n = [], 0
    for ln in lines:
        if not ln.startswith(a.slug + ","):
            out.append(ln)
            continue
        vals = next(csv.reader([ln]))
        if len(vals) != len(header):
            sys.exit(f"[ERROR] predictions.csv の {a.slug} 行を1行として読めない（列数 {len(vals)}≠{len(header)}）")
        rec = dict(zip(header, vals))
        f, why = expected_facts(prof, rec["horse_no"], rec["horse_name"])
        h = prof["horses"].get(str(rec["horse_no"]).strip())
        if h is not None and norm(h["name"]) != norm(rec["horse_name"]):
            h = None
        gd = going_diff(h, assumed)
        wf = weight_facts(h, prof)
        ws = " / ".join(f"{k}={wf[k]}" for k in WEIGHT_KEYS)
        rec["base_breakdown"] = (TAG_RE.sub("", rec["base_breakdown"]) + " / " + facts_str(f)
                                 + f" / 前走馬場差={gd} / {ws}")
        buf = io.StringIO()
        csv.writer(buf, lineterminator="").writerow([rec[k] for k in header])
        out.append(buf.getvalue())
        n += 1
        print(f"#{rec['horse_no']:>2} {rec['horse_name']}: {facts_str(f)} / 前走馬場差={gd} / {ws}" + (f"（{why}）" if why else ""))
    if n == 0:
        sys.exit(f"[ERROR] predictions.csv に {a.slug} の行が無い")
    if a.dry_run:
        print("（--dry-run のため書き込みなし）")
        return
    with open(pp, "w", encoding="utf-8", newline="") as fh:
        fh.write(nl.join(out))
    print(f"→ {pp} の {n} 行に事実タグを付与（validate.py で確認）")


if __name__ == "__main__":
    main()
