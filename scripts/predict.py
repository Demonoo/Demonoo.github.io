# -*- coding: utf-8 -*-
"""热榜趋势预测 · 每小时推理（接在 analyze.py 之后跑）。

读取本轮 data/hotspots.json（或 douyin_hotspots.json）里已由 analyze.py 写好的
词条轨迹字段（在榜小时 / 连续轮数 / 榜位斜率 / 热度增速 …），用
train_predictor.py 产出的 LightGBM 模型输出两个概率：

    p6h  : 6 小时后仍在榜的概率
    p24h : 24 小时内成为大热门（累计在榜 ≥K 轮）的概率

并生成 data/predictions_{platform}.json（逐条概率 + 四个榜单 + 回测摘要）。
模型文件缺失或依赖不可用时优雅降级：写 available=false，不影响主数据管线。
"""
import argparse
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from trend_features import build_rows, encode  # noqa: E402

BASE = os.path.dirname(HERE)
DATA_DIR = os.path.join(BASE, "data")

PLATFORM_FILES = {
    "weibo": {"hot": "hotspots.json", "other": "douyin_hotspots.json", "out": "predictions_weibo.json"},
    "douyin": {"hot": "douyin_hotspots.json", "other": "hotspots.json", "out": "predictions_douyin.json"},
    "bilibili": {"hot": "bilibili_hotspots.json", "other": "hotspots.json", "out": "predictions_bilibili.json"},
    "reddit": {"hot": "reddit_hotspots.json", "other": "hotspots.json", "out": "predictions_reddit.json"},
    "x": {"hot": "x_hotspots.json", "other": "hotspots.json", "out": "predictions_x.json"},
}

POOL_K = 12  # 大热门预选池：按 p24h 取前 K 条（与 pred_history.py 的池子口径一致）

STOP_KW = {"男子", "女子", "女孩", "男孩", "女生", "男生", "老人", "官方", "通报",
           "回应", "声明", "网友", "专家", "媒体", "后续", "进展", "曝光", "视频",
           "直播", "热搜", "评论", "一个", "什么", "为什么", "怎么", "这些", "那些"}


