"""Build the complete labelled visual delivery and runtime ASCII data.

Pillow is needed only to reproduce design exports; app.tui never imports it.
"""
from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
import render_compass as design

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parents[2]
R, C = design.run, design.COLORS


def lines(runs, x, y, texts, color="text"):
    runs.extend(R(x, y + i, text, color) for i, text in enumerate(texts))


def state(title):
    runs = [R(1, 0, "◆ CodeAtlas"), R(15, 0, "v0.5.0", "muted"),
            R(120 - design.cells("示例 / " + title) - 1, 0, "示例 / " + title, "dim"),
            R(1, 2, design.fit_status(design.SCENE["startupStatus"]["workspace"], 118), "muted"),
            R(1, 3, "模型：" + design.fit_status(design.SCENE["startupStatus"]["labels"]["model"], 112), "dim"), R(0, 5, "─" * 120, "line")]
    return {"cols": 120, "width": 1144, "height": 760, "runs": runs}


def body(layout, texts, start=8, color="muted"):
    lines(layout["runs"], 3, start, texts, color)


def footer(layout, status, hint):
    layout["runs"].extend([R(0, 29, "─" * 120, "line"), R(1, 31, hint, "muted"),
                            R(1, 33, status, "muted"), R(83, 33, "全部数据为示例", "dim")])


def workflow_screens():
    result = {}
    l = state("运行中"); result["running"] = l
    body(l, ["› 梳理 app/runtime 中的工具调用流程", "", "◌ 正在读取工具调用入口", "",
             "✓ 读取  app/runtime/conversation.py", "  只读工具 · 已完成", "",
             "› 读取  app/runtime/tools.py", "  只读工具 · 运行中", "",
             "· 汇总  调用顺序与审批边界", "  等待前一步结果", "",
             "轮数 2 / 8    工具调用 2 / 16    输出字符 948 / 12000"], color="text")
    footer(l, "◌ 正在处理", "Ctrl+C 请求取消   Tab 切换焦点   PgUp/PgDn 滚动   End 跟随")
    l["runs"].append(R(3, 27, "草稿可编辑，当前任务完成后发送", "dim"))
    l = state("待审批"); result["approval"] = l
    body(l, ["◇ 待审批：应用补丁", "", "目标  app/runtime/tools.py",
             "操作  op_sample_01_6e75a5b9_8d61_4d12_b481_548267509eb0",
             "基准  81b6d628ac9c473db4b57ddf0a628081f36a4b6902681a4d362a0e58df2685ba", "",
             "@@ tool_result @@", "- return output", "+ return bounded_output", "",
             "未执行补丁示例；批准后仍由运行时核对基准与权限。"], color="text")
    l["runs"].extend([R(3, 23, "批准字段初始为空；请输入运行时给出的完整 approve 命令。", "muted"),
                       R(0, 25, "─" * 120, "line"), R(1, 26, "approve> │", "accent"),
                       R(3, 28, "[ deny / 拒绝 ]", "muted")])
    footer(l, "◇ 等待逐项审批", "Enter 提交独立审批输入   /deny 拒绝   Ctrl+C 请求取消")
    l = state("结果未知 / 恢复阻断"); result["recovery"] = l
    body(l, ["! 操作结果未知，继续执行已阻断", "", "操作会话  session_sample_operation_01",
             "操作编号  op_sample_01_6e75a5b9_8d61_4d12_b481_548267509eb0", "",
             "已知事实  写入请求发出后，最终回执缺失。", "重放状态  false", "",
             "1  核对当前文件和 Diff", "2  使用操作会话 ID 与操作 ID 记录核对结果", "3  检查运行时返回的阻断状态，旧审批不可复用", "",
             "codeatlas --reconcile session_sample_operation_01",
             "  op_sample_01_6e75a5b9_8d61_4d12_b481_548267509eb0"], color="text")
    footer(l, "! 需核对结果；没有自动重试", "核对仅记录事实，不自动解除 unknown 或重放操作")
    return result


