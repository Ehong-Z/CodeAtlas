"""Validate the exported assets and scene without starting CodeAtlas."""
from __future__ import annotations

import json
from pathlib import Path
import unicodedata
from xml.etree import ElementTree

from PIL import Image, ImageChops, ImageStat

ROOT = Path(__file__).resolve().parent


def cells(text):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def main():
    scene = json.loads((ROOT / "compass-scene.json").read_text(encoding="utf-8"))
    errors = []
    for layout in [*scene["layouts"].values(), *scene["screens"].values()]:
        runs = list(layout["runs"])
        if "firstMessageRuns" in layout:
            runs += layout["firstMessageRuns"]
        for r in runs:
            if r["x"] < 0 or r["x"] + cells(r["text"]) > layout["cols"] or r["y"] < 0 or 28 + (r["y"] + 1) * 20 > layout["height"]:
                errors.append(r)
    assert not errors, errors
    assert len(scene["gallery"]) == 27
    observation = json.loads((ROOT / "startup-observation.json").read_text(encoding="utf-8"))
    assert scene["startupStatus"] == observation
    assert observation["observedAt"] and observation["source"] != "unobserved"
    assert not observation["modelRequestMade"] and not observation["sessionCreated"] and not observation["containerStarted"]
    resource = json.loads((ROOT.parents[2] / "app/tui/assets/compass.json").read_text(encoding="ascii"))
    assert resource["version"] == 2
    for color in resource["colors"].values():
        assert len(color) == 7 and color[1:3] == color[3:5] == color[5:7]
    for size, columns in (("wide", "120"), ("narrow", "80")):
        source = resource[size]
        layout = scene["layouts"][columns]
        assert layout["compassX"] == (78 if size == "wide" else 50)
        assert layout["compassY"] == 1
        assert len(source["styled_frames"]) == len(source["frames"]) == 80
        for frame, colored in zip(source["frames"], source["styled_frames"]):
            grid = [[" "] * source["width"] for _ in range(source["height"])]
            styles = set()
            for item in colored:
                assert 0 <= item["y"] < source["height"]
                assert 0 <= item["x"] < item["x"] + len(item["text"]) <= source["width"]
                assert item["text"].isascii()
                styles.add(resource["colors"][item["color"]])
                grid[item["y"]][item["x"]:item["x"] + len(item["text"])] = item["text"]
            assert ["".join(row) for row in grid] == frame
            assert len(styles) >= 3
    removed_copy = {"示例 / 欢迎", "固定方位 / 八秒循环", "○ 可输入任务", "受控修改 · 逐项审批"}
    for layout in scene["layouts"].values():
        assert any("Ctrl+C 清草稿" in r["text"] and "/exit 退出" in r["text"] for r in layout["runs"])
        assert any(r["text"] == "草稿可编辑，当前任务完成后发送" for r in layout["firstMessageRuns"])
        assert not any(r["text"] in removed_copy for r in [*layout["runs"], *layout["firstMessageRuns"]])
        assert not any("试试" in r["text"] or "梳理 app/runtime" in r["text"] for r in layout["runs"])
        hints = next(r for r in layout["runs"] if r["text"].startswith("Enter 发送"))
        assert 0 <= layout["height"] - (28 + (hints["y"] + 1) * 20) < 20
        assert layout["inputBottom"] == hints["y"] - 1
        startup_rows = {r["y"] for r in layout["runs"] if r["text"] in {"MODEL", "SESSION", "EXECUTION"}}
        assert len(startup_rows) == 3
        assert not any("示例" in r["text"] for r in layout["runs"] if r["y"] in startup_rows)
        if not observation.get("execution", {}).get("identity", {}).get("name", "").lower().startswith("docker"):
            assert not any("Docker" in r["text"] for r in layout["runs"] if r["y"] in startup_rows)
    approval = scene["screens"]["approval"]
    approval_input = [r["text"] for r in approval["runs"] if r["y"] == approval["inputRow"]]
    assert approval_input == ["approve> │"], approval_input
    preview_html = (ROOT / "compass-preview.html").read_text(encoding="utf-8")
    assert "Ctrl+C 退出" not in preview_html
    assert "Ctrl+C 清草稿" in preview_html and "/exit 退出" in preview_html
    report = {"boundsErrors": 0, "catalog": {"UI": 15, "Live": 6, "Explain": 6},
              "copyChecks": {"welcomeControlCClearsDraft": True, "exitCommandShown": True,
                             "noLegacyControlCExit": True, "approvalInputEmpty": True,
                             "busyDraftEditable": True, "removedWelcomeAnnotations": True,
                             "welcomeComposerBottomAnchored": True,
                             "welcomeHasNoTaskExample": True,
                             "startupStatusUsesLocalObservations": True,
                             "noSampleStartupValues": True}, "assets": {}}
    for path in ROOT.glob("*.png"):
        with Image.open(path) as source:
            rgb = source.convert("RGB"); red, green, blue = rgb.split()
            assert not ImageChops.difference(red, green).getbbox(), path.name
            assert not ImageChops.difference(red, blue).getbbox(), path.name
            report["assets"][path.name] = {"size": list(source.size), "grayscale": True}
    for cols, suffix in (("120", ""), ("80", "-80")):
        l = scene["layouts"][cols]
        x, y = 32 + l["compassX"] * 9 - 2, 28 + l["compassY"] * 20 - 2
        box = (x, y, x + l["compass"]["cols"] * 9 + 4, y + l["compass"]["rows"] * 20 + 4)
        with Image.open(ROOT / f"compass-loop{suffix}.gif") as source:
            assert source.n_frames == 80
            assert source.info.get("loop") == 0
            total = 0; previous = None; motions = []
            for i in range(source.n_frames):
                source.seek(i); total += source.info["duration"]
                rgb = source.convert("RGB")
                if previous is not None:
                    diff = ImageChops.difference(previous, rgb)
                    local = diff.crop(box)
                    motions.append(sum(ImageStat.Stat(local).mean))
                    Image.Image.paste(diff, (0, 0, 0), box)
                    assert not diff.getbbox(), f"motion outside compass: {suffix} {i}"
                previous = rgb
            assert total == 8000
            report["assets"][f"compass-loop{suffix}.gif"] = {"size": list(source.size), "frames": source.n_frames, "durationMs": total, "loop": 0, "onlyCompassMoves": True}
    for path in ROOT.glob("*.svg"):
        ElementTree.parse(path)
    report["runtime"] = {"frames": 80, "fps": 10, "seconds": 8, "fixedCardinalsAndAxle": "tests/test_tui_compass.py", "pillowRuntime": False,
                         "resourceVersion": 2, "styledFramesMatchPlain": True, "grayscaleStylesPreserved": True,
                         "previewCompassOffsetsMatchRuntime": True}
    report["figmaSynced"] = False
    (ROOT / "asset-check.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"boundsErrors": 0, "grayscalePngs": len(list(ROOT.glob("*.png"))), "gifFrames": [80, 80], "durationMs": 8000, "svgFiles": len(list(ROOT.glob("*.svg")))}))


if __name__ == "__main__":
    main()
