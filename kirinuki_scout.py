#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kirinuki-scout v0.4 — 配信アーカイブ見どころ検出ツール

YouTube の配信アーカイブから、切り抜き候補になる「盛り上がった場面」を
チャット（ライブチャットのリプレイ）のコメント密度から自動検出する。

特徴：単に候補を出すだけでなく、密度が平均並みしかない場合は
「明確な見どころ候補なし」と正直に判定する。

v0.2 追加：笑い系（草・ｗ・笑 など）／驚き・スゴ系（うま・えぐ・つよ など）の
ワードを分けて集計し、--mode で「総合／笑いどころ／驚きどころ」を切り替えられる。
判定に使うワードは keywords.txt で自由に編集できる。

v0.3 追加：--search で自動生成字幕（既定 ja）から配信者が発した言葉を検索。
チャットの盛り上がり候補と近い箇所には「★チャットも反応」を付ける。
チャットが少ない小規模配信ではこの字幕検索が主力になる。

v0.4 追加：--report で 1 枚の HTML レポートを出力。コメント密度の折れ線に
平均線・見どころ候補のハイライト・笑い/驚きワードを重ねて表示し、
点をクリックすると該当時刻の YouTube が開く（グラフは Chart.js を使用）。

使い方（Windows では python ではなく py ランチャー推奨）：
    py kirinuki_scout.py https://www.youtube.com/watch?v=XXXXXXXX
    py kirinuki_scout.py URL --mode laugh       # 笑いどころ順で表示
    py kirinuki_scout.py URL --mode surprise    # 驚き・スゴどころ順で表示
    py kirinuki_scout.py URL --search ケンタ     # 「ケンタ」と言った場面を検索
    py kirinuki_scout.py URL --report           # グラフ付きHTMLレポートを出力
    py kirinuki_scout.py URL --threshold 1.5 --min-count 3   # 小規模配信向けに緩める

依存：標準ライブラリのみ。yt-dlp は外部コマンドとして呼び出す
      （未インストールなら:  py -m pip install yt-dlp ）。
動画本体はダウンロードしない（チャットログの JSON だけ取得する）。
"""

import argparse
import csv
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile


# ----------------------------------------------------------------------
# 小さなユーティリティ
# ----------------------------------------------------------------------

def hms(total_seconds):
    """秒数を h:mm:ss（時間が0なら m:ss）の文字列にする。"""
    total_seconds = int(total_seconds)
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def extract_video_id(url):
    """
    YouTube の各種 URL 形式から動画IDを取り出す。
    対応：watch?v=ID / youtu.be/ID / /live/ID / /embed/ID、
    さらに11文字のIDそのものを渡された場合も許容する。
    """
    patterns = [
        r"[?&]v=([A-Za-z0-9_-]{11})",       # watch?v=ID
        r"youtu\.be/([A-Za-z0-9_-]{11})",    # 短縮URL
        r"/live/([A-Za-z0-9_-]{11})",        # ライブURL
        r"/embed/([A-Za-z0-9_-]{11})",       # 埋め込みURL
        r"/shorts/([A-Za-z0-9_-]{11})",      # ショート（念のため）
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    # URL ではなく ID 単体を渡された場合
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url):
        return url
    return None


def ytdlp_base_command():
    """
    yt-dlp を呼び出すためのコマンド先頭部分を返す。
    優先順位：
      1) 配布用に同梱した yt-dlp.exe（PyInstaller の展開先／実行ファイルと同じ場所）
      2) PATH 上の yt-dlp
      3) 現在の Python にインストール済みの yt_dlp モジュール
    どれも無ければ None を返す。
    """
    # 1) 同梱の yt-dlp.exe を最優先（配布exeで Python 未インストール環境でも動くように）
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)          # PyInstaller onefile の展開先
    if meipass:
        candidates.append(os.path.join(meipass, "yt-dlp.exe"))
    if getattr(sys, "frozen", False):                 # exe と同じフォルダ
        candidates.append(os.path.join(os.path.dirname(sys.executable), "yt-dlp.exe"))
    else:                                             # スクリプトと同じフォルダ
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "yt-dlp.exe"))
    for c in candidates:
        if os.path.exists(c):
            return [c]

    # 2) PATH 上の yt-dlp
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]

    # 3) モジュールとしてインストールされているか（配布exeでは使わない）
    if not getattr(sys, "frozen", False):
        try:
            import yt_dlp  # noqa: F401
            return [sys.executable, "-m", "yt_dlp"]
        except Exception:
            pass
    return None


# ----------------------------------------------------------------------
# キーワード判定（v0.2：笑い系／驚き・スゴ系）
# ----------------------------------------------------------------------

# keywords.txt が無い場合に書き出すデフォルト内容
DEFAULT_KEYWORDS_TEXT = """\
# kirinuki-scout キーワード設定ファイル
# ・「#」で始まる行はコメント、空行は無視されます。
# ・[laugh]（笑い系）と [surprise]（驚き・スゴ系）の2グループに分けて書きます。
# ・1行につき1キーワード。コメント本文にその文字が含まれれば、そのコメントを
#   そのグループの1票として数えます（同じコメントで複数ヒットしても1票）。
# ・特殊表記「w2」＝ 半角 w または全角 ｗ が2文字以上連続（例：ｗｗ, www）。
#   単独の w は英単語に紛れて誤検出するため数えません。

