#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kpvgen — 実画面キャプチャ＋実写クリップ＋モーションを HyperFrames で組む製品PV生成。

  python3 kpvgen.py build specs/kshoken.json
  python3 kpvgen.py build specs/kshoken.json --skip-capture   # 撮影済みの画像を使い回す

仕組み（kurage本体の動画生成と同じレンダリング経路）:
  1. capture  : headless Chrome で製品の実画面を撮る（URLで状態を再現）
  2. narration: Audio8 TTS。数字の読みは spec の reading でカナ確定（読み間違い防止）
  3. compose  : HTML+GSAP の HyperFrames プロジェクトを生成
  4. render   : npx hyperframes render（Node 22）
  5. verify   : ffprobe で尺・解像度、Whisper聴き取りで「言うべき語」を機械検証

specの形は specs/*.json を参照。守っていること:
  - 数字は spec に書いた実測値だけを表示・読み上げる（生成AIに数字を作らせない）
  - 地図など読み込みの遅い画面は白率で検証してから使う
  - 検証に落ちたら完成と言わない（出力を消して失敗させる）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HYPERFRAMES_VERSION = os.environ.get("KPVGEN_HYPERFRAMES_VERSION", "0.4.44")
NVM_SH = os.path.expanduser("~/.nvm/nvm.sh")
CHROME = os.environ.get("KPVGEN_CHROME", "google-chrome")
TTS_API = os.environ.get("KPVGEN_TTS_API", "http://127.0.0.1:18350/tts")
WHISPER_BIN = os.environ.get("KPVGEN_WHISPER_BIN",
                             "/home/kojima/work/kaimom/vendor/whisper.cpp/build/bin/whisper-cli")
WHISPER_MODEL = os.environ.get("KPVGEN_WHISPER_MODEL",
                               "/mnt/data/kaimom/models/ggml-large-v3-turbo.bin")


def run(cmd, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, **kw)


def die(msg: str) -> None:
    print(f"NG: {msg}", file=sys.stderr)
    sys.exit(1)


def media_duration(path: Path) -> float:
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)])
    return float((r.stdout or "0").strip() or 0)


# ── 1. capture ─────────────────────────────────────────────

def white_ratio(png: Path) -> float:
    from PIL import Image
    im = Image.open(png).convert("RGB").resize((120, 80))
    px = list(im.getdata())
    return sum(1 for c in px if c[0] > 245 and c[1] > 245 and c[2] > 245) / len(px)


def capture_cdp(sc: dict, out: Path, size: str, budget_ms: int) -> bool:
    """CDP でスクロールしてから撮る。

    `--screenshot` はページ先頭のビューポートしか撮らない。URL に #anchor を付けても
    スクロールしないまま撮れる（2026-09-25 llmo.html の #gokai / #crawler で実測）。
    spec に scroll_to（CSSセレクタ）か scroll_y（画素）があるときだけこちらを使う。
    使い捨てプロファイルで起動する。**常用の chrome-profile は触らない。**
    """
    import base64
    import shutil
    import tempfile
    import time
    import urllib.request

    import websocket

    w, h = size.split("x")
    prof = tempfile.mkdtemp(prefix="kpvgen-cap-")
    proc = subprocess.Popen(
        [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
         f"--window-size={w},{h}", f"--user-data-dir={prof}", "--remote-debugging-port=0",
         "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port = None
        for _ in range(100):
            f = Path(prof) / "DevToolsActivePort"
            if f.exists():
                port = f.read_text().splitlines()[0].strip()
                break
            time.sleep(0.2)
        if not port:
            return False
        tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=10))
        page = next(t for t in tabs if t.get("type") == "page")
        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=180,
                                         suppress_origin=True)
        n = [0]

        def cmd(method, params=None):
            n[0] += 1
            i = n[0]
            ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
            while True:
                r = json.loads(ws.recv())
                if r.get("id") == i:
                    return r.get("result", {})

        cmd("Page.navigate", {"url": sc["url"]})
        time.sleep(budget_ms / 1000)
        if sc.get("scroll_to"):
            cmd("Runtime.evaluate", {"expression":
                f"(document.querySelector({json.dumps(sc['scroll_to'])})||{{}})"
                f".scrollIntoView&&document.querySelector({json.dumps(sc['scroll_to'])})"
                f".scrollIntoView({{block:'start'}})"})
        elif sc.get("scroll_y"):
            cmd("Runtime.evaluate", {"expression": f"window.scrollTo(0,{int(sc['scroll_y'])})"})
        time.sleep(1.5)
        shot = cmd("Page.captureScreenshot", {"format": "png"})
        if not shot.get("data"):
            return False
        out.write_bytes(base64.b64decode(shot["data"]))
        ws.close()
        return True
    except Exception as e:
        print(f"  capture CDP 失敗（--screenshot に戻します）: {type(e).__name__} {e}")
        return False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        shutil.rmtree(prof, ignore_errors=True)


def capture_scene(sc: dict, out: Path, size: str) -> None:
    budget = int(sc.get("load_seconds", 30)) * 1000
    if sc.get("scroll_to") or sc.get("scroll_y"):
        for attempt in (1, 2):
            if capture_cdp(sc, out, size, budget) and out.exists() and out.stat().st_size > 10000:
                ratio = white_ratio(out)
                limit = float(sc.get("max_white_ratio", 0.90))
                if ratio <= limit:
                    where = sc.get("scroll_to") or f"y={sc.get('scroll_y')}"
                    print(f"  capture OK {out.name} (白率{ratio:.0%}・{where} までスクロール)")
                    return
                print(f"  白率{ratio:.0%} > {limit:.0%} — 読み込み待ちを倍にして再試行")
                budget *= 2
        die(f"スクロール指定のキャプチャに失敗: {sc['url']}")
    for attempt in (1, 2):
        r = run([CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
                 "--hide-scrollbars", f"--window-size={size.replace('x', ',')}",
                 f"--virtual-time-budget={budget}",
                 f"--screenshot={out}", sc["url"]], timeout=180)
        if out.exists() and out.stat().st_size > 10000:
            ratio = white_ratio(out)
            limit = float(sc.get("max_white_ratio", 0.90))
            if ratio <= limit:
                print(f"  capture OK {out.name} (白率{ratio:.0%})")
                return
            print(f"  白率{ratio:.0%} > {limit:.0%} — 読み込み待ちを倍にして再試行")
            budget *= 2
    die(f"画面が読み込み切れていない: {sc['url']}")


# ── 2. narration ───────────────────────────────────────────

def build_narration(spec: dict, work: Path) -> tuple[Path | None, float]:
    narr = spec.get("narration")
    if not narr:
        return None, 0.0
    if narr.get("file"):
        src = Path(narr["file"])
    else:
        import urllib.request
        req = urllib.request.Request(TTS_API, method="POST",
                                     headers={"Content-Type": "application/json"},
                                     data=json.dumps({"text": narr["reading"]}).encode())
        wav = work / "narration.wav"
        with urllib.request.urlopen(req, timeout=300) as r:
            wav.write_bytes(r.read())
        src = wav
    mp3 = work / "narration.mp3"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-b:a", "192k", str(mp3)])
    dur = media_duration(mp3)
    print(f"  narration {dur:.1f}秒")
    return mp3, dur


def narration_keyword_time(audio: Path, keyword: str) -> float | None:
    """Whisperのタイムスタンプから、keywordが発話される時刻(秒)を実測する。

    セグメント内の文字位置で線形補間する（±0.5秒程度の精度で、シーン同期には十分）。
    """
    if not Path(WHISPER_BIN).exists():
        return None
    t = run([WHISPER_BIN, "-m", WHISPER_MODEL, "-l", "ja", "-f", str(audio), "-np"],
            timeout=600).stdout
    pat = re.compile(r"\[(\d+):(\d+):(\d+\.\d+) --> (\d+):(\d+):(\d+\.\d+)\]\s*(.*)")
    for line in t.splitlines():
        m = pat.match(line.strip())
        if not m:
            continue
        st = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        en = int(m.group(4)) * 3600 + int(m.group(5)) * 60 + float(m.group(6))
        text = m.group(7).strip()
        if keyword in text:
            pos = text.index(keyword) / max(len(text), 1)
            return st + (en - st) * pos
    return None


# ── 3. compose（HyperFramesプロジェクト生成） ─────────────

TELOP_CSS = """
.telop { position:absolute; left:56px; bottom:64px; z-index:30; opacity:0; transform:translateY(26px);
  background:rgba(255,254,251,.96); border:4px solid #191f27; padding:18px 26px 16px 34px; }
.telop::before { content:""; position:absolute; left:0; top:0; bottom:0; width:9px; background:#e08a00; }
.telop b { display:block; font-size:40px; font-weight:900; color:#151a21; line-height:1.4; }
.telop span { display:block; font-size:21px; color:#5b6572; margin-top:2px; }
/* 実写(clip)シーンは全面絵なのでテロップを大型化する */
.telop.hero { left:64px; bottom:84px; padding:26px 40px 24px 48px; border-width:5px; }
.telop.hero::before { width:12px; }
.telop.hero b { font-size:72px; line-height:1.3; }
.telop.hero span { font-size:30px; margin-top:8px; color:#42556a; font-weight:700; }
"""

STATS_CSS = """
.stats { position:absolute; inset:0; display:flex; align-items:center; justify-content:center;
  background:#fffefb; }
.stats-grid { display:grid; grid-template-columns:repeat(2, 400px); gap:26px; justify-content:center; }
.stat { border:4px solid #191f27; background:#fff; padding:26px 30px; }
.stat b { display:block; font-family:'JetBrains Mono',monospace; font-size:64px; font-weight:700;
  color:#151a21; letter-spacing:-0.03em; font-variant-numeric:tabular-nums; }
.stat span { display:block; font-size:22px; color:#5b6572; margin-top:6px; }
.stats-head { position:absolute; top:70px; left:0; right:0; text-align:center;
  font-size:40px; font-weight:900; color:#151a21; }
"""

ENDCARD_CSS = """
.endcard { position:absolute; inset:0; background:#fffefb; display:flex; flex-direction:column;
  align-items:center; justify-content:center; text-align:center; }
.endcard::before, .endcard::after { content:""; position:absolute; left:0; right:0; height:12px; background:#191f27; }
.endcard::before { top:0; } .endcard::after { bottom:0; }
.endcard h1 { font-size:78px; font-weight:900; color:#151a21; }
.endcard .sub { font-size:30px; color:#5b6572; margin-top:10px; }
.endcard .price { font-size:40px; font-weight:900; color:#0a726b; margin-top:26px; }
.endcard .url { font-family:'JetBrains Mono',monospace; font-size:26px; color:#151a21; margin-top:18px; }
.endcard .url2 { font-family:'JetBrains Mono',monospace; font-size:26px; color:#1668d6; margin-top:6px; }
.endcard .credit { font-size:19px; color:#9aa7b4; margin-top:14px; }
.endcard img { width:150px; margin-top:30px; }
"""

# 縦長（YouTube ショート 1080x1920）のときだけ足す（2026-12-04）。横長向けの大きさのままだとスマホで文字が小さく、
# 下のほうはショートの操作ボタン・説明文に隠れるので、テロップを左右いっぱい・下を空けて置き、終わりの画面の文字を大きくする。
PORTRAIT_CSS = """
.telop { left:40px; right:40px; bottom:300px; }
.telop b { font-size:56px; line-height:1.35; }
.telop span { font-size:30px; }
.telop.hero { left:40px; right:40px; bottom:330px; }
.telop.hero b { font-size:74px; }
.telop.hero span { font-size:34px; }
.endcard { padding:0 56px; }
.endcard h1 { font-size:92px; line-height:1.25; }
.endcard .sub { font-size:40px; margin-top:22px; }
.endcard .url, .endcard .url2 { font-size:34px; }
.endcard .credit { font-size:26px; }
.endcard img { width:240px; }
"""


def esc(t: str) -> str:
    import html as _h
    return _h.escape(str(t or ""))


def telop_html(t: dict | None, hero: bool = False) -> str:
    if not t:
        return ""
    sub = f"<span>{esc(t.get('sub'))}</span>" if t.get("sub") else ""
    cls = "telop hero" if hero else "telop"
    return f'<div class="{cls}"><b>{esc(t.get("main"))}</b>{sub}</div>'


def compose(spec: dict, work: Path, narration: Path | None, narr_delay: float) -> Path:
    W, H = spec.get("width", 1920), spec.get("height", 1080)
    scenes = spec["scenes"]
    total = sum(float(s["duration"]) for s in scenes)
    proj = work / "hf"
    if proj.exists():
        shutil.rmtree(proj)
    (proj / "assets").mkdir(parents=True)

    body, gsap = [], []
    t0 = 0.0
    for i, sc in enumerate(scenes):
        dur = float(sc["duration"])
        kind = sc["type"]
        inner = ""
        if kind in ("capture", "image"):
            img = f"assets/s{i}.png"
            shutil.copy(sc["_png"], proj / img)
            z1, z2 = sc.get("zoom_from", 1.0), sc.get("zoom_to", 1.12)
            ox, oy = sc.get("origin", ["50%", "40%"])
            inner = (f'<img class="bg" id="bg{i}" src="{img}" '
                     f'style="transform-origin:{ox} {oy};">')
            gsap.append(f"tl.fromTo('#bg{i}',{{scale:{z1}}},"
                        f"{{scale:{z2},duration:{dur},ease:'none'}},{t0:.2f});")
        elif kind == "clip":
            src = Path(sc["file"])
            dst = f"assets/clip{i}.mp4"
            # 音声トラックは剥がして映像のみ置く。hyperframesはmuted属性を無視して
            # <video>の音声もフル音量で混ぜるため(bg+fgで二重・2026-09-02実測)、
            # クリップ音声はclip{i}.mp3(音量焼き込み済み)だけに一本化する。
            run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-c:v", "copy", "-an",
                 str(proj / dst)])
            fit = sc.get("fit", "blur")
            if fit == "blur":   # 縦素材を横に敷く: ぼかし背景+中央
                inner = (f'<video class="clipbg" src="{dst}" data-start="{t0:.2f}" '
                         f'data-duration="{dur:.2f}" muted playsinline preload="auto"></video>'
                         f'<video class="clipfg" src="{dst}" data-start="{t0:.2f}" '
                         f'data-duration="{dur:.2f}" muted playsinline preload="auto"></video>')
            else:
                inner = (f'<video class="bg" src="{dst}" data-start="{t0:.2f}" '
                         f'data-duration="{dur:.2f}" muted playsinline preload="auto"></video>')
            # **H3 の実写クリップには生成音声が入っている。** 内容は指定していないので
            # 中国語のこともある（2026-09-25 に公開済みの reseller PV で発覚）。
            # 既定では使わない。どうしても環境音を混ぜたいときだけ
            # keep_clip_audio: true を明示する。
            if sc.get("audio_volume") and sc.get("keep_clip_audio"):
                amp3 = f"assets/clip{i}.mp3"
                # hyperframesはdata-volumeを適用しない(0.4.44実測)。音量はmp3に焼き込む。
                run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn",
                     "-filter:a", f"volume={sc['audio_volume']}",
                     "-b:a", "160k", str(proj / amp3)])
                body.append(f'<audio src="{amp3}" data-start="{t0:.2f}" '
                            f'data-duration="{dur:.2f}" data-track-index="3" '
                            f'data-volume="1"></audio>')
        elif kind == "stats":
            cards = []
            for j, st in enumerate(sc["items"]):
                unit = esc(st.get("unit", ""))   # 例: "%"。数字のあとに付ける（2026-10-03 追加）
                cards.append(f'<div class="stat"><b id="num{i}_{j}" '
                             f'data-target="{st["value"]}">0{unit}</b><span>{esc(st["label"])}</span></div>')
                gsap.append(
                    f"const o{i}_{j}={{v:0}};const el{i}_{j}=document.getElementById('num{i}_{j}');"
                    f"tl.to(o{i}_{j},{{v:{st['value']},duration:{min(dur-0.6,1.6):.2f},"
                    f"ease:'power2.out',onUpdate:()=>{{el{i}_{j}.textContent=Math.round(o{i}_{j}.v).toLocaleString('ja-JP')+{json.dumps(st.get('unit',''))}}}}},{t0+0.35:.2f});")
            head = f'<div class="stats-head">{esc(sc.get("title"))}</div>' if sc.get("title") else ""
            cols = len(sc["items"]) if len(sc["items"]) <= 3 else 2
            inner = (f'<div class="stats">{head}'
                     f'<div class="stats-grid" style="grid-template-columns:repeat({cols},400px)">'
                     f'{"".join(cards)}</div></div>')
        elif kind == "endcard":
            gsap.append(f"tl.fromTo('#scene{i} .price',{{scale:0.6,opacity:0}},"
                        f"{{scale:1,opacity:1,duration:0.45,ease:'back.out(2)'}},{t0+0.15:.2f});")
            e = sc
            img = ""
            if e.get("image"):
                dst = f"assets/end{i}.webp"
                shutil.copy(e["image"], proj / dst)
                img = f'<img src="{dst}">'
            # 価格は入れない方針（2026-09-22）。spec に price があるときだけ出す
            price_html = f'<div class="price">{esc(e["price"])}</div>' if e.get("price") else ''
            # 縦長は幅が狭い（使える幅 約960px・既定 92px＝全角10字強）。長い行は1行に収まる大きさまで縮める（2026-12-06）
            h1_style = ""
            if H > W:
                wlen = max((sum(1.0 if ord(ch) > 0x2E7F else 0.6 for ch in ln) for ln in str(e.get("title") or "").split("\n")), default=0)
                if wlen * 92 > 960:
                    h1_style = f' style="font-size:{max(56, int(960 / wlen))}px"'
            inner = (f'<div class="endcard"><h1{h1_style}>{esc(e.get("title")).replace(chr(10), "<br>")}</h1>'
                     f'<div class="sub">{esc(e.get("sub"))}</div>'
                     f'{price_html}'

                     f'<div class="url">{esc(e.get("url1"))}</div>'
                     f'<div class="url2">{esc(e.get("url2"))}</div>'
                     + (f'<div class="credit">{esc(e.get("credit"))}</div>' if e.get("credit") else "")
                     + f'{img}</div>')
        else:
            die(f"未知のscene type: {kind}")

        fade = ('opacity:0;" data-anim="fadein' if i else '"')
        body.append(f'<section class="scene" id="scene{i}" data-start="{t0:.2f}" '
                    f'data-duration="{dur:.2f}" style="z-index:{10+i};{fade}">'
                    f'{inner}{telop_html(sc.get("telop"), hero=(kind == "clip"))}</section>')
        if i:
            gsap.append(f"tl.to('#scene{i}',{{opacity:1,duration:0.35}},{t0:.2f});")
        tel = sc.get("telop")
        if tel:
            # テロップはCSSで初期非表示。タイムラインで所定時刻に出す
            gsap.append(f"tl.to('#scene{i} .telop',{{y:0,opacity:1,duration:0.5,"
                        f"ease:'power2.out'}},{t0 + float(tel.get('at', 0.4)):.2f});")
        t0 += dur

    audio_tag = ""
    if narration:
        # **ナレーションが尺に収まっているかを、ここで止める。**
        # reseller PV は 1.5 + 47.18 = 48.68秒で、総尺48.0秒を超えて最後が切れたまま公開した
        # （2026-09-25）。data-duration で頭打ちにされるので、出力を聞くまで分からない。
        narr_dur = float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(narration)]).decode().strip())
        if narr_delay + narr_dur > total - 0.2:
            raise SystemExit(
                f"!! ナレーションが尺に入らない: 開始{narr_delay:.1f}秒＋{narr_dur:.1f}秒"
                f"＝{narr_delay + narr_dur:.1f}秒 > 総尺{total:.1f}秒。\n"
                f"   reading を短くするか、シーンの duration を足してください"
                f"（あと {narr_delay + narr_dur - total + 0.2:.1f}秒ぶん）。")
        print(f"  narration 収まり OK {narr_delay + narr_dur:.1f}/{total:.1f}秒")
        shutil.copy(narration, proj / "assets/narration.mp3")
        audio_tag = (f'<audio src="assets/narration.mp3" data-start="{narr_delay:.2f}" '
                     f'data-duration="{total - narr_delay:.2f}" data-track-index="5" '
                     f'data-volume="1"></audio>')

    html_doc = f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="UTF-8"><title>{esc(spec.get('name'))}</title>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.14.2/dist/gsap.min.js"></script>
<style>
* {{ margin:0; padding:0; box-sizing:border-box; }}
html,body {{ width:{W}px; height:{H}px; overflow:hidden; background:#fffefb;
  font-family:'Noto Sans CJK JP','Noto Sans JP',sans-serif; }}
#composition {{ position:relative; width:{W}px; height:{H}px; overflow:hidden; background:#fffefb; }}
.scene {{ position:absolute; inset:0; overflow:hidden; }}
.bg {{ width:100%; height:100%; object-fit:cover; display:block; }}
.clipbg {{ position:absolute; inset:0; width:100%; height:100%; object-fit:cover;
  filter:blur(26px) brightness(0.92); transform:scale(1.12); }}
.clipfg {{ position:absolute; top:0; bottom:0; left:50%; transform:translateX(-50%);
  height:100%; object-fit:contain; }}
{TELOP_CSS}{STATS_CSS}{ENDCARD_CSS}{PORTRAIT_CSS if H > W else ""}
</style></head>
<body>
<div id="composition" data-composition-id="main" data-start="0"
     data-duration="{total:.2f}" data-width="{W}" data-height="{H}">
{chr(10).join(body)}
{audio_tag}
</div>
<script>
// hyperframes は window.__timelines["main"] に登録した paused タイムラインを
// フレームごとに seek して描画する。自走の gsap.to(delay) は実行されない（実測）。
const tl = gsap.timeline({{ paused: true }});
{chr(10).join(gsap)}
window.__timelines = window.__timelines || {{}};
window.__timelines["main"] = tl;
</script>
</body></html>"""
    (proj / "index.html").write_text(html_doc, encoding="utf-8")
    (proj / "hyperframes.json").write_text(json.dumps({
        "$schema": "https://hyperframes.heygen.com/schema/hyperframes.json",
        "paths": {"blocks": "compositions", "components": "compositions/components",
                  "assets": "assets"}}, indent=2), encoding="utf-8")
    (proj / "package.json").write_text(json.dumps({
        "name": f"kpvgen-{spec.get('id', 'pv')}", "private": True, "type": "module",
        "scripts": {"render": f"npx --yes hyperframes@{HYPERFRAMES_VERSION} render"}},
        indent=2), encoding="utf-8")
    (proj / "meta.json").write_text(json.dumps(
        {"id": spec.get("id", "pv"), "name": spec.get("name", "PV")}, indent=2),
        encoding="utf-8")
    print(f"  compose OK 総尺{total:.1f}秒 / {len(scenes)}シーン")
    return proj


# ── 4. render ──────────────────────────────────────────────

def render(proj: Path, out: Path) -> None:
    # 並列数（1つにつき Chrome 1つ）。メモリが苦しいときは KPVGEN_RENDER_WORKERS=1 で減らす。未指定なら hyperframes の auto のまま
    workers = os.environ.get("KPVGEN_RENDER_WORKERS", "").strip()
    wopt = f' --workers {int(workers)}' if workers.isdigit() and int(workers) > 0 else ''
    cmd = (f'source "{NVM_SH}" 2>/dev/null; nvm use 22 >/dev/null 2>&1; '
           f'cd "{proj}" && npx --yes hyperframes@{HYPERFRAMES_VERSION} render{wopt} --output "{out}"')
    r = run(["bash", "-c", cmd], timeout=900 if not wopt else 2700)
    if r.returncode != 0 or not out.exists():
        die(f"render失敗 rc={r.returncode}\n{(r.stdout or '')[-800:]}\n{(r.stderr or '')[-800:]}")
    print(f"  render OK {out} ({out.stat().st_size // 1024}KB)")


# ── 5. verify ──────────────────────────────────────────────

def verify(spec: dict, out: Path) -> None:
    total = sum(float(s["duration"]) for s in spec["scenes"])
    dur = media_duration(out)
    if abs(dur - total) > 1.5:
        die(f"尺が合わない: {dur:.1f}秒 (期待{total:.1f})")
    r = run(["ffprobe", "-v", "error", "-select_streams", "v",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)])
    wh = (r.stdout or "").strip().split("\n")[0]
    print(f"  verify 尺{dur:.1f}秒 / {wh}")
    must = (spec.get("narration") or {}).get("must_hear") or []
    if must and Path(WHISPER_BIN).exists():
        wav = out.with_suffix(".check.wav")
        run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-vn", "-ac", "1",
             "-ar", "16000", str(wav)])
        t = run([WHISPER_BIN, "-m", WHISPER_MODEL, "-l", "ja", "-f", str(wav),
                 "-np", "-nt"], timeout=600).stdout
        # 数字の表記ゆれを吸収する（「5万5000円」をWhisperは「55,000円」と書く）。
        # 万/千を展開した数字だけの形に潰してから比較する。
        def kan2num(m):   # 漢数字（十五・五十五・四・百二十）を数字に（Whisper は「15分」と書く・2026-12-06）
            d = {"〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
            tot, cur = 0, 0
            for ch in m.group(0):
                if ch in d: cur = d[ch]
                else:
                    u = {"十": 10, "百": 100, "千": 1000}[ch]; tot += (cur or 1) * u; cur = 0
            return str(tot + cur)
        def numfold(x: str) -> str:
            x = re.sub(r"(?<![0-9])[〇一二三四五六七八九十百千]+", kan2num, x)   # 「5千」の千は数字の後なので触らない（下で展開）
            x = re.sub(r"[,，\s]", "", x)
            # 千は万より先に展開する。「5万5千」を万が先に食うと 5万5→55000 の後に
            # 千が残って 55000千=5500万 に化ける(2026-09-02実測)。
            x = re.sub(r"(\d+)千", lambda m: str(int(m.group(1)) * 1000), x)
            x = re.sub(r"(\d+)万(\d+)", lambda m: str(int(m.group(1)) * 10000 + int(m.group(2)) * (1000 if len(m.group(2)) == 1 else 1)), x)
            x = re.sub(r"(\d+)万", lambda m: str(int(m.group(1)) * 10000), x)
            return x
        norm = numfold(t)
        missing = [m for m in must if numfold(m) not in norm]
        wav.unlink(missing_ok=True)
        if missing:
            out.unlink(missing_ok=True)
            die(f"聴き取り検証に失敗（言えていない語）: {missing}\n聴き取り: {t.strip()[:300]}")
        print(f"  verify 聴き取りOK: {must}")


# ── main ───────────────────────────────────────────────────

def lint(spec: dict) -> None:
    """作る前に、PVとして欠けてはいけないものを確かめる（2026-10-05 追加）。
    2026-10 の kkansen・kdealdesk・ai-agent-komon などで poster が {"time": 2} だけになり、
    サムネに製品名もキャッチコピーも載らないまま公開していた。ここで止める。"""
    errs = []
    po = spec.get("poster") or {}
    for k in ("main", "sub", "badge"):
        if not str(po.get(k, "")).strip():
            errs.append(f"poster.{k} が無い（サムネに製品名・キャッチコピー・補足を必ず載せる）")
    clips = [s for s in spec.get("scenes", []) if s.get("type") == "clip"]
    if len(clips) < 2:
        errs.append(f"実写クリップが{len(clips)}本（H3の実写を2本以上入れる）")
    for i, s in enumerate(spec.get("scenes", [])):
        if s.get("type") in ("clip", "image", "capture") and not (s.get("telop") or {}).get("main"):
            errs.append(f"scenes[{i}]（{s.get('type')}）に telop.main が無い（全シーンにテロップを入れる）")
    ends = [s for s in spec.get("scenes", []) if s.get("type") == "endcard"]
    if clips and not any("H3" in str(e.get("credit", "")) for e in ends):
        errs.append("endcard.credit に「映像生成: MiniMax H3」が無い")
    texts = [str(po.get(k, "")) for k in ("main", "sub", "badge")]
    for s in spec.get("scenes", []):
        t = s.get("telop") or {}
        texts += [str(t.get("main", "")), str(t.get("sub", ""))]
        if s.get("type") == "endcard":
            texts += [str(s.get(k, "")) for k in ("title", "sub", "url1", "url2", "price")]
    texts.append(str((spec.get("narration") or {}).get("reading", "")))
    if any(re.search(r"[0-9０-９,，]+\s*円|万円", x) for x in texts):
        errs.append("金額が入っている（PVに価格を出さない）")
    if errs:
        die("PVの spec が足りない:\n  - " + "\n  - ".join(errs))


def build(spec_path: Path, skip_capture: bool) -> None:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    lint(spec)
    work = ROOT / "outputs" / spec.get("id", spec_path.stem)
    work.mkdir(parents=True, exist_ok=True)
    size = f"{spec.get('width', 1920)}x{spec.get('height', 1080)}"

    for i, sc in enumerate(spec["scenes"]):
        if sc["type"] == "capture":
            png = work / f"cap{i}.png"
            sc["_png"] = png
            if skip_capture and png.exists():
                print(f"  capture reuse {png.name}")
            else:
                capture_scene(sc, png, size)
        elif sc["type"] == "image":
            sc["_png"] = Path(sc["file"])

    narration, _ = build_narration(spec, work)
    delay = float((spec.get("narration") or {}).get("delay", 0))

    # sync_to: 指定キーワードの発話時刻に、そのシーンの開始を合わせる。
    # 前のシーン群の尺を比例で縮め、同期シーンが残り全部を受け持つ（総尺は不変）。
    scenes = spec["scenes"]
    for idx, sc in enumerate(scenes):
        kw = sc.get("sync_to")
        if not kw or not narration:
            continue
        t_kw = narration_keyword_time(narration, kw)
        if t_kw is None:
            print(f"  sync_to: {kw!r} が聴き取れず、同期をスキップ")
            break
        target = delay + t_kw - float(sc.get("sync_lead", 0.2))
        before = sum(float(x["duration"]) for x in scenes[:idx])
        total = sum(float(x["duration"]) for x in scenes)
        if not (3.0 < target < total - 1.0):
            print(f"  sync_to: 目標{target:.1f}秒が範囲外のためスキップ")
            break
        factor = target / before
        if factor > 1.0:
            # 引き伸ばしはクリップ(実写素材)に掛けない。素材尺を超えると白落ちする
            # (2026-09-02実測)。クリップ以外のシーンだけで伸び分を吸収する。
            fixed = sum(float(x["duration"]) for x in scenes[:idx] if x.get("type") == "clip")
            flex = before - fixed
            if flex <= 0:
                print("  sync_to: 可変シーンが無く引き伸ばし不可、同期をスキップ")
                break
            factor = (target - fixed) / flex
            for x in scenes[:idx]:
                if x.get("type") != "clip":
                    x["duration"] = round(float(x["duration"]) * factor, 2)
        else:
            for x in scenes[:idx]:
                x["duration"] = round(float(x["duration"]) * factor, 2)
        scenes[idx]["duration"] = round(total - sum(float(x["duration"]) for x in scenes[:idx]), 2)
        print(f"  sync_to: 「{kw}」発話={t_kw:.1f}秒(音声内) → シーン{idx}を{target:.1f}秒開始に調整"
              f" (前段を×{factor:.3f})")
        break

    proj = compose(spec, work, narration, delay)
    out = work / f"{spec.get('id', 'pv')}.mp4"
    render(proj, out)
    verify(spec, out)
    if spec.get("poster"):
        build_poster(spec, work, out)
    print(f"完成: {out}")


def build_poster(spec: dict, work: Path, video: Path) -> None:
    """サムネ(poster)生成: 完成動画のフレームに製品名・キャッチを大きく載せる。

    spec["poster"] = {"time": 秒, "main": キャッチ, "sub": 補足, "badge": 製品名}
    出力: <work>/poster.jpg (1280x720)
    """
    po = spec["poster"]
    frame = work / "poster_frame.png"
    # 背景は原則、テロップの焼き込まれていないクリップ素材から取る。
    # (完成動画から取るとPV内テロップとposter文字が衝突する。2026-09-02実測)
    src = video
    if po.get("file"):
        # 明示指定（例: 2本目の実写クリップ）。テロップの無い素材を自由に選べる
        src = Path(po["file"])
    elif po.get("source", "clip") == "clip":
        for sc in spec["scenes"]:
            if sc.get("type") == "clip":
                src = Path(sc["file"])
                break
    # time が素材の尺を超えるとffmpegはフレームを出さず（exit 0）、posterが黒背景になる
    # (kecnavi/ai-it-komon で発生 2026-09-07)。素材の尺に収める。
    t = float(po.get("time", 3))
    src_dur = media_duration(src)
    if src_dur and t >= src_dur:
        print(f"  poster: time {t}秒 が素材の尺 {src_dur:.1f}秒 を超えるため {max(src_dur - 0.5, 0):.1f}秒 に丸めます")
        t = max(src_dur - 0.5, 0)
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(src),
         "-frames:v", "1", str(frame)])
    if not frame.exists():
        print(f"  poster: 素材からフレームを取れず、完成動画 {t}秒 から取ります")
        run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(video), "-frames:v", "1", str(frame)])
    if not frame.exists():
        die("poster のフレーム抽出に失敗")
    html = work / "poster.html"
    html.write_text(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{width:1280px;height:720px;overflow:hidden;position:relative;
  font-family:"Noto Sans CJK JP",sans-serif;background:#000}}
img.bg{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}}
.shade{{position:absolute;inset:0;background:linear-gradient(to top,rgba(10,14,20,.88) 0%,rgba(10,14,20,.35) 45%,rgba(10,14,20,.05) 70%)}}
.badge{{position:absolute;left:56px;top:48px;font-size:34px;font-weight:900;color:#fff;
  background:#0a9a8f;border-radius:10px;padding:12px 28px;box-shadow:0 4px 14px rgba(0,0,0,.4)}}
.main{{position:absolute;left:56px;right:56px;bottom:150px;font-size:88px;font-weight:900;
  color:#fff;line-height:1.25;text-shadow:0 4px 18px rgba(0,0,0,.7)}}
.sub{{position:absolute;left:56px;right:56px;bottom:64px;font-size:38px;font-weight:800;
  color:#ffd76a;text-shadow:0 2px 10px rgba(0,0,0,.8)}}
</style></head><body>
<img class="bg" src="poster_frame.png">
<div class="shade"></div>
<div class="badge">{esc(po.get("badge", ""))}</div>
<div class="main">{esc(po.get("main", "")).replace(chr(10), "<br>")}</div>
<div class="sub">{esc(po.get("sub", ""))}</div>
</body></html>""", encoding="utf-8")
    shot = work / "poster_shot.png"
    # 高さぴったりだとChromeが最下行を欠けさせる(kurage_webのOGPビルダーと同じ癖)。
    # 大きめ(780)で撮って720にクロップする。
    run(["/usr/bin/google-chrome", "--headless", "--disable-gpu", "--hide-scrollbars",
         "--window-size=1280,780", f"--screenshot={shot}", f"file://{html}"],
        env={**os.environ, "DISPLAY": ""})
    run(["ffmpeg", "-y", "-v", "error", "-i", str(shot), "-vf", "crop=1280:720:0:0",
         "-q:v", "3", str(work / "poster.jpg")])
    print(f"  poster OK {work / 'poster.jpg'}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("spec")
    b.add_argument("--skip-capture", action="store_true")
    pp = sub.add_parser("poster", help="完成済みの動画からサムネだけ作り直す")
    pp.add_argument("spec")
    args = ap.parse_args()
    if args.cmd == "build":
        build(Path(args.spec), args.skip_capture)
    elif args.cmd == "poster":
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        lint(spec)
        work = ROOT / "outputs" / spec.get("id", Path(args.spec).stem)
        video = work / f"{spec.get('id', 'pv')}.mp4"
        if not video.exists():
            die(f"完成動画が無い: {video}")
        build_poster(spec, work, video)


if __name__ == "__main__":
    main()
