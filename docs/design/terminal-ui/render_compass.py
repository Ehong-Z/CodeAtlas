"""Export CodeAtlas design samples and the bundled runtime compass frames.

Run with a Python runtime that has Pillow. Fonts are read from Windows or supplied
through CODEATLAS_DESIGN_MONO / CODEATLAS_DESIGN_CJK environment variables.
All PNG, GIF, SVG and HTML outputs share the same character-cell scene.
"""
from __future__ import annotations

import html
import json
import math
import os
from pathlib import Path
import unicodedata

from PIL import GifImagePlugin, Image, ImageDraw, ImageFont, ImageOps
from compass_geometry import make_compass

ROOT = Path(__file__).resolve().parent
MONO = os.environ.get("CODEATLAS_DESIGN_MONO", "C:/Windows/Fonts/CascadiaCode.ttf")
CJK = os.environ.get("CODEATLAS_DESIGN_CJK", "C:/Windows/Fonts/msyh.ttc")
CW, CH, SIZE, PAD, TOP = 9, 20, 16, 32, 28
FPS, COUNT = 10, 80
COLORS = {
    "bg": "#0C0C0C", "chrome": "#181818", "panel": "#141414",
    "text": "#E8E8E8", "muted": "#A6A6A6", "dim": "#6B6B6B",
    "line": "#303030", "shadow": "#444444", "accent": "#F5F5F5",
    "tail": "#888888", "north": "#FFFFFF", "green": "#D0D0D0",
    "deep": "#242424", "bevel": "#686868",
}
COLORS.update({f"metal_{i}": f"#{v:02X}{v:02X}{v:02X}"
               for i, v in enumerate([32, 48, 64, 80, 100, 120, 142, 164, 186, 208, 230, 250])})
GLYPHS = {
    "C": [" ████", "█    ", "█    ", "█    ", " ████"],
    "O": [" ███ ", "█   █", "█   █", "█   █", " ███ "],
    "D": ["████ ", "█   █", "█   █", "█   █", "████ "],
    "E": ["█████", "█    ", "████ ", "█    ", "█████"],
    "A": [" ███ ", "█   █", "█████", "█   █", "█   █"],
    "T": ["█████", "  █  ", "  █  ", "  █  ", "  █  "],
    "L": ["█    ", "█    ", "█    ", "█    ", "█████"],
    "S": [" ████", "█    ", " ███ ", "    █", "████ "],
}


def cells(text: str) -> int:
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def run(x, y, text, color="text"):
    return {"x": x, "y": y, "text": text, "color": color}


def startup_observation():
    try:
        snapshot = json.loads((ROOT / "startup-observation.json").read_text(encoding="utf-8"))
        if all(isinstance(snapshot["labels"][key], str) for key in ("model", "session", "execution")):
            return snapshot
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"source": "unobserved", "observedAt": None,
            "workspace": str(ROOT.parents[2]),
            "labels": {"model": "未检测", "session": "未启动", "execution": "未检测"}}


def fit_status(text, width):
    text = str(text).split("\n", 1)[0]
    if cells(text) <= width:
        return text
    name, separator, status = text.rpartition(" · ")
    suffix = separator + status if separator and cells(separator + status) < width - 2 else ""
    prefix = name if suffix else text
    result = ""
    for character in prefix:
        if cells(result + character + "…" + suffix) > width:
            break
        result += character
    return result + "…" + suffix


def raster_runs(grid, color):
    runs = []
    for y, row in enumerate(grid):
        x = 0
        while x < len(row):
            if row[x] == " ":
                x += 1
                continue
            start = x
            while x < len(row) and row[x] != " ":
                x += 1
            runs.append(run(start, y, "".join(row[start:x]), color))
    return runs


def compass(cols, rows):
    return make_compass(cols, rows, COUNT)