[laugh]
草
笑
w2
わろ
くさ
かわいい

[surprise]
うま
えぐ
つよ
すご
やば
！？
は？
"""


def load_keywords(path):
    """
    キーワード設定ファイルを読み込み、{'laugh': [...], 'surprise': [...]} を返す。
    ファイルが無ければデフォルト内容を書き出してから、それを使う。
    """
    if not os.path.exists(path):
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(DEFAULT_KEYWORDS_TEXT)
            print(f"キーワード設定ファイルを新規作成しました：{path}")
        except OSError:
            pass  # 書き出せなくてもデフォルト内容で動かす

    text = DEFAULT_KEYWORDS_TEXT
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            pass

    groups = {"laugh": [], "surprise": []}
    current = "laugh"
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        low = line.lower()
        if low in ("[laugh]", "[surprise]"):
            current = low.strip("[]")
            continue
        groups[current].append(line)
    return groups


def build_matchers(groups):
    """
    グループごとに、本文がそのグループのキーワードを含むか判定する
    正規表現を用意する。戻り値：{'laugh': 正規表現 or None, 'surprise': ...}。
    """
    matchers = {}
    for name, words in groups.items():
        parts = []
        for w in words:
            if w.lower() == "w2":
                # 半角/全角の w が2連続以上
                parts.append(r"[wｗ]{2,}")
            else:
                parts.append(re.escape(w))
        matchers[name] = re.compile("|".join(parts)) if parts else None
    return matchers


# ----------------------------------------------------------------------
# チャットログの取得
# ----------------------------------------------------------------------

def fetch_live_chat(url, tmpdir, quiet=False):
    """
    yt-dlp を使ってライブチャットのリプレイを JSON で取得する。
    成功したら .live_chat.json のパスを返す。
    取得できなかった場合は None を返す（呼び出し側で理由を判定する）。
    quiet=True のときは進捗・失敗メッセージを出さない（検索時の裏取得用）。
    """
    base = ytdlp_base_command()
    if base is None:
        print("エラー：yt-dlp が見つかりませんでした。")
        print("次のコマンドでインストールしてください：")
        print("    py -m pip install yt-dlp")
        sys.exit(1)

    # 動画本体は落とさず、ライブチャットの字幕（リプレイ）だけを取得する
    cmd = base + [
        "--skip-download",
        "--write-subs",
        "--sub-langs", "live_chat",
        "-o", "%(id)s.%(ext)s",
        url,
    ]
    if not quiet:
        print("チャットログを取得中です（動画本体はダウンロードしません）...")
    try:
        proc = subprocess.run(
            cmd,
            cwd=tmpdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        print("エラー：yt-dlp の実行に失敗しました。インストール状況を確認してください。")
        print("    py -m pip install yt-dlp")
        sys.exit(1)

    # 取得したファイルを探す
    files = glob.glob(os.path.join(tmpdir, "*.live_chat.json"))
    if files:
        return files[0]

    if quiet:
        return None
    # ファイルが無い場合は yt-dlp の出力から理由を推測して表示する
    stderr = (proc.stderr or "").strip()
    print("\nチャットログを取得できませんでした。")
    if stderr:
        # yt-dlp のエラー行だけ抜き出して参考表示（長すぎる場合は末尾数行）
        lines = [ln for ln in stderr.splitlines() if ln.strip()]
        tail = lines[-5:] if len(lines) > 5 else lines
        print("yt-dlp からのメッセージ（参考）：")
        for ln in tail:
            print("  " + ln)
    return None


# ----------------------------------------------------------------------
# live_chat.json のパース
# ----------------------------------------------------------------------

def runs_to_text(message):
    """
    liveChatTextMessageRenderer の message.runs を1つの文字列に復元する。
    通常テキストと絵文字（ショートカット）を連結する。
    ※v0.1 では件数だけ使うが、v0.2 の笑いワード判定のために本文も取っておく。
    """
    if not message:
        return ""
    parts = []
    for run in message.get("runs", []):
        if "text" in run:
            parts.append(run["text"])
        elif "emoji" in run:
            emoji = run["emoji"]
            shortcuts = emoji.get("shortcuts")
            if shortcuts:
                parts.append(shortcuts[0])
            else:
                parts.append(emoji.get("emojiId", ""))
    return "".join(parts)


def parse_live_chat(path):
    """
    live_chat.json（JSON Lines 形式）を読み、
    (経過秒数, 本文) のタプルのリストを返す。
    """
    events = []
    # 対象とするメッセージ系 renderer（テキスト・スパチャ・メンバー加入など）
    message_renderers = (
        "liveChatTextMessageRenderer",
        "liveChatPaidMessageRenderer",
        "liveChatPaidStickerRenderer",
        "liveChatMembershipItemRenderer",
    )
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            replay = obj.get("replayChatItemAction")
            if not replay:
                continue

            # 配信開始からの経過ミリ秒
            offset_ms = replay.get("videoOffsetTimeMsec")
            if offset_ms is None:
                continue
            try:
                offset_sec = int(offset_ms) / 1000.0
            except (TypeError, ValueError):
                continue
            if offset_sec < 0:
                continue

            for action in replay.get("actions", []):
                add = action.get("addChatItemAction")
                if not add:
                    continue
                item = add.get("item", {})
                text = ""
                matched = False
                for rkey in message_renderers:
                    if rkey in item:
                        matched = True
                        renderer = item[rkey]
                        text = runs_to_text(renderer.get("message"))
                        break
                if matched:
                    events.append((offset_sec, text))
    return events


# ----------------------------------------------------------------------
# 字幕（自動生成）の取得・パース・検索（v0.3）
# ----------------------------------------------------------------------

def fetch_auto_subs(url, tmpdir, lang="ja"):
    """
    yt-dlp で自動生成字幕（指定言語）を json3 形式で取得する。
    成功したら .json3 ファイルのパスを返す。無ければ None。
    """
    base = ytdlp_base_command()
    if base is None:
        print("エラー：yt-dlp が見つかりませんでした。")
        print("    py -m pip install yt-dlp")
        sys.exit(1)

    cmd = base + [
        "--skip-download",
        "--write-auto-subs",
        "--sub-langs", lang,
        "--sub-format", "json3",
        "-o", "%(id)s.%(ext)s",
        url,
    ]
    print(f"字幕（自動生成・{lang}）を取得中です...")
    try:
        subprocess.run(
            cmd, cwd=tmpdir, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        print("エラー：yt-dlp の実行に失敗しました。")
        sys.exit(1)

    files = glob.glob(os.path.join(tmpdir, "*.json3"))
    return files[0] if files else None


def parse_json3_subs(path):
    """
    json3 形式の字幕をパースし、(開始秒, テキスト行) のリストを時刻順で返す。
    自動生成字幕は同じ発話が少しずつ増えながら何度も出る（ローリング表示）ため、
    ここでは各イベントの表示テキストをそのまま行として取り出す（重複は検索側で統合）。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    lines = []
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        text = "".join(s.get("utf8", "") for s in segs)
        text = text.replace("\n", " ").strip()
        if not text:
            continue
        start_ms = ev.get("tStartMs", 0)
        lines.append((start_ms / 1000.0, text))
    lines.sort(key=lambda x: x[0])
    return lines


