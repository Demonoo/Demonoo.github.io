# -*- coding: utf-8 -*-
"""预测历史：最近 3 周逐轮「样本外」预测，产出 data/pred_history_{platform}.json。

用途：给大热门预选池的黑马话题画预测曲线（p6h / p24h 随时间的轨迹）+ 记录首次入池时间。

做法（与 train_predictor.backtest 同一套时间滚动口径，避免未来信息泄漏）：
    最近 3 周按周切成 3 折；每折用「折起点 24h 之前」的成熟样本训练（早停 + 保序校准），
    只对该折内的快照做预测。所以每个点都是当时模型能给出的概率，不是回看拟合。

每轮池子：按 p24h 取 Top K（默认 12）→ 预选池（大热门预选池）。
"""
import argparse
import json
import os
import sys
from datetime import datetime

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from trend_features import build_rows, make_encoders, encode  # noqa: E402
from train_predictor import (PLATFORM_CFG, load_panel, build_samples,  # noqa: E402
                             _fit_one, apply_isotonic)

BASE = os.path.dirname(HERE)
DATA_DIR = os.path.join(BASE, "data")

POOL_K = 12
WEEKS = 3
PREP_DAYS = 21  # 只在最近 21 天里做滚动（3 折）


def _rounds_index(rounds):
    """与 build_samples 的行顺序对齐：每轮 → (样本起, 样本止, [(title,pos)])。"""
    out, ptr = [], 0
    for i, (t, items) in enumerate(rounds):
        its = [(it["title"], it.get("pos")) for it in items if it.get("pos") is not None and it.get("title")]
        out.append((i, ptr, ptr + len(its), its))
        ptr += len(its)
    return out


def build(platform, panel_path=None, out_path=None):
    cfg = PLATFORM_CFG[platform]
    panel_path = panel_path or os.path.join(BASE, "panel", cfg["panel"])
    out_path = out_path or os.path.join(DATA_DIR, f"pred_history_{platform}.json")
    rounds = load_panel(panel_path)
    if len(rounds) < 84:
        print(f"[pred_history] {platform}: 历史轮次不足（{len(rounds)} < 84），跳过")
        return None
    rows, y6, y24, ts, pos = build_samples(rounds, platform)
    encoders = make_encoders(rows)
    X = np.asarray(encode(rows, encoders), dtype=np.float32)
    tmax = float(ts.max())
    win_start = tmax - PREP_DAYS * 86400

    # 每折的样本外预测 → {(title): [[t, p6h, p24h, pos], ...]}
    pred6 = np.full(len(rows), np.nan, dtype=np.float32)
    pred24 = np.full(len(rows), np.nan, dtype=np.float32)
    for w in range(WEEKS - 1, -1, -1):
        end = tmax + (1.0 if w == 0 else 0.0) - w * 7 * 86400
        start = end - 7 * 86400
        train = ts <= (start - 24 * 3600)
        valid = (ts > (start - 24 * 3600 - 14 * 86400)) & (ts <= (start - 24 * 3600))
        test = (ts >= start) & (ts < end)
        if test.sum() == 0:
            continue
        for name, y, arr in (("p6h", y6, pred6), ("p24h", y24, pred24)):
            booster, calib = _fit_one(X, y, train, valid, None)
            pt = booster.predict(X[test], num_iteration=booster.best_iteration)
            arr[test] = apply_isotonic(calib, pt).astype(np.float32)
        print(f"  [{platform}] fold w={w}: test {datetime.fromtimestamp(start):%m-%d %H:%M} ~ "
              f"{datetime.fromtimestamp(min(end, tmax)):%m-%d %H:%M} n={int(test.sum())}")

    # 逐轮 → 池子 + 时间序列
    r_idx = _rounds_index(rounds)
    series = {}       # title -> [[t, p6h, p24h, pos], ...]
    entered = {}      # title -> first t in pool
    in_pool = set()
    valid_mask = ~np.isnan(pred24)
    for i, a, b, its in r_idx:
        if b <= a:
            continue
        tstr = rounds[i][0].strftime("%Y-%m-%d %H:%M")
        if ts[a] < win_start:
            continue
        row_p = []
        for k in range(b - a):
            gi = a + k
            if not valid_mask[gi]:
                continue
            title, p = its[k]
            p6 = float(pred6[gi])
            p24 = float(pred24[gi])
            rec = series.setdefault(title, [])
            if rec and rec[-1][0] == tstr:
                # 同标题同一轮只留一条
                rec[-1] = [tstr, round(p6, 3), round(p24, 3), p]
            else:
                rec.append([tstr, round(p6, 3), round(p24, 3), p])
            row_p.append((p24, title, p6, p))
        row_p.sort(reverse=True)
        for p24, title, p6, p in row_p[:POOL_K]:
            in_pool.add(title)
            if title not in entered:
                entered[title] = tstr

    # 只保留池内出现过的 + 事件簇成员 + 当前预测词条（控制体积）
    keep = set(in_pool)
    try:
        with open(os.path.join(DATA_DIR, "events.json"), encoding="utf-8") as f:
            ev = json.load(f)
        for e in ev.get("events", []):
            for m in e.get("members", []):
                if m.get("platform") == platform:
                    keep.add(m["title"])
    except Exception:
        pass
    try:
        with open(os.path.join(DATA_DIR, f"predictions_{platform}.json"), encoding="utf-8") as f:
            pr = json.load(f)
        keep |= set((pr.get("items") or {}).keys())
    except Exception:
        pass

    out_series = {t: v for t, v in series.items() if t in keep and v}
    out_entered = {t: entered[t] for t in out_series if t in entered}
    payload = {
        "platform": platform, "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "window": [datetime.fromtimestamp(win_start).strftime("%Y-%m-%d %H:%M"),
                   datetime.fromtimestamp(tmax).strftime("%Y-%m-%d %H:%M")],
        "pool_k": POOL_K,
        "n_series": len(out_series), "n_entered": len(out_entered),
        "series": out_series, "entered": out_entered,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[pred_history] {platform}: series={len(out_series)} entered={len(out_entered)} "
          f"-> {out_path} ({os.path.getsize(out_path)/1024:.0f}KB)")
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", choices=["weibo", "douyin", "bilibili", "reddit", "x"], required=True)
    ap.add_argument("--panel", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    build(a.platform, a.panel, a.out)