def build_scene():
    observation = startup_observation()
    labels = observation["labels"]
    scene = {"version": 4, "date": "2026-11-20", "designOnly": True, "sampleData": True,
             "startupStatus": observation,
             "style": "monochrome-ascii-nautical-rose", "projection": "orthographic-12deg-character-aspect-corrected",
             "compassDesign": {"points": 8, "tiltDegrees": 12, "light": "upper-left-fixed",
                               "radii": [1, .48, .8, .48, .8, .48, .8, .48]},
             "cellWidth": CW, "cellHeight": CH, "fontSize": SIZE,
             "fontFamily": "Cascadia Code", "cjkFontFamily": "Microsoft YaHei",
             "padding": PAD, "top": TOP, "fps": FPS, "frameCount": COUNT,
             "durationMs": 8000, "colors": COLORS, "layouts": {}}
    for cols in [120, 80]:
        wide = cols == 120
        layout = {"cols": cols, "width": cols * CW + PAD * 2,
                  "height": 760 if wide else 680, "runs": [],
                  "compassX": 78 if wide else 50, "compassY": 1,
                  "compass": compass(36, 17) if wide else compass(24, 12),
                  "firstMessageRuns": []}
        hints = (layout["height"] - TOP) // CH - 1
        layout.update(inputRow=hints - 3, inputBottom=hints - 1)
        top = layout["inputRow"] - 1
        intro, line = top - 2, top - 4
        r = layout["runs"]
        r += [run(1, 0, "CODEATLAS / LOCAL CODING AGENT", "muted")]
        if wide:
            logo = [" ".join(GLYPHS[c][i] for c in "CODEATLAS") for i in range(5)]
            r += [run(3, 5 + i, line, "deep") for i, line in enumerate(logo)]
            r += [run(2, 4 + i, line, "shadow") for i, line in enumerate(logo)]
            r += [run(1, 3 + i, line) for i, line in enumerate(logo)]
            r += [run(1, 10, "v0.5.0  /  CODE · UNDERSTAND · REVIEW", "muted"),
                  run(1, 12, "WORKSPACE", "dim"), run(14, 12, fit_status(observation["workspace"], 62)),
                  run(1, 13, "MODEL", "dim"), run(14, 13, fit_status(labels["model"], 62), "muted"),
                  run(1, 14, "SESSION", "dim"), run(14, 14, fit_status(labels["session"], 62), "muted"),
                  run(1, 15, "EXECUTION", "dim"), run(14, 15, fit_status(labels["execution"], 62), "muted")]
        else:
            r += [run(1, 2, "◆ CODEATLAS", "text"), run(16, 2, "v0.5.0", "muted"),
                  run(1, 4, "CODE · UNDERSTAND · REVIEW", "dim"),
                  run(1, 6, "WORKSPACE", "dim"), run(1, 7, fit_status(observation["workspace"], 47)),
                  run(1, 9, "MODEL", "dim"), run(12, 9, fit_status(labels["model"], 36), "muted"),
                  run(1, 10, "SESSION", "dim"), run(12, 10, fit_status(labels["session"], 36), "muted"),
                  run(1, 11, "EXECUTION", "dim"), run(12, 11, fit_status(labels["execution"], 36), "muted")]
        r += [run(0, line, "─" * cols, "line"),
              run(1, intro, "从一个具体任务开始。"),
              run(0, top, "─" * cols, "line"),
              run(1, layout["inputRow"], "›", "accent"),
              run(3, layout["inputRow"], "描述你想理解、修改或验证的代码…", "dim"),
              run(3, layout["inputRow"], "▏", "accent"),
              run(0, layout["inputBottom"], "─" * cols, "line"),
              run(1, hints, "Enter 发送   Alt+Enter 换行   / 命令   Ctrl+C 清草稿   /exit 退出", "muted")]
        f = layout["firstMessageRuns"]
        f += [run(1, 0, "◆ CodeAtlas", "accent"), run(15, 0, "v0.5.0", "muted"),
              run(cols - 17, 0, "示例 / 首次发送", "dim"),
              run(1, 2, fit_status(observation["workspace"], cols - 2), "muted"),
              run(1, 3, "model: " + fit_status(labels["model"], cols - 9), "dim"),
              run(0, 5, "─" * cols, "line"),
              run(1, 7, "›", "accent"),
              run(3, 7, "梳理 app/runtime 中的工具调用流程"),
              run(1, 11, "●", "accent"), run(3, 11, "正在处理任务", "text"),
              run(3, 13, "后续进度将在这里展开。", "dim"),
              run(0, top, "─" * cols, "line"),
              run(1, layout["inputRow"], "›", "dim"),
              run(3, layout["inputRow"], "草稿可编辑，当前任务完成后发送", "dim"),
              run(0, layout["inputBottom"], "─" * cols, "line"),
              run(1, hints, "Ctrl+C 取消当前任务", "muted"),
              run(cols - 14, hints, "● 正在处理", "accent")]
        scene["layouts"][str(cols)] = layout
    return scene


SCENE = build_scene()
FONT_CACHE = {}


