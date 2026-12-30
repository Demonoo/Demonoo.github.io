# -*- coding: utf-8 -*-
"""从 git 历史重建热榜逐轮面板。

数据来源：仓库每个 commit 里的 data/hotspots.json / data/douyin_hotspots.json。
输出：panel/weibo_panel.jsonl、panel/douyin_panel.jsonl
每行一轮：{"t": "YYYY-MM-DD HH:MM", "n": 条数, "items": [{title, pos, hot, ...}]}
"""
import json
import os
import subprocess
import sys
from collections import OrderedDict

REPO = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "repo2")
# 面板产物写到仓库根目录的 panel/（cwd），而不是 scripts/panel —— train_predictor 按仓库根找
OUT_DIR = sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.getcwd(), "panel")
os.makedirs(OUT_DIR, exist_ok=True)

PLATFORMS = [
    ("weibo", "data/hotspots.json"),
    ("douyin", "data/douyin_hotspots.json"),
    ("bilibili", "data/bilibili_hotspots.json"),
    ("reddit", "data/reddit_hotspots.json"),
    ("x", "data/x_hotspots.json"),
]

FIELDS = ["情感倾向", "创作领域", "内容形态", "话题性质", "生命周期", "标签",
          "核心话题词", "在榜小时", "在榜轮数", "连续轮数", "榜位斜率", "热度增速"]


def git(*args, cwd=REPO):
    return subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True)


def read_blobs(path, shas):
    """用 git cat-file --batch 一次取回全部历史版本内容（communicate 避免管道死锁）。"""
    inp = "".join(f"{sha}:{path}\n" for sha in shas).encode()
    p = subprocess.run(["git", "cat-file", "--batch"], cwd=REPO,
                       input=inp, stdout=subprocess.PIPE, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    buf = p.stdout
    pos = 0
    out = {}
    for sha in shas:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        header = buf[pos:nl].decode("utf-8", "ignore").split()
        pos = nl + 1
        if len(header) < 3 or header[1] != "blob":
            out[sha] = None
            continue
        size = int(header[2])
        out[sha] = buf[pos:pos + size]
        pos += size + 1
    return out


def extract(platform, path):
    log = git("log", "--format=%H", "--", path).stdout.decode().split()
    shas = list(reversed(log))  # 时间正序
    blobs = read_blobs(path, shas)
    rounds = OrderedDict()
    bad = 0
    for sha in shas:
        raw = blobs.get(sha)
        if not raw:
            bad += 1
            continue
        try:
            d = json.loads(raw.decode("utf-8"))
        except Exception:
            bad += 1
            continue
        t = d.get("updated_at")
        items = d.get("items") or []
        if not t or not items:
            bad += 1
            continue
        if t in rounds:
            continue
        rec_items = []
        for it in items:
            rec = {"title": it.get("title", ""), "pos": it.get("榜位"), "hot": it.get("热度")}
            for f in FIELDS:
                if f in it and it[f] not in ("", None):
                    rec[f] = it[f]
            rec_items.append(rec)
        rounds[t] = {"t": t, "n": len(rec_items), "items": rec_items}
    out_path = os.path.join(OUT_DIR, f"{platform}_panel.jsonl")
    with open(out_path, "w", encoding="utf-8") as f:
        for r in rounds.values():
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"[{platform}] commits={len(shas)} rounds={len(rounds)} bad={bad} -> {out_path}")
    if rounds:
        ts = list(rounds.keys())
        print("  range:", ts[0], "~", ts[-1])
        # 统计轮次间隔
        from datetime import datetime
        dt = [datetime.strptime(x, "%Y-%m-%d %H:%M") for x in ts]
        gaps = sorted((b - a).total_seconds() / 3600 for a, b in zip(dt, dt[1:]))
        if gaps:
            print("  gap h: min=%.2f median=%.2f p90=%.2f max=%.2f" % (
                gaps[0], gaps[len(gaps) // 2], gaps[int(len(gaps) * 0.9)], gaps[-1]))


if __name__ == "__main__":
    for p, path in PLATFORMS:
        extract(p, path)