# Each entry is one of the approved 15 / 6 / 6 component families.
CATALOG = [
    ("UI01", "Command Palette", ["> /status check", "  /view   /sessions   /files", "  /git    /tools      /explain"]),
    ("UI02", "Spinner Set", ["◌ 等待模型响应", "› 正在读取工具结果", "✓ 已完成   ! 需核对   ◇ 待审批"]),
    ("UI03", "Chat Thread", ["you> 梳理工具调用流程", "agent> 先核对策略与审批入口。", "       示例答复 / 非真实请求"]),
    ("UI04", "Terminal Session", ["$ 示例受控测试命令", "test_tool ... ok", "回执：示例 3 项通过 / 清理已确认"]),
    ("UI05", "Infra Plan and Apply", ["计划  执行环境检查", "状态  未检测", "应用与执行需独立批准"]),
    ("UI06", "Modal Dialog", ["◇ 审批当前操作", "approve> │", "完整命令批准 / deny 拒绝"]),
    ("UI07", "Test Suite Dots", ["测试  ● ● ● ○ ○", "示例 3 通过 / 2 未运行", "没有结果的测试不补写成功"]),
    ("UI08", "Compiler Warnings", ["! 示例诊断", "app/runtime/tools.py:42", "保留来源、位置与完整信息"]),
    ("UI09", "File Tree", ["app/", "├─ cli/", "└─ runtime/  tools.py"]),
    ("UI10", "Git Log Graph", ["* 7a1b2c3  示例提交", "| * 1d4e5f6  示例分支", "* | 8f9a0b1  示例基线"]),
    ("UI11", "API Request Inspector", ["POST /chat/completions", "状态：示例 200 / 238 ms", "凭据与敏感参数不显示"]),
    ("UI12", "Inbox List", ["> session_sample_chat_01", "  session_sample_chat_02", "选择查看，再判断恢复条件"]),
    ("UI13", "Merge Conflict Resolver", ["<<<<<<< 示例当前", "=======", ">>>>>>> 示例传入"]),
    ("UI14", "Process Tree Live", ["codeatlas", "└─ sandbox  示例运行中", "   └─ test  等待回执"]),
    ("UI15", "Form Validation Errors", ["! 批准命令不匹配", "请输入当前完整操作编号", "空输入、旧审批不能授予权限"]),
    ("Live01", "Sparkline Panel", ["事件  ▁▂▁▃▄▆▃▅", "8 次采样 / 示例数据", "无历史时显示暂无采样"]),
    ("Live02", "Status Page", ["模型  " + design.fit_status(design.SCENE["startupStatus"]["labels"]["model"], 48),
                               "会话  " + design.fit_status(design.SCENE["startupStatus"]["labels"]["session"], 48),
                               "执行  " + design.fit_status(design.SCENE["startupStatus"]["labels"]["execution"], 48)]),
    ("Live03", "Donut Chart", ["预算 3/10 / 示例", "   ..###   ", "  . 30% #  ", "   .....   ", "实际预算值；未知则显示暂无记录"]),
    ("Live04", "Live Line Chart", ["延迟 ms / 示例", r"  |    /\_", r"  |___/   \___"]),
    ("Live05", "Contribution Heatmap", ["事件分布 / 示例", "· : + # + : ·", "· · : + # + :"]),
    ("Live06", "Histogram", ["工具耗时 / 示例", "0-1s  #### 4", "1-2s  ##   2"]),
    ("Explain01", "Architecture Map", ["CLI ─ Runtime ─ Policy", "          │", "       Approval ─ Tools"]),
    ("Explain02", "Sequence Diagram", ["用户     Runtime     Approval", " | ─任务─> | ─请求─> |", " | <────── 等待批准 ─┘"]),
    ("Explain03", "State Machine", ["idle → running → approval", "           └──→ completed", "unknown → reconcile / 不重放"]),
    ("Explain04", "Flowchart", ["请求 → 策略检查 → 需审批?", "                  ├ 是 → 等待", "                  └ 否 → 工具"]),
    ("Explain05", "Timeline", ["00:00  用户提交任务", "00:01  示例只读调用", "00:02  示例完成回执"]),
    ("Explain06", "Trace Span Waterfall", ["任务  ├─────────────┤", "模型    ├────┤", "工具          ├───┤"]),
]


def plain_frame(comp, index):
    grid = [[" "] * comp["cols"] for _ in range(comp["rows"])]
    for item in comp["frames"][index]:
        grid[item["y"]][item["x"]:item["x"] + len(item["text"])] = item["text"]
    return ["".join(row) for row in grid]