def font(c, scale=2, size=SIZE):
    key = (bool(unicodedata.east_asian_width(c) in "WF" and ord(c) > 0x2FFF), scale, size)
    if key not in FONT_CACHE:
        FONT_CACHE[key] = ImageFont.truetype(CJK if key[0] else MONO, size * scale)
    return FONT_CACHE[key]


def draw_run(draw, item, scale=2, dx=0, dy=0):
    x = PAD + (item["x"] + dx) * CW
    y = TOP + (item["y"] + dy) * CH
    color = COLORS[item["color"]]
    for c in item["text"]:
        width = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if not unicodedata.combining(c):
            f = font(c, scale)
            char_width = f.getlength(c)
            draw.text((x * scale + (width * CW * scale - char_width) / 2, (y + 1) * scale), c, font=f, fill=color)
            x += width * CW


def render(layout, frame=0, submitted=False, scale=2):
    w, h = layout["width"], layout["height"]
    img = Image.new("RGB", (w * scale, h * scale), COLORS["bg"])
    d = ImageDraw.Draw(img)
    for r in layout["firstMessageRuns"] if submitted else layout["runs"]:
        draw_run(d, r, scale)
    if not submitted and "compass" in layout:
        comp = layout["compass"]
        for r in comp["static"] + comp["frames"][frame % COUNT]:
            draw_run(d, r, scale, layout["compassX"], layout["compassY"])
    return img.resize((w, h), Image.Resampling.LANCZOS)


def svg(layout, submitted=False):
    w, h = layout["width"], layout["height"]
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
             '<title>CodeAtlas terminal — startup labels use local observations; workflow states are previews</title>',
             f'<rect width="{w}" height="{h}" fill="{COLORS["bg"]}"/>']
    items = list(layout["firstMessageRuns"] if submitted else layout["runs"])
    if not submitted and "compass" in layout:
        for r in layout["compass"]["static"] + layout["compass"]["frames"][0]:
            items.append({**r, "x": r["x"] + layout["compassX"], "y": r["y"] + layout["compassY"]})
    # Per-character positions preserve both ASCII cells and double-width Chinese.
    for r in items:
        x, y = PAD + r["x"] * CW, TOP + r["y"] * CH + 16
        spans = []
        for c in r["text"]:
            width = 2 if unicodedata.east_asian_width(c) in "WF" else 1
            if c != " ":
                spans.append(f'<tspan x="{x}">{html.escape(c)}</tspan>')
            x += width * CW
        parts.append(f'<text y="{y}" font-family="Cascadia Code,Microsoft YaHei,monospace" font-size="16" fill="{COLORS[r["color"]]}" xml:space="preserve">{"".join(spans)}</text>')
    parts.append('</svg>')
    return "\n".join(parts)


def export_html():
    data = json.dumps(SCENE, ensure_ascii=False, separators=(",", ":"))
    template = r'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CodeAtlas · 罗盘启动页设计演示</title>