def _other_keywords(hot):
    """其他平台当前热点：核心词 → 榜位（用于跨平台共振）。"""
    try:
        with open(os.path.join(DATA_DIR, hot), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {}, ""
    kw = {}
    for it in d.get("items", []):
        for k in (it.get("核心话题词") or []):
            kk = str(k).strip().replace("#", "").lower()
            if len(kk) >= 2 and kk not in STOP_KW:
                kw.setdefault(kk, []).append((it.get("榜位") or 99, it.get("title", "")))
    return kw, d.get("updated_at", "")


def _resonance(items, other_kw):
    """同榜词条在另一平台出现的命中（共享核心词 ≥1 个）。"""
    out = {}
    for it in items:
        hits = {}
        for k in (it.get("核心话题词") or []):
            kk = str(k).strip().replace("#", "").lower()
            for pos, title in other_kw.get(kk, ()):
                if title == it["title"]:
                    continue
                cur = hits.get(title)
                if cur is None or pos < cur[0]:
                    hits[title] = (pos, kk)
        if hits:
            top = sorted(hits.items(), key=lambda x: x[1][0])[:3]
            out[it["title"]] = {
                "n": len(hits),
                "kw": top[0][1][1],
                "titles": [t for t, _ in top],
                "best_pos": min(v[0] for v in hits.values()),
            }
    return out


def _apply_calib(calib, p):
    xs, ys = calib["x"], calib["y"]
    # 分段线性插值（与 np.interp 等价，免 numpy 依赖）
    if p <= xs[0]:
        return ys[0]
    if p >= xs[-1]:
        return ys[-1]
    lo, hi = 0, len(xs) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if xs[mid] <= p:
            lo = mid
        else:
            hi = mid
    span = xs[hi] - xs[lo]
    if span <= 0:
        return ys[lo]
    w = (p - xs[lo]) / span
    return ys[lo] + w * (ys[hi] - ys[lo])




def _load_json(name):
    try:
        with open(os.path.join(DATA_DIR, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _match_event(title, events):
    """当前词条 → 所属事件簇（按锚点在标题中是否出现，命中取最长锚点）。"""
    low = title.lower()
    best = None
    for e in events:
        for a in e.get("anchors") or [e.get("anchor") or ""]:
            if a and len(a) >= 2 and a.lower() in low:
                if best is None or len(a) > best[0]:
                    best = (len(a), e)
    return best[1] if best else None

def predict(platform):
    cfg = PLATFORM_FILES[platform]
    out_path = os.path.join(DATA_DIR, cfg["out"])
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    try:
        with open(os.path.join(DATA_DIR, cfg["hot"]), encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"[predict] 读取热榜失败：{e}")
        return 1
    items = [it for it in data.get("items", []) if it.get("title") and it.get("榜位") is not None]
    if not items:
        print("[predict] 无可用词条，跳过")
        return 0
    updated_at = data.get("updated_at") or now
    try:
        t_dt = datetime.strptime(updated_at, "%Y-%m-%d %H:%M")
    except Exception:
        t_dt = datetime.now()

    meta_path = os.path.join(DATA_DIR, f"model_{platform}_meta.json")
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        import lightgbm as lgb
    except Exception as e:
        payload = {"platform": platform, "updated_at": updated_at, "generated_at": now,
                   "available": False, "reason": f"模型或依赖不可用：{e}", "items": {}, "boards": {}}
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        print(f"[predict] 降级写出（模型/依赖缺失）：{e}")
        return 0

    rows = build_rows(items, t_dt)
    X = encode(rows, meta["encoders"])
    preds = {}
    for name in ("p6h", "p24h"):
        mpath = os.path.join(DATA_DIR, f"model_{platform}_{name}.txt")
        booster = lgb.Booster(model_file=mpath)
        raw = booster.predict(X)
        calib = meta["models"][name]["calibration"]
        preds[name] = [max(0.0, min(1.0, _apply_calib(calib, float(p)))) for p in raw]

    # 跨平台共振（另一平台文件可能稍滞一轮，不影响使用）
    other_kw, other_at = _other_keywords(cfg["other"])
    reso = _resonance(items, other_kw)

    # 事件簇（每周重训产出）与入池时间（pred_history 产出）
    ev_file = _load_json("events.json")
    ev_all = (ev_file.get("events") or []) + (ev_file.get("archive") or [])
    ph = _load_json(f"pred_history_{platform}.json")
    entered_map = ph.get("entered") or {}

    out_items = {}
    item_event = {}
    for i, it in enumerate(items):
        rec = {"p6h": round(preds["p6h"][i], 4), "p24h": round(preds["p24h"][i], 4),
               "pos": it.get("榜位"), "streak": it.get("连续轮数")}
        if it["title"] in reso:
            rec["x"] = reso[it["title"]]["n"]
        ev = _match_event(it["title"], ev_all)
        if ev is not None:
            rec["ev"] = ev["id"]
            item_event[it["title"]] = ev
        out_items[it["title"]] = rec

    def brief(it):
        t = it["title"]
        r = out_items[t]
        return {"title": t, "pos": it.get("榜位"), "hot": it.get("热度"),
                "p6h": r["p6h"], "p24h": r["p24h"],
                "domain": it.get("创作领域") or "", "x": r.get("x", 0)}

    movers = sorted([it for it in items if (it.get("榜位") or 99) > 10],
                    key=lambda it: -out_items[it["title"]]["p24h"])[:8]
    newcomers = sorted([it for it in items if (it.get("连续轮数") or 1) <= 1],
                       key=lambda it: -out_items[it["title"]]["p6h"])[:8]
    leaders = sorted(items, key=lambda it: (-out_items[it["title"]]["p24h"],
                                            -out_items[it["title"]]["p6h"]))[:8]
    resonance = sorted([it for it in items if it["title"] in reso],
                       key=lambda it: (-reso[it["title"]]["n"], -out_items[it["title"]]["p24h"]))[:8]

    # 大热门预选池（按 p24h 取 Top K），并标注黑马（榜位 >10 或新上榜）
    def pool_brief(it):
        t = it["title"]
        r = out_items[t]
        ev = item_event.get(t)
        return {"title": t, "pos": it.get("榜位"), "hot": it.get("热度"),
                "p6h": r["p6h"], "p24h": r["p24h"],
                "domain": it.get("创作领域") or "",
                "streak": it.get("连续轮数"), "x": r.get("x", 0),
                "entered": entered_map.get(t) or updated_at,
                "dark": bool((it.get("榜位") or 99) > 10),
                "ev": ({"id": ev["id"], "name": ev["name"], "tier": ev["tier"],
                        "rounds": ev["rounds"], "titles": ev["titles"],
                        "span_h": ev["span_h"], "derived_n": ev["derived_n"]} if ev else None)}

    pool_sorted = sorted(items, key=lambda it: (-out_items[it["title"]]["p24h"],
                                                -out_items[it["title"]]["p6h"]))[:POOL_K]
    pool = [pool_brief(it) for it in pool_sorted]
    dark_horses = [x for x in pool if x["dark"]]

    bt_sum = {}
    for name in ("p6h", "p24h"):
        s = (meta.get("backtest", {}).get(name, {}) or {}).get("summary", {}) or {}
        bt_sum[name] = {k: s.get(k) for k in ("ap", "base_ap", "ap_lift", "auc", "p_at_10",
                                              "base_p_at_10", "pos_rate", "n_folds")}

    payload = {
        "platform": platform,
        "updated_at": updated_at,
        "generated_at": now,
        "available": True,
        "model": meta.get("version", "lgbm-v1"),
        "trained_at": meta.get("trained_at", ""),
        "labels": meta.get("labels", {}),
        "n": len(items),
        "other_updated_at": other_at,
        "items": out_items,
        "pool_k": POOL_K,
        "pool": pool,
        "dark_horses": dark_horses,
        "boards": {
            "leaders": [brief(it) for it in leaders],
            "movers": [brief(it) for it in movers],
            "newcomers": [brief(it) for it in newcomers],
            "resonance": [{**brief(it), "res": reso[it["title"]]} for it in resonance],
        },
        "backtest": bt_sum,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[predict] {platform}: {len(items)} 条 → {out_path} "
          f"(p6h mean={sum(preds['p6h'])/len(items):.3f}, p24h mean={sum(preds['p24h'])/len(items):.3f})")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", choices=["weibo", "douyin", "bilibili", "reddit", "x"], default="weibo")
    args = ap.parse_args()
    sys.exit(predict(args.platform))
