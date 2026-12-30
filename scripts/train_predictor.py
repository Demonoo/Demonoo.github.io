# -*- coding: utf-8 -*-
"""热榜预测模型 · 训练与时间滚动回测。

用法（在仓库根目录）：
    python scripts/train_predictor.py --platform weibo --panel panel/weibo_panel.jsonl
    python scripts/train_predictor.py --platform douyin --panel panel/douyin_panel.jsonl

产物：
    data/model_{platform}.txt         LightGBM 模型（文本，纯推理用）
    data/model_{platform}_meta.json   编码映射 / 校准曲线 / 回测指标 / 标签定义

标签定义（T 时刻词条 → 未来）：
    p6h  : 6 小时后（±1h 对齐）仍在榜
    p24h : 未来 24h 成为大热门 = 24h 内累计在榜轮数 ≥ K（K 按平台在榜节奏设：
           微博 6 / 抖音 16）。用「累计在榜轮数」而不是「24h 后还在榜」，是因为
           微博热榜半衰期只有几小时，24h 后仍在榜的样本 <0.5%，学不出东西；
           「曾进 Top5」高度由当前榜位决定（基线本身就强），作为学习目标信号弱。
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from trend_features import (FEATURES, NUM_FEATURES, CAT_FEATURES, build_rows,  # noqa: E402
                            make_encoders, encode, category_names)

BASE = os.path.dirname(HERE)
DATA_DIR = os.path.join(BASE, "data")

# 平台参数：K = 未来 24h 内累计在榜多少轮算「大热门」
PLATFORM_CFG = {
    "weibo": {"K": 6, "panel": "weibo_panel.jsonl"},
    "douyin": {"K": 16, "panel": "douyin_panel.jsonl"},
    # B站热搜每小时轮动快，阈值同微博；Reddit 热帖停留久，阈值取 12
    "bilibili": {"K": 6, "panel": "bilibili_panel.jsonl"},
    "reddit": {"K": 12, "panel": "reddit_panel.jsonl"},
    "x": {"K": 8, "panel": "x_panel.jsonl"},
}

# 新平台历史轮次不够时跳过训练（2h 一轮 × 84 轮 ≈ 7 天，等标签成熟再出模型）
MIN_ROUNDS = 84

LGB_PARAMS = {
    "objective": "binary",
    "metric": "binary_logloss",
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_data_in_leaf": 100,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "lambda_l2": 1.0,
    "verbosity": -1,
    "seed": 42,
    "num_threads": 4,
}


# ---------------- 指标 ----------------

def auc_roc(y, s):
    y = np.asarray(y, dtype=np.float64)
    s = np.asarray(s, dtype=np.float64)
    n1 = y.sum()
    n0 = len(y) - n1
    if n1 == 0 or n0 == 0:
        return float("nan")
    order = np.argsort(s, kind="mergesort")
    s_sorted = s[order]
    # 平均秩（处理并列）
    ranks = np.empty(len(s), dtype=np.float64)
    i = 0
    while i < len(s):
        j = i
        while j + 1 < len(s) and s_sorted[j + 1] == s_sorted[i]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        ranks[i:j + 1] = avg
        i = j + 1
    r = np.empty(len(s), dtype=np.float64)
    r[order] = ranks
    return float((r[y == 1].sum() - n1 * (n1 + 1) / 2.0) / (n1 * n0))


def average_precision(y, s):
    y = np.asarray(y, dtype=np.float64)
    s = np.asarray(s, dtype=np.float64)
    if y.sum() == 0:
        return float("nan")
    order = np.argsort(-s, kind="mergesort")
    y_sorted = y[order]
    tp = np.cumsum(y_sorted)
    prec = tp / np.arange(1, len(y) + 1)
    return float((prec * y_sorted).sum() / y.sum())


def precision_at_k(y, s, k):
    y = np.asarray(y)
    s = np.asarray(s)
    order = np.argsort(-s, kind="mergesort")[:k]
    return float(y[order].mean()) if len(order) else float("nan")


# ---------------- 保序回归（isotonic，PAV 算法） ----------------

def fit_isotonic(y, p, w=None):
    y = np.asarray(y, dtype=np.float64)
    p = np.asarray(p, dtype=np.float64)
    order = np.argsort(p, kind="mergesort")
    p_s, y_s = p[order], y[order]
    w_s = np.ones(len(p)) if w is None else np.asarray(w, dtype=np.float64)[order]
    # 块：sum_y, sum_w, max_x
    blocks = []
    for x, yy, ww in zip(p_s, y_s, w_s):
        blocks.append([yy * ww, ww, x])
        while len(blocks) >= 2 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            b = blocks.pop()
            a = blocks[-1]
            a[0] += b[0]
            a[1] += b[1]
            a[2] = b[2]
    xs, ys = [], []
    for sy, sw, mx in blocks:
        if xs and mx == xs[-1]:
            ys[-1] = sy / sw
            continue
        xs.append(float(mx))
        ys.append(float(sy / sw))
    return {"x": xs, "y": ys}


def apply_isotonic(calib, p):
    return np.interp(np.asarray(p, dtype=np.float64), calib["x"], calib["y"])


# ---------------- 数据 ----------------

def load_panel(path):
    rounds = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            rounds.append((datetime.strptime(r["t"], "%Y-%m-%d %H:%M"), r["items"]))
    return rounds


def _future_idx(ts, i, hours, lo=-0.5, hi=1.5):
    target = ts[i] + hours * 3600
    j = int(np.searchsorted(ts, target))
    if j >= len(ts):
        return None
    if not (ts[j] >= target + lo * 3600 and ts[j] <= target + hi * 3600):
        return None
    return j


def build_samples(rounds, platform):
    """返回 (rows, y6, y24, ts_arr, titles, pos_arr)，y 为 nan 表示标签未成熟。"""
    cfg = PLATFORM_CFG[platform]
    K = cfg["K"]
    ts = np.array([t.timestamp() for t, _ in rounds], dtype=np.float64)
    tlist = [t for t, _ in rounds]
    sets = [set(it["title"] for it in items) for _, items in rounds]
    posmaps = [{it["title"]: it.get("pos") for it in items} for _, items in rounds]
    rows, y6, y24, st, pos_arr = [], [], [], [], []
    for i, (t, items) in enumerate(rounds):
        j6 = _future_idx(ts, i, 6)
        j_end = int(np.searchsorted(ts, ts[i] + 24 * 3600, side="right")) - 1
        valid24 = j_end > i and ts[j_end] >= ts[i] + 24 * 3600 - 0.5 * 3600
        feats = build_rows(items, t)
        for k, it in enumerate(items):
            if it.get("pos") is None:
                continue
            title = it["title"]
            a6 = float("nan")
            if j6 is not None:
                a6 = 1.0 if title in sets[j6] else 0.0
            a24 = float("nan")
            if valid24:
                cnt = 0
                for j in range(i + 1, j_end + 1):
                    if title in sets[j]:
                        cnt += 1
                a24 = 1.0 if cnt >= K else 0.0
            rows.append(feats[k])
            y6.append(a6)
            y24.append(a24)
            st.append(ts[i])
            pos_arr.append(float(it["pos"]))
    return rows, np.array(y6), np.array(y24), np.array(st), np.array(pos_arr)


# ---------------- 训练单模型 ----------------

def _fit_one(X, y, mask_train, mask_valid, X_all=None, rounds=300):
    import lightgbm as lgb
    tr = mask_train & ~np.isnan(y)
    va = mask_valid & ~np.isnan(y)
    dtr = lgb.Dataset(X[tr], label=y[tr], feature_name=FEATURES,
                      categorical_feature=[FEATURES.index(c) for c in CAT_FEATURES],
                      free_raw_data=False)
    dva = lgb.Dataset(X[va], label=y[va], reference=dtr, free_raw_data=False)
    booster = lgb.train(LGB_PARAMS, dtr, num_boost_round=rounds,
                        valid_sets=[dva],
                        callbacks=[lgb.early_stopping(50, verbose=False)])
    pv = booster.predict(X[va], num_iteration=booster.best_iteration)
    calib = fit_isotonic(y[va], pv)
    return booster, calib


def backtest(X, y, ts, pos, platform, name, n_weeks=4):
    """时间滚动回测：最后 n 周逐周留出，训练只用标签已成熟的更早样本。"""
    tmax = ts.max()
    folds = []
    for w in range(n_weeks - 1, -1, -1):
        end = tmax - w * 7 * 86400
        start = end - 7 * 86400
        train = ts <= (start - 24 * 3600)
        valid = (ts > (start - 24 * 3600 - 14 * 86400)) & (ts <= (start - 24 * 3600))
        test = (ts >= start) & (ts < end) & ~np.isnan(y)
        if test.sum() < 200 or (~np.isnan(y) & train).sum() < 500:
            continue
        booster, calib = _fit_one(X, y, train, valid, None)
        pt = booster.predict(X[test], num_iteration=booster.best_iteration)
        pt_cal = apply_isotonic(calib, pt)
        yt = y[test]
        # 基线：按当前榜位排序（榜位越靠前分越高）
        base = -pos[test]
        m = {
            "test_from": datetime.fromtimestamp(float(ts[test].min())).strftime("%Y-%m-%d %H:%M"),
            "test_to": datetime.fromtimestamp(float(ts[test].max())).strftime("%Y-%m-%d %H:%M"),
            "n": int(test.sum()), "pos_rate": round(float(yt.mean()), 4),
            "ap": round(average_precision(yt, pt_cal), 4),
            "auc": round(auc_roc(yt, pt_cal), 4),
            "p_at_10": round(precision_at_k(yt, pt_cal, 10), 4),
            "base_ap": round(average_precision(yt, base), 4),
            "base_auc": round(auc_roc(yt, base), 4),
            "base_p_at_10": round(precision_at_k(yt, base, 10), 4),
            "ap_lift": round(float(average_precision(yt, pt_cal) /
                                   max(average_precision(yt, base), 1e-9)), 4),
        }
        folds.append(m)
    if not folds:
        return {"target": name, "folds": [], "summary": {}}
    keys = ["ap", "auc", "p_at_10", "base_ap", "base_auc", "base_p_at_10", "ap_lift", "pos_rate"]
    summary = {k: round(float(np.mean([f[k] for f in folds])), 4) for k in keys}
    summary["n_folds"] = len(folds)
    return {"target": name, "folds": folds, "summary": summary}


def train_platform(platform, panel_path=None):
    import lightgbm as lgb
    cfg = PLATFORM_CFG[platform]
    panel_path = panel_path or os.path.join(BASE, "panel", cfg["panel"])
    rounds = load_panel(panel_path)
    if len(rounds) < MIN_ROUNDS:
        print(f"[{platform}] 历史轮次不足（{len(rounds)} < {MIN_ROUNDS}），跳过训练，等样本累积")
        return
    rows, y6, y24, ts, pos = build_samples(rounds, platform)
    X = np.asarray(encode(rows, make_encoders(rows)), dtype=np.float32)
    print(f"[{platform}] samples={len(rows)}  y6_pos={np.nanmean(y6):.3f}  "
          f"y24_pos={np.nanmean(y24):.3f}  rounds={len(rounds)}")

    report = {"platform": platform, "trained_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
              "samples": int(len(rows)), "K": cfg["K"],
              "panel_range": [rounds[0][0].strftime("%Y-%m-%d %H:%M"),
                              rounds[-1][0].strftime("%Y-%m-%d %H:%M")],
              "backtest": {}, "models": {}}

    for name, y in (("p6h", y6), ("p24h", y24)):
        bt = backtest(X, y, ts, pos, platform, name)
        report["backtest"][name] = bt
        s = bt["summary"]
        print(f"  [{name}] AP={s.get('ap')} (base {s.get('base_ap')}, lift {s.get('ap_lift')}x) "
              f"AUC={s.get('auc')} P@10={s.get('p_at_10')} (base {s.get('base_p_at_10')}) "
              f"folds={s.get('n_folds')}")

    # 最终模型：全部成熟样本；验证集 = 最后 14 天（早停 + 保序校准）
    tmax = ts.max()
    train = ts <= (tmax - 24 * 3600)
    valid = ts > (tmax - 24 * 3600 - 14 * 86400)
    encoders = make_encoders(rows)
    for name, y in (("p6h", y6), ("p24h", y24)):
        booster, calib = _fit_one(X, y, train, valid & train, None)
        mpath = os.path.join(DATA_DIR, f"model_{platform}_{name}.txt")
        booster.save_model(mpath)
        report["models"][name] = {"best_iteration": int(booster.best_iteration),
                                  "calibration": calib}
        print(f"  [{name}] final model saved -> {mpath} (trees={booster.best_iteration})")

    meta = {
        "version": "lgbm-v1",
        "platform": platform,
        "trained_at": report["trained_at"],
        "panel_range": report["panel_range"],
        "samples": report["samples"],
        "features": FEATURES,
        "categorical": CAT_FEATURES,
        "encoders": encoders,
        "category_names": category_names(encoders),
        "labels": {
            "p6h": "6h 后（±1h 对齐）仍在榜的概率",
            "p24h": f"未来 24h 成为大热门（24h 内累计在榜 ≥{cfg['K']} 轮）的概率",
        },
        "models": report["models"],
        "backtest": report["backtest"],
    }
    with open(os.path.join(DATA_DIR, f"model_{platform}_meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(BASE, "panel", f"backtest_{platform}.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(f"[{platform}] meta saved. backtest -> panel/backtest_{platform}.json")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", choices=["weibo", "douyin", "bilibili", "reddit", "x"], required=True)
    ap.add_argument("--panel", default=None)
    a = ap.parse_args()
    train_platform(a.platform, a.panel)