def runtime_assets(scene):
    assets = PROJECT / "app/tui/assets"; assets.mkdir(parents=True, exist_ok=True)
    payload = {"version": 2, "fps": 10, "frame_count": 80, "loop_seconds": 8,
               "style": "nautical-rose", "colors": scene["colors"],
               "source": "docs/design/terminal-ui/compass_geometry.py"}
    for size, cols in (("wide", "120"), ("narrow", "80")):
        comp = scene["layouts"][cols]["compass"]
        payload[size] = {"width": comp["cols"], "height": comp["rows"], "center": comp["center"],
                         "frames": [plain_frame(comp, index) for index in range(80)],
                         "styled_frames": [comp["static"] + frame for frame in comp["frames"]]}
    (assets / "compass.json").write_text(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), encoding="ascii")
    logo = [" ".join(design.GLYPHS[c][i] for c in "CODEATLAS") for i in range(5)]
    (assets / "wordmark.txt").write_text("\n".join(logo) + "\n", encoding="utf-8")


def component_gallery():
    image = Image.new("RGB", (1840, 2220), "#EAEAEA")
    draw = ImageDraw.Draw(image)
    draw.text((30, 28), "CodeAtlas / UI15 · Live6 · Explain6", font=ImageFont.truetype(design.CJK, 30), fill="#202020")
    draw.text((32, 82), "27 个组件家族 / 字符与状态示例；实际数据为空时明确显示暂无数据", font=ImageFont.truetype(design.CJK, 18), fill="#616161")
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="1840" height="2220">', '<rect width="100%" height="100%" fill="#EAEAEA"/>', '<text x="30" y="58" font-size="30" font-family="Microsoft YaHei">CodeAtlas / UI15 · Live6 · Explain6（示例）</text>']
    for index, (key, title, texts) in enumerate(CATALOG):
        x, y = 28 + index % 3 * 604, 132 + index // 3 * 228
        local = {"cols": 56, "width": 576, "height": 204, "runs": [R(0, 0, key + " / " + title, "muted")]}
        lines(local["runs"], 0, 2, texts)
        image.paste(design.render(local), (x, y))
        content = design.svg(local).split(">", 1)[1].rsplit("</svg>", 1)[0]
        svg.append(f'<g transform="translate({x},{y})">{content}</g>')
    image.save(ROOT / "component-gallery.png")
    (ROOT / "component-gallery.svg").write_text("\n".join(svg + ["</svg>"]), encoding="utf-8")
    (ROOT / "component-catalog.json").write_text(json.dumps([{"id": key, "name": title, "sample": True} for key, title, _ in CATALOG], ensure_ascii=False, indent=2), encoding="utf-8")
    return image


def update_html(scene):
    # Export the self-contained canvas sample, then remove operating-system chrome
    # and expose the exact same complete workflow layouts as the PNG/SVG delivery.
    design.export_html()
    path = ROOT / "compass-preview.html"
    source = path.read_text(encoding="utf-8")
    source = source.replace("黑白字符罗盘 · 可直接输入，发送后预览会话布局", "八角航海罗盘 · 哑光银灰 · 浅浮雕 / 交互流程为预览")
    source = source.replace("#viewport{margin:auto;overflow:auto;max-width:1144px;border-radius:8px;border:1px solid #363636;box-shadow:0 25px 90px #0009,inset 0 1px #484848}", "#viewport{margin:auto;overflow:auto;max-width:1144px}")
    start = source.index("ctx.fillStyle=C.chrome;ctx.fillRect")
    end = source.index("ctx.font='16px", start)
    source = source[:start] + source[end:]
    source = source.replace("</div>\n<div id=\"viewport\">", '<button data-state="running">运行中</button><button data-state="approval">待审批</button><button data-state="recovery">恢复</button></div>\n<div id="viewport">', 1)
    source = source.replace("playing=!matchMedia", "view='welcome',playing=!matchMedia")
    source = source.replace("let l=scene.layouts[cols];ctx", "let l=view==='welcome'?scene.layouts[cols]:scene.screens[view];ctx")
    source = source.replace("for(const r of submitted?l.firstMessageRuns:l.runs)", "for(const r of submitted&&view==='welcome'?l.firstMessageRuns:l.runs)")
    source = source.replace("if(!submitted){for(const r of l.compass.static)", "if(!submitted&&view==='welcome'){for(const r of l.compass.static)")
    source = source.replace("}else writeTask(l)}", "}else if(view==='welcome')writeTask(l)}")
    source = source.replace("let l=scene.layouts[cols],dpr", "let l=view==='welcome'?scene.layouts[cols]:scene.screens[view],dpr")
    source = source.replace("input.hidden=submitted;", "input.hidden=submitted||view!=='welcome';")
    source = source.replace("function reset(){submitted=false;", "function reset(){view='welcome';submitted=false;")
    source = source.replace("if(!submitted&&playing&&!document.hidden)", "if(!submitted&&view==='welcome'&&playing&&!document.hidden)")
    source = source.replace("!e.shiftKey&&!e.isComposing", "!e.shiftKey&&!e.altKey&&!e.isComposing")
    source = source.replace("layout();input.focus({preventScroll:true});requestAnimationFrame(tick);", "for(const b of document.querySelectorAll('[data-state]'))b.onclick=()=>{view=b.dataset.state;layout()};layout();input.focus({preventScroll:true});requestAnimationFrame(tick);")
    source = source.replace("({cols,frame,playing,submitted", "({cols,frame,playing,view,submitted")
    source = source.replace("仅设计演示，无模型请求、文件修改或后端检测。", "启动状态来自本机观测快照；交互流程为预览。Figma 未同步。")
    path.write_text(source, encoding="utf-8")