def search_subs(lines, keyword, merge_window_sec=15):
    """
    字幕行からキーワードを含む箇所を探す。
    ローリング表示による重複を避けるため、代表時刻から merge_window_sec 秒以内の
    後続ヒットは同じ発話とみなして1つにまとめる。
    戻り値：[(開始秒, 代表テキスト), ...]（時刻順）。
    """
    hits = [(t, txt) for (t, txt) in lines if keyword in txt]
    merged = []
    last_t = None
    for t, txt in hits:
        if last_t is not None and (t - last_t) <= merge_window_sec:
            continue  # 直前の代表と近い＝同一発話の重複としてスキップ
        merged.append((t, txt))
        last_t = t
    return merged


# ----------------------------------------------------------------------
# ビン集計と見どころ判定
# ----------------------------------------------------------------------

def build_bins(events, bin_sec, matchers=None):
    """
    イベント（経過秒, 本文）を bin_sec 秒ごとのビンに集計する。
    戻り値：(総件数dict, 笑い件数dict, 驚き件数dict, 最大ビン番号)。
    matchers が None のときは笑い・驚きはすべて 0 になる（v0.1 相当）。
    """
    counts = {}
    laugh = {}
    surprise = {}
    max_bin = 0
    laugh_re = matchers.get("laugh") if matchers else None
    surprise_re = matchers.get("surprise") if matchers else None
    for offset_sec, text in events:
        b = int(offset_sec // bin_sec)
        counts[b] = counts.get(b, 0) + 1
        if b > max_bin:
            max_bin = b
        if laugh_re and laugh_re.search(text):
            laugh[b] = laugh.get(b, 0) + 1
        if surprise_re and surprise_re.search(text):
            surprise[b] = surprise.get(b, 0) + 1
    return counts, laugh, surprise, max_bin


def detect_peaks(counts, max_bin, avg, multiplier, min_count):
    """
    見どころ（山）となるビンを抽出する。
    条件：件数 >= 平均 * multiplier かつ 件数 >= min_count。
    戻り値：[(ビン番号, 件数), ...]（件数の降順）。
    """
    threshold = avg * multiplier
    peaks = []
    for b in range(0, max_bin + 1):
        c = counts.get(b, 0)
        if c >= threshold and c >= min_count:
            peaks.append((b, c))
    peaks.sort(key=lambda x: x[1], reverse=True)
    return peaks


def merge_nearby(peaks, bin_sec, merge_window_sec=30):
    """
    近接する候補ビンを1つにまとめる。
    時刻順に並べ、隣との間隔が merge_window_sec 以内なら同じクラスタとし、
    クラスタ内で最も件数の多いビンを代表とする。
    戻り値：[(代表ビン番号, 代表件数), ...]（件数の降順）。
    """
    if not peaks:
        return []
    # 時刻（ビン番号）順に並べる
    by_time = sorted(peaks, key=lambda x: x[0])
    clusters = []
    current = [by_time[0]]
    for b, c in by_time[1:]:
        prev_b = current[-1][0]
        # ビン番号の差を秒に直して判定
        if (b - prev_b) * bin_sec <= merge_window_sec:
            current.append((b, c))
        else:
            clusters.append(current)
            current = [(b, c)]
    clusters.append(current)

    # 各クラスタの代表（最大件数のビン）を選ぶ
    reps = []
    for cluster in clusters:
        rep = max(cluster, key=lambda x: x[1])
        reps.append(rep)
    reps.sort(key=lambda x: x[1], reverse=True)
    return reps


# ----------------------------------------------------------------------
# 出力
# ----------------------------------------------------------------------

def make_url(video_id, sec, lead=20):
    """候補時刻の lead 秒前に飛ぶ YouTube リンクを作る。"""
    t = max(0, int(sec) - lead)
    return f"https://youtu.be/{video_id}?t={t}"


def print_candidates(title, reps, bin_sec, avg, video_id, top_n, label="コメント密度"):
    """候補一覧をコンソールに表示する。label は指標名（コメント密度／笑いワード等）。"""
    print(f"=== {title} ===")
    for i, (b, c) in enumerate(reps[:top_n], start=1):
        sec = b * bin_sec
        ratio = (c / avg) if avg > 0 else 0.0
        url = make_url(video_id, sec)
        print(
            f"{i:2d}. {hms(sec)}  "
            f"{label} {c}件/{bin_sec}秒 "
            f"（平均の{ratio:.1f}倍） {url}"
        )


def write_csv(path, counts, laugh, surprise, max_bin, bin_sec, avg, video_id):
    """全ビンのスコアを CSV に書き出す（Excel 対策で UTF-8 BOM）。"""
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "ビン開始秒", "時刻(h:mm:ss)", "コメント件数", "平均比",
            "笑いワード件数", "驚きワード件数", "笑い率", "驚き率", "URL",
        ])
        for b in range(0, max_bin + 1):
            sec = b * bin_sec
            c = counts.get(b, 0)
            lc = laugh.get(b, 0)
            sc = surprise.get(b, 0)
            ratio = (c / avg) if avg > 0 else 0.0
            lrate = (lc / c) if c > 0 else 0.0
            srate = (sc / c) if c > 0 else 0.0
            writer.writerow([
                sec, hms(sec), c, f"{ratio:.2f}",
                lc, sc, f"{lrate:.2f}", f"{srate:.2f}",
                make_url(video_id, sec),
            ])