<style>
:root{color-scheme:dark;font-family:system-ui,"Microsoft YaHei",sans-serif;background:#080808;color:#e8e8e8}
*{box-sizing:border-box}body{margin:0;padding:32px 28px 48px}header,.controls,.caption{max-width:1144px;margin:auto}
header{display:flex;align-items:center;justify-content:space-between;gap:20px;margin-bottom:24px}h1{font-size:20px;letter-spacing:.04em;margin:0 0 7px}p{font-size:13px;color:#a6a6a6;margin:0;line-height:1.7}.badge{font:12px monospace;color:#b8b8b8;white-space:nowrap}
.controls{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:16px}button{font:13px system-ui;border:1px solid #363636;color:#a6a6a6;background:#141414;border-radius:4px;padding:8px 13px;cursor:pointer;box-shadow:inset 0 1px #242424,0 2px 4px #0006}button[aria-pressed=true],button:hover{color:#f5f5f5;border-color:#b8b8b8}button:focus-visible{outline:2px solid #f5f5f5;outline-offset:3px}.timing{margin-left:auto;font:12px monospace;color:#6b6b6b}
#viewport{margin:auto;overflow:auto;max-width:1144px;border-radius:8px;border:1px solid #363636;box-shadow:0 25px 90px #0009,inset 0 1px #484848}#terminal{position:relative;background:#0c0c0c}canvas{display:block}
textarea{position:absolute;border:0;outline:0;resize:none;overflow:auto;padding:0;margin:0;background:#0c0c0c;color:#e8e8e8;caret-color:#f5f5f5;font:16px/20px "Cascadia Code",Consolas,"Microsoft YaHei",monospace;letter-spacing:0}textarea::placeholder{color:#6b6b6b}
.caption{display:flex;justify-content:space-between;gap:16px;margin-top:18px;font-size:12px;color:#6b6b6b;line-height:1.8}#live{color:#a6a6a6}@media(max-width:640px){body{padding:20px 12px}header{align-items:flex-start}.badge{display:none}.timing{margin-left:0;width:100%;padding:5px 0}.caption{display:block}}
</style>
<header><div><h1>CodeAtlas / Compass 3D</h1><p>黑白字符罗盘 · 可直接输入，发送后预览会话布局</p></div><span class="badge">DESIGN PREVIEW · NO EXECUTION</span></header>
<div class="controls" aria-label="演示控制"><button id="wide" aria-pressed="true">120 列</button><button id="narrow" aria-pressed="false">80 列</button><button id="motion" aria-pressed="true">暂停动画</button><button id="reset">返回欢迎页</button><span class="timing">8 SEC / LOOP · 10 FPS · CHARACTER GRID</span></div>
<div id="viewport"><div id="terminal"><canvas id="screen" aria-label="CodeAtlas 终端设计画面"></canvas><textarea id="input" aria-label="任务输入（仅设计演示）" placeholder="描述你想理解、修改或验证的代码…" spellcheck="false" autocomplete="off"></textarea></div></div>
<div class="caption"><span id="live" role="status" aria-live="polite">欢迎页 · 打字时罗盘持续旋转</span><span>仅设计演示，无模型请求、文件修改或后端检测。</span></div>
<script>
const scene=__SCENE__,canvas=document.querySelector('#screen'),ctx=canvas.getContext('2d'),input=document.querySelector('#input'),terminal=document.querySelector('#terminal');
let cols=matchMedia('(max-width:900px)').matches?80:120,frame=0,submitted=false,task='',playing=!matchMedia('(prefers-reduced-motion:reduce)').matches,lastTick=0,composing=false;
const C=scene.colors,cw=scene.cellWidth,ch=scene.cellHeight,P=scene.padding,T=scene.top;
function wideChar(c){const n=c.codePointAt(0);return(n>=0x2e80&&n<=0xa4cf)||(n>=0xac00&&n<=0xd7af)||(n>=0xf900&&n<=0xfaff)||(n>=0xff01&&n<=0xff60)||(n>=0x1f300)?2:1}
function write(r,dx=0,dy=0){let x=P+(r.x+dx)*cw,y=T+(r.y+dy)*ch+16;ctx.fillStyle=C[r.color];for(const c of r.text){let w=wideChar(c);ctx.fillText(c,x+(cw*w-ctx.measureText(c).width)/2,y);x+=cw*w}}
function writeTask(layout){const cap=layout.cols-5,lines=[[]];let width=0;for(const c of task){const w=wideChar(c);if(c==='\n'||width+w>cap){lines.push([]);width=0;if(c==='\n')continue}lines[lines.length-1].push(c);width+=w}const shown=lines.slice(0,3);if(lines.length>3){const last=shown[2];let used=last.reduce((n,c)=>n+wideChar(c),0);while(used>cap-1)used-=wideChar(last.pop());last.push('…')}shown.forEach((line,i)=>write({x:3,y:7+i,text:line.join(''),color:'text'}))}
function draw(){let l=scene.layouts[cols];ctx.fillStyle=C.bg;ctx.fillRect(0,0,l.width,l.height);ctx.fillStyle=C.chrome;ctx.fillRect(0,0,l.width,40);ctx.fillStyle=C.muted;ctx.font='14px "Cascadia Code",Consolas,monospace';ctx.fillText('>_  CodeAtlas',24,26);ctx.fillStyle=C.dim;ctx.fillText('─   □   ×',l.width-111,26);ctx.strokeStyle=C.line;ctx.beginPath();ctx.moveTo(0,39.5);ctx.lineTo(l.width,39.5);ctx.stroke();ctx.font='16px "Cascadia Code",Consolas,"Microsoft YaHei",monospace';for(const r of submitted?l.firstMessageRuns:l.runs){if(!submitted&&r.y===l.inputRow&&r.x===3)continue;if(submitted&&r.y===7&&r.x===3)continue;write(r)}if(!submitted){for(const r of l.compass.static)write(r,l.compassX,l.compassY);for(const r of l.compass.frames[frame])write(r,l.compassX,l.compassY)}else writeTask(l)}
function updateControls(){document.querySelector('#wide').setAttribute('aria-pressed',cols===120);document.querySelector('#narrow').setAttribute('aria-pressed',cols===80);document.querySelector('#motion').setAttribute('aria-pressed',playing);document.querySelector('#motion').textContent=playing?'暂停动画':'播放动画';document.querySelector('#live').textContent=submitted?'首次发送后的布局预览 · 无真实任务执行':playing?'欢迎页 · 打字时罗盘持续旋转':'欢迎页 · 静态罗盘朝北'}
function layout(){let l=scene.layouts[cols],dpr=devicePixelRatio||1;canvas.width=l.width*dpr;canvas.height=l.height*dpr;canvas.style.width=l.width+'px';canvas.style.height=l.height+'px';ctx.setTransform(dpr,0,0,dpr,0,0);terminal.style.width=l.width+'px';terminal.style.height=l.height+'px';input.style.left=P+3*cw+'px';input.style.top=T+l.inputRow*ch+'px';input.style.width=(cols-6)*cw+'px';input.style.height=ch*2+'px';input.hidden=submitted;updateControls();draw()}
function reset(){submitted=false;task='';input.value='';frame=0;lastTick=0;layout();input.focus({preventScroll:true})}
document.querySelector('#wide').onclick=()=>{cols=120;layout()};document.querySelector('#narrow').onclick=()=>{cols=80;layout()};document.querySelector('#reset').onclick=reset;
document.querySelector('#motion').onclick=()=>{playing=!playing;if(!playing)frame=0;lastTick=0;updateControls();draw()};
input.addEventListener('compositionstart',()=>composing=true);input.addEventListener('compositionend',()=>composing=false);
input.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&!composing&&e.keyCode!==229){e.preventDefault();if(!input.value.trim())return;task=input.value.trim();submitted=true;layout()}});
function tick(now){if(!submitted&&playing&&!document.hidden){if(!lastTick)lastTick=now;const next=Math.floor((now-lastTick)/(1000/scene.fps))%scene.frameCount;if(next!==frame){frame=next;draw()}}requestAnimationFrame(tick)}
layout();input.focus({preventScroll:true});requestAnimationFrame(tick);
window.compassPreview={getState:()=>({cols,frame,playing,submitted,input:input.value,task}),reset};
</script></html>'''
    (ROOT / "compass-preview.html").write_text(template.replace("__SCENE__", data), encoding="utf-8")


def overview(wide, narrow, first, keyframes):
    bg = "#EAEAEA"
    image = Image.new("RGB", (1840, 1720), bg)
    d = ImageDraw.Draw(image)
    heading = ImageFont.truetype(CJK, 38)
    label = ImageFont.truetype(CJK, 22)
    small = ImageFont.truetype(CJK, 17)
    d.text((60, 42), "CodeAtlas / 八角航海罗盘", font=heading, fill="#202020")
    d.text((62, 100), "倾斜盘面 + 金属厚度 + 直接输入  /  8 秒循环 · 10 fps", font=small, fill="#616161")
    positions = [("01 / 120 列 · 五行字符字标", wide, (60, 180), (1080, 755)),
                 ("02 / 80 列 · 紧凑欢迎页", narrow, (1200, 180), (580, 755)),
                 ("03 / 首次发送 · 收起欢迎面板", first, (60, 1020), (800, 560))]
    for title, asset, pos, box in positions:
        d.text((pos[0], pos[1] - 40), title, font=label, fill="#313131")
        thumb = asset.copy()
        thumb.thumbnail(box, Image.Resampling.LANCZOS)
        image.paste(thumb, pos)
    d.text((920, 980), "04 / 八角星芒、哑光切面与固定圆框", font=label, fill="#313131")
    thumb = keyframes.copy()
    thumb.thumbnail((860, 570), Image.Resampling.LANCZOS)
    image.paste(thumb, (920, 1020))
    d.text((62, 1655), "启动状态来自本机观测快照；未请求模型、未创建会话。输入演示不代表真实任务执行。", font=small, fill="#616161")
    image.save(ROOT / "compass-overview.png")
    # Preserve the original execution/approval/recovery panels in the full overview.
    full = Image.new("RGB", (1840, 2500), bg)
    full.paste(image, (0, 0))
    fd = ImageDraw.Draw(full)
    fd.text((60, 1750), "既有流程 / 执行 · 审批 · 恢复", font=heading, fill="#202020")
    for i, name in enumerate(["02-running.png", "03-approval.png", "04-recovery.png"]):
        path = ROOT / name
        if path.exists():
            with Image.open(path) as old:
                thumb = ImageOps.grayscale(old).convert("RGB")
                thumb.thumbnail((550, 510), Image.Resampling.LANCZOS)
                full.paste(thumb, (60 + i * 580, 1850))
    fd.text((62, 2425), "本轮改版覆盖启动页与黑白视觉；其余流程保留原有布局。", font=small, fill="#616161")
    # Photos may hold the old image open without allowing in-place writes.
    # Replace the complete export atomically instead of truncating the open file.
    pending = ROOT / "overview-new.png"
    full.save(pending)
    os.replace(pending, ROOT / "overview.png")


def main():
    # Keep every displayed state in the same neutral grayscale palette.
    for name in ["02-running.png", "03-approval.png", "04-recovery.png"]:
        path = ROOT / name
        if path.exists():
            with Image.open(path) as previous:
                gray = ImageOps.grayscale(previous).convert("RGB")
            gray.save(path)
    (ROOT / "compass-scene.json").write_text(json.dumps(SCENE, ensure_ascii=False, indent=2), encoding="utf-8")
    assets = {}
    for cols, suffix in [(120, ""), (80, "-80")]:
        layout = SCENE["layouts"][str(cols)]
        static = render(layout)
        static.save(ROOT / f"01-welcome{suffix}.png")
        (ROOT / f"01-welcome{suffix}.svg").write_text(svg(layout), encoding="utf-8")
        frames = [render(layout, i, scale=1) for i in range(COUNT)]
        # A shared palette avoids a moving palette from frame to frame.
        palette = frames[0].quantize(colors=128, method=Image.Quantize.MEDIANCUT)
        indexed = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
        # Keep exactly 80 timed frames. Pillow's high-level writer merges equal
        # consecutive narrow poses, even with optimize=False; the character grid
        # deliberately has finite angular resolution. Write explicit image blocks.
        header, _ = GifImagePlugin.getheader(indexed[0], info={"loop": 0})
        with (ROOT / f"compass-loop{suffix}.gif").open("wb") as output:
            output.write(b"".join(header))
            for frame in indexed:
                output.write(b"".join(GifImagePlugin.getdata(frame, duration=100, disposal=1)))
            output.write(b";")
        assets[cols] = static
    first = render(SCENE["layouts"]["120"], submitted=True)
    first.save(ROOT / "05-first-message.png")
    (ROOT / "05-first-message.svg").write_text(svg(SCENE["layouts"]["120"], submitted=True), encoding="utf-8")
    keyframes = None
    for columns, suffix in (("120", ""), ("80", "-80")):
        layout = SCENE["layouts"][columns]
        panel_width = (layout["compass"]["cols"] + 4) * CW + 20
        panel_height = layout["compass"]["rows"] * CH + 80
        sheet = Image.new("RGB", (panel_width * 4, panel_height * 2 + 40), COLORS["bg"])
        drawing = ImageDraw.Draw(sheet)
        label_font = ImageFont.truetype(MONO, 16)
        for index in range(8):
            snapshot = render(layout, index * 10)
            left = PAD + layout["compassX"] * CW
            top = TOP + layout["compassY"] * CH
            crop = snapshot.crop((left - 18, top - 2, left + layout["compass"]["cols"] * CW + 18,
                                  top + layout["compass"]["rows"] * CH + 10))
            target_x, target_y = 8 + index % 4 * panel_width, 52 + index // 4 * panel_height
            sheet.paste(crop, (target_x, target_y))
            drawing.text((target_x + 18, target_y - 34), f"0{index + 1} / {index:.1f}s  {index * 45:03d} deg",
                         font=label_font, fill=COLORS["muted"])
        sheet.save(ROOT / f"compass-keyframes{suffix}.png")
        if columns == "120":
            keyframes = sheet
    export_html()
    overview(assets[120], assets[80], first, keyframes)
    print(json.dumps({"frames": COUNT, "fps": FPS, "durationMs": 8000,
                      "layouts": {k: {"width": v["width"], "height": v["height"],
                                      "compass": [v["compass"]["cols"], v["compass"]["rows"]]}
                                  for k, v in SCENE["layouts"].items()}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