def make_overview(wide, narrow, first, workflows, gallery):
    image = Image.new("RGB", (2400, 2320), "#EAEAEA"); d = ImageDraw.Draw(image)
    d.text((48, 30), "CodeAtlas / 一个灰阶仪表方向", font=ImageFont.truetype(design.CJK, 38), fill="#202020")
    d.text((50, 90), "八角风向玫瑰 + 12° 浅浮雕 + 哑光银灰 / 终端保留逐字符灰度，启动状态来自本机观测", font=ImageFont.truetype(design.CJK, 20), fill="#616161")
    assets = [("欢迎 / 120 列", wide, 48, 170, 1135, 790), ("欢迎 / 80 列", narrow, 1240, 170, 1112, 790),
              ("首次发送 / 品牌收起", first, 48, 1060, 728, 520), ("执行 / 实际事件投影", workflows["running"], 836, 1060, 728, 520),
              ("审批 / 空字段与完整命令", workflows["approval"], 1624, 1060, 728, 520), ("恢复 / 不重放未知操作", workflows["recovery"], 48, 1685, 728, 520),
              ("组件图库 / UI15 · Live6 · Explain6", gallery, 836, 1685, 1500, 530)]
    for title, asset, x, y, w, h in assets:
        d.text((x, y - 34), title, font=ImageFont.truetype(design.CJK, 22), fill="#313131")
        thumb = asset.copy(); thumb.thumbnail((w, h), Image.Resampling.LANCZOS); image.paste(thumb, (x, y))
    d.text((50, 2260), "官方 Figma MCP：Starter 套餐调用限额，未同步。逐字符可编辑 SVG 随交付提供。", font=ImageFont.truetype(design.CJK, 19), fill="#616161")
    image.save(ROOT / "overview.png"); image.save(ROOT / "compass-overview.png")


def main():
    # Existing exporter supplies the common 80-frame geometry and first-send view.
    design.main()
    scene = design.SCENE
    runtime_assets(scene)
    screens = workflow_screens()
    for key, layout in screens.items():
        layout.update(inputRow=26 if key == "approval" else 27, inputBottom=29)
    scene.update(screens=screens, gallery=[{"id": k, "name": n} for k, n, _ in CATALOG],
                 figma={"fileKey": "qvTqrkSFxIQwjUuLKwwLFg", "nodeId": "3:2", "synced": False,
                        "reason": "Official Figma MCP Starter plan tool-call limit"})
    images = {}
    for key, number in (("running", "02"), ("approval", "03"), ("recovery", "04")):
        images[key] = design.render(screens[key]); images[key].save(ROOT / f"{number}-{key}.png")
        (ROOT / f"{number}-{key}.svg").write_text(design.svg(screens[key]), encoding="utf-8")
    comp = scene["layouts"]["120"]["compass"]
    editable = {"cols": 36, "width": 388, "height": 396, "runs": [], "compass": comp,
                "compassX": 0, "compassY": 0}
    design.render(editable).save(ROOT / "compass-detail.png")
    (ROOT / "compass-editable.svg").write_text(design.svg(editable), encoding="utf-8")
    gallery = component_gallery()
    (ROOT / "compass-scene.json").write_text(json.dumps(scene, ensure_ascii=False, indent=2), encoding="utf-8")
    update_html(scene)
    with Image.open(ROOT / "01-welcome.png") as wide, Image.open(ROOT / "01-welcome-80.png") as narrow, Image.open(ROOT / "05-first-message.png") as first:
        make_overview(wide, narrow, first, images, gallery)
    print(json.dumps({"runtime": "app/tui/assets/compass.json", "catalog": len(CATALOG), "figmaSynced": False}))


if __name__ == "__main__":
    main()