# ----------------------------------------------------------------------
# HTMLレポート生成（v0.4）
# ----------------------------------------------------------------------

# レポートのひな形。__XXX__ の部分を Python 側で埋める。
# グラフ描画は Chart.js（CDN）を使うので、閲覧にはネット接続が必要。
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>kirinuki-scout レポート __VIDEO_ID__</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
  body { font-family: "Segoe UI", "Meiryo", sans-serif; margin: 24px; color: #1f2937; }
  h1 { font-size: 20px; }
  .meta { color: #6b7280; font-size: 13px; margin-bottom: 16px; }
  .chart-box { position: relative; height: 420px; margin-bottom: 8px; }
  .hint { color: #6b7280; font-size: 12px; margin-bottom: 24px; }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { border: 1px solid #e5e7eb; padding: 6px 10px; text-align: center; }
  th { background: #f9fafb; }
  tr:hover { background: #fef2f2; }
  a { color: #2563eb; text-decoration: none; }
  a:hover { text-decoration: underline; }
</style>
</head>
<body>
<h1>kirinuki-scout 見どころレポート</h1>
<div class="meta">__META__</div>
<div class="chart-box"><canvas id="chart"></canvas></div>
<div class="hint">◆ グラフ上の点をクリックすると、その時刻の20秒前から YouTube が開きます。
赤い大きな点が「見どころ候補」です。</div>
<h2 style="font-size:16px;">見どころ候補一覧</h2>
<table>
<thead><tr><th>#</th><th>時刻</th><th>コメント密度</th><th>平均比</th>
<th>笑い</th><th>驚き</th><th>リンク</th></tr></thead>
<tbody>
__TABLE__
</tbody>
</table>
<script>
const VIDEO_ID = "__VIDEO_ID__";
const BIN = __BIN__;
const AVG = __AVG__;
const MAXX = __MAXX__;
const comments = __COMMENTS__;
const laughs = __LAUGH__;
const surprises = __SURPRISE__;
const peaks = __PEAKS__;

function hms(s){ s=Math.round(s); const h=Math.floor(s/3600),
  m=Math.floor(s%3600/60), x=s%60;
  return (h>0? h+":"+String(m).padStart(2,"0") : m)+":"+String(x).padStart(2,"0"); }
function urlAt(sec){ return "https://youtu.be/"+VIDEO_ID+"?t="+Math.max(0, Math.round(sec)-20); }

const chart = new Chart(document.getElementById("chart"), {
  type: "line",
  data: { datasets: [
    { label:"コメント密度", data: comments, borderColor:"#3b82f6",
      backgroundColor:"#3b82f6", pointRadius:0, borderWidth:1.2, tension:0.2 },
    { label:"笑いワード", data: laughs, borderColor:"#f59e0b",
      backgroundColor:"#f59e0b", pointRadius:0, borderWidth:1, tension:0.2 },
    { label:"驚きワード", data: surprises, borderColor:"#10b981",
      backgroundColor:"#10b981", pointRadius:0, borderWidth:1, tension:0.2 },
    { label:"平均("+AVG.toFixed(1)+")", data:[{x:0,y:AVG},{x:MAXX,y:AVG}],
      borderColor:"#9ca3af", borderDash:[6,4], pointRadius:0, borderWidth:1 },
    { label:"見どころ候補", data: peaks, type:"scatter",
      borderColor:"#ef4444", backgroundColor:"#ef4444",
      pointRadius:6, pointHoverRadius:9 },
  ]},
  options: {
    maintainAspectRatio: false,
    interaction: { mode:"nearest", intersect:false },
    scales: {
      x: { type:"linear", min:0, max:MAXX,
           title:{display:true, text:"配信時間"},
           ticks:{ callback:(v)=>hms(v) } },
      y: { beginAtZero:true, title:{display:true, text:"件数 / "+BIN+"秒"} }
    },
    plugins: {
      tooltip: { callbacks: { title:(items)=> hms(items[0].parsed.x) } }
    },
    onClick: (e)=>{
      const pts = chart.getElementsAtEventForMode(e, "nearest",
        {intersect:false}, true);
      if(pts.length){
        const d = chart.data.datasets[pts[0].datasetIndex].data[pts[0].index];
        if(d && typeof d.x === "number"){ window.open(urlAt(d.x), "_blank"); }
      }
    }
  }
});
</script>
</body>
</html>
"""


def generate_html_report(path, counts, laugh, surprise, max_bin, bin_sec,
                         avg, reps, video_id, top_n, meta_text):
    """
    解析結果を 1 枚の HTML レポートにまとめて書き出す。
    折れ線（コメント密度／笑い／驚き）＋平均線＋見どころ候補のハイライト、
    下部に候補一覧テーブルを含む。
    """
    def series(d):
        return [{"x": b * bin_sec, "y": d.get(b, 0)} for b in range(max_bin + 1)]

    comments = series(counts)
    laughs = series(laugh)
    surprises = series(surprise)
    peaks = [{"x": b * bin_sec, "y": c} for (b, c) in reps[:top_n]]

    # 候補一覧テーブルの行を組み立てる
    rows = []
    for i, (b, c) in enumerate(reps[:top_n], start=1):
        sec = b * bin_sec
        ratio = (c / avg) if avg > 0 else 0.0
        lc = laugh.get(b, 0)
        sc = surprise.get(b, 0)
        url = make_url(video_id, sec)
        rows.append(
            f"<tr><td>{i}</td><td>{hms(sec)}</td><td>{c}件/{bin_sec}秒</td>"
            f"<td>{ratio:.1f}倍</td><td>{lc}</td><td>{sc}</td>"
            f"<td><a href='{url}' target='_blank'>開く</a></td></tr>"
        )
    table_html = "\n".join(rows)

    html = HTML_TEMPLATE
    replacements = {
        "__VIDEO_ID__": video_id,
        "__BIN__": str(bin_sec),
        "__AVG__": f"{avg:.4f}",
        "__MAXX__": str(max_bin * bin_sec),
        "__COMMENTS__": json.dumps(comments, ensure_ascii=False),
        "__LAUGH__": json.dumps(laughs, ensure_ascii=False),
        "__SURPRISE__": json.dumps(surprises, ensure_ascii=False),
        "__PEAKS__": json.dumps(peaks, ensure_ascii=False),
        "__TABLE__": table_html,
        "__META__": meta_text,
    }
    for key, val in replacements.items():
        html = html.replace(key, val)

    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


# ----------------------------------------------------------------------
# 字幕キーワード検索モード（v0.3）
# ----------------------------------------------------------------------

def compute_chat_peak_seconds(url, tmpdir, args):
    """
    相互参照用に、チャットの盛り上がり候補の時刻（秒）リストを best-effort で返す。
    チャットが取れない配信では空リストを返す（エラーにはしない）。
    """
    chat_path = fetch_live_chat(url, tmpdir, quiet=True)
    if not chat_path:
        return []
    events = parse_live_chat(chat_path)
    if not events:
        return []
    counts, _laugh, _surprise, max_bin = build_bins(events, args.bin_sec)
    num_bins = max_bin + 1
    avg = len(events) / num_bins if num_bins > 0 else 0.0
    peaks = detect_peaks(counts, max_bin, avg, args.threshold, args.min_count)
    reps = merge_nearby(peaks, args.bin_sec)
    return [b * args.bin_sec for (b, _c) in reps]


def do_search(args, video_id):
    """字幕キーワード検索モードの本体。"""
    keyword = args.search
    near_sec = 30       # チャット候補と「近い」とみなす秒数
    search_lead = 10    # リンクは発言時刻の何秒前に飛ばすか

    with tempfile.TemporaryDirectory() as tmpdir:
        sub_path = fetch_auto_subs(args.url, tmpdir, lang=args.sub_lang)
        if sub_path is None:
            print(f"\n⚠ この動画には自動生成字幕（{args.sub_lang}）が見つかりませんでした。")
            print("（字幕が無効、まだ生成されていない、または言語が違う可能性があります）")
            print("別言語を試す例： --sub-lang en")
            sys.exit(0)

        lines = parse_json3_subs(sub_path)
        # 相互参照用にチャット盛り上がりも裏で取得（取れなくてもOK）
        peak_secs = compute_chat_peak_seconds(args.url, tmpdir, args)

    hits = search_subs(lines, keyword)

    print()
    print(f"字幕の行数：{len(lines)} 行")
    print(f"キーワード「{keyword}」の検出：{len(hits)} 箇所")
    if peak_secs:
        print(f"（チャット盛り上がり候補 {len(peak_secs)} 箇所と照合します）")
    print()

    if not hits:
        print("→ 見つかりませんでした。ひらがな/カタカナ/別の言い回しでも試してみてください。")
        return

    print(f"=== 「{keyword}」を発した箇所 ===")
    rows = []
    for i, (t, txt) in enumerate(hits, start=1):
        reacted = bool(peak_secs) and any(abs(t - ps) <= near_sec for ps in peak_secs)
        mark = "  ★チャットも反応" if reacted else ""
        url = make_url(video_id, t, lead=search_lead)
        snippet = txt if len(txt) <= 45 else txt[:45] + "…"
        print(f"{i:2d}. {hms(t)}  {url}{mark}")
        print(f"      « {snippet} »")
        rows.append([int(t), hms(t), txt, "★" if reacted else "", url])

    # 検索結果を CSV に出力
    os.makedirs(os.path.abspath(args.outdir), exist_ok=True)
    csv_path = os.path.join(os.path.abspath(args.outdir),
                            f"result_{video_id}_search.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["秒", "時刻(h:mm:ss)", "字幕テキスト", "チャット反応", "URL"])
        writer.writerows(rows)
    print()
    print(f"検索結果を CSV に出力しました：{csv_path}")


# ----------------------------------------------------------------------
# メイン
# ----------------------------------------------------------------------

def main():
    # keywords.txt はスクリプトと同じフォルダを既定にする
    default_keywords = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "keywords.txt"
    )

    parser = argparse.ArgumentParser(
        description="配信アーカイブ見どころ検出ツール kirinuki-scout v0.4",
    )
    parser.add_argument(
        "url", nargs="?",
        help="YouTube 動画（配信アーカイブ）の URL（省略すると後から入力を求めます）",
    )
    parser.add_argument(
        "--threshold", type=float, default=2.0,
        help="山と判定する平均比の倍率（既定 2.0。小規模配信は 1.5 など）",
    )
    parser.add_argument(
        "--min-count", type=int, default=5,
        help="山と判定する1ビンあたりの最低件数（既定 5）",
    )
    parser.add_argument(
        "--bin", type=int, default=10, dest="bin_sec",
        help="集計するビンの秒数（既定 10 秒）",
    )
    parser.add_argument(
        "--top", type=int, default=10,
        help="表示する候補の最大数（既定 10）",
    )
    parser.add_argument(
        "--outdir", default=".",
        help="CSV の出力先フォルダ（既定：カレントディレクトリ）",
    )
    parser.add_argument(
        "--mode", choices=["overall", "laugh", "surprise"], default="overall",
        help="表示する順位付け： overall=総合盛り上がり(既定) / "
             "laugh=笑いどころ / surprise=驚き・スゴどころ",
    )
    parser.add_argument(
        "--keywords", default=default_keywords,
        help="笑い/驚きワードの設定ファイル（既定：スクリプトと同じ場所の keywords.txt）",
    )
    parser.add_argument(
        "--keep-json", action="store_true",
        help="取得した live_chat.json を消さずに残す（デバッグ用）",
    )
    parser.add_argument(
        "--search",
        help="字幕キーワード検索：配信者がその言葉を発した時刻を一覧表示する",
    )
    parser.add_argument(
        "--sub-lang", default="ja",
        help="検索する字幕の言語（既定 ja。英語配信なら en など）",
    )
    parser.add_argument(
        "--report", action="store_true",
        help="グラフ付きHTMLレポート（result_<動画ID>.html）も出力する",
    )

    args = parser.parse_args()

    # URL が引数で渡されなかった場合は、その場で入力を求める。
    # （& を含む URL でもクォート不要。ダブルクリック起動でも使える）
    if not args.url:
        # 実行が終わっても窓がすぐ閉じないよう、終了時にキー入力待ちにする
        import atexit

        def _pause():
            try:
                input("\n終了するには Enter キーを押してください...")
            except (EOFError, KeyboardInterrupt):
                pass

        atexit.register(_pause)
        try:
            args.url = input("配信アーカイブのURLを貼り付けて Enter： ").strip()
        except (EOFError, KeyboardInterrupt):
            args.url = ""
        # 前後にクォートが付いたまま貼られても大丈夫なように取り除く
        args.url = args.url.strip('"').strip("'").strip()
        if not args.url:
            print("URL が入力されませんでした。終了します。")
            sys.exit(1)

    video_id = extract_video_id(args.url)
    if not video_id:
        print("エラー：URL から動画IDを取り出せませんでした。")
        print("例： https://www.youtube.com/watch?v=XXXXXXXXXXX")
        sys.exit(1)

    # 字幕キーワード検索モード（v0.3）。指定時はこちらを実行して終了する。
    if args.search:
        do_search(args, video_id)
        return

    bin_sec = args.bin_sec

    # チャットログを一時フォルダに取得して解析する
    with tempfile.TemporaryDirectory() as tmpdir:
        chat_path = fetch_live_chat(args.url, tmpdir)
        if chat_path is None:
            print("\n⚠ この配信にはチャットリプレイがありません"
                  "（チャット無効配信、または配信が古い可能性があります）。")
            print("→ v0.3 で字幕検索に対応予定です。小規模配信ではそちらが主力になります。")
            sys.exit(0)

        # デバッグ用に JSON を残す場合はコピーしておく
        if args.keep_json:
            dest = os.path.join(os.path.abspath(args.outdir),
                                f"{video_id}.live_chat.json")
            try:
                shutil.copyfile(chat_path, dest)
                print(f"（live_chat.json を保存しました：{dest}）")
            except OSError:
                pass

        events = parse_live_chat(chat_path)

    if not events:
        print("\n⚠ チャットのコメントが1件も取得できませんでした。")
        print("（コメントの無い配信、または解析対象外の形式の可能性があります）")
        sys.exit(0)

    # 笑い/驚きワードの設定を読み込み、ビン集計する（1パスで全指標を数える）
    groups = load_keywords(args.keywords)
    matchers = build_matchers(groups)
    counts, laugh, surprise, max_bin = build_bins(events, bin_sec, matchers)
    num_bins = max_bin + 1
    total_comments = len(events)
    avg = total_comments / num_bins if num_bins > 0 else 0.0
    laugh_total = sum(laugh.values())
    surprise_total = sum(surprise.values())

    duration = max_bin * bin_sec
    print()
    print(f"解析対象コメント数：{total_comments} 件")
    print(f"配信のおおよその長さ：{hms(duration)}")
    print(f"平均コメント密度：{avg:.2f} 件/{bin_sec}秒")
    print(f"笑い系ワードを含むコメント：{laugh_total} 件"
          f" ／ 驚き・スゴ系：{surprise_total} 件")

    # モードに応じて、順位付けに使う指標を選ぶ
    if args.mode == "laugh":
        metric, metric_total = laugh, laugh_total
        label, verdict = "笑いワード", "笑いどころ"
    elif args.mode == "surprise":
        metric, metric_total = surprise, surprise_total
        label, verdict = "驚きワード", "驚き・スゴどころ"
    else:  # overall
        metric, metric_total = counts, total_comments
        label, verdict = "コメント密度", "見どころ"

    metric_avg = metric_total / num_bins if num_bins > 0 else 0.0
    if args.mode != "overall":
        print(f"［{label}モード］このモードの平均：{metric_avg:.2f} 件/{bin_sec}秒")
    print()

    # 判定（選んだ指標に対して山を検出する）
    peaks = detect_peaks(metric, max_bin, metric_avg, args.threshold, args.min_count)

    if peaks:
        reps = merge_nearby(peaks, bin_sec)
        print(f"=== 判定：{verdict}候補あり ===\n")
        print_candidates(
            f"{verdict}候補 TOP{min(args.top, len(reps))}",
            reps, bin_sec, metric_avg, video_id, args.top, label,
        )
    else:
        # 山が無い場合は正直に報告し、参考として上位3件だけ出す
        print(f"=== 判定：明確な{verdict}候補なし ===\n")
        print(f"⚠ この配信には明確な{verdict}候補が検出できませんでした。")
        print(f"（閾値：平均の{args.threshold}倍以上 かつ {args.min_count}件以上）")
        ref = sorted(
            ((b, metric.get(b, 0)) for b in range(0, max_bin + 1)),
            key=lambda x: x[1], reverse=True,
        )
        ref = [r for r in ref if r[1] > 0][:3]
        if ref:
            print("参考までに、相対的に多かった箇所を表示します：\n")
            print_candidates(
                f"参考候補 TOP{len(ref)}", ref, bin_sec, metric_avg,
                video_id, 3, label,
            )
        else:
            print("（該当するワードを含むコメントがありませんでした）")

    # CSV 出力（全指標をまとめて書き出す。モードに関わらず同じ内容）
    os.makedirs(os.path.abspath(args.outdir), exist_ok=True)
    csv_path = os.path.join(os.path.abspath(args.outdir), f"result_{video_id}.csv")
    write_csv(csv_path, counts, laugh, surprise, max_bin, bin_sec, avg, video_id)
    print()
    print(f"全時間帯のスコアを CSV に出力しました：{csv_path}")

    # HTMLレポート出力（--report 指定時）
    if args.report:
        # レポートのハイライトは総合（コメント密度）の見どころ候補を使う
        overall_reps = merge_nearby(
            detect_peaks(counts, max_bin, avg, args.threshold, args.min_count),
            bin_sec,
        )
        meta = (f"動画ID {video_id} ／ コメント {total_comments}件 ／ "
                f"長さ {hms(duration)} ／ 平均 {avg:.2f}件/{bin_sec}秒 ／ "
                f"笑い {laugh_total}件・驚き {surprise_total}件")
        html_path = os.path.join(os.path.abspath(args.outdir),
                                 f"result_{video_id}.html")
        generate_html_report(
            html_path, counts, laugh, surprise, max_bin, bin_sec,
            avg, overall_reps, video_id, args.top, meta,
        )
        print(f"HTMLレポートを出力しました：{html_path}")


if __name__ == "__main__":
    # Windows のコンソールでも日本語・絵文字が化けないよう UTF-8 に切り替える
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    main()
