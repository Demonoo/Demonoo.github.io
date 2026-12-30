# -*- coding: utf-8 -*-
"""热榜词条特征工程（训练 / 推理共用，纯标准库，无第三方依赖）。

输入统一为「一条词条 + 本轮上下文」，输出定长数值向量。
字段全部来自 analyze.py 写入 hotspots.json 的当轮快照，推理时不依赖历史文件。
"""
import math

# 数值特征（顺序固定，训练与推理必须一致）
NUM_FEATURES = [
    "pos", "pos_rel", "log_hot", "rel_hot", "hot_share", "hot_pct",
    "pos_pct_dom", "span_h", "streak", "rounds", "pos_slope", "hot_gain",
    "is_new", "is_returning", "rounds_gap", "span_rate",
    "hour", "dow", "title_len", "cluster_size",
]
# 类别特征（整数编码，编码映射存在模型元数据里）
CAT_FEATURES = ["domain", "sentiment", "form", "nature", "label_tier"]

FEATURES = NUM_FEATURES + CAT_FEATURES

SENTIMENT = {"负面": 1, "中性": 2, "正面": 3}

# 标签强度分档：有明确榜单标签的词条，短期热度更强
LABEL_TIERS = {
    "": 0, "新": 1, "热": 2, "沸": 3, "爆": 4,
    "挑战": 2, "首发": 2, "独家": 2, "热议": 1, "辟谣": 1,
}


def _num(v, default=0.0):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except Exception:
        return default


def _cluster_sizes(items):
    """同榜词条按「核心话题词」重叠聚类的大小（含自身）。

    反映同一事件在本轮榜单里被拆成多少条，是「大热门」的强信号之一。
    """
    kws = []
    for it in items:
        s = set()
        for k in (it.get("核心话题词") or []):
            k = str(k).strip().replace("#", "")
            if len(k) >= 2:
                s.add(k.lower())
        kws.append(s)
    n = len(items)
    out = [0] * n
    # 倒排：词 → 词条下标
    inv = {}
    for i, s in enumerate(kws):
        for k in s:
            inv.setdefault(k, []).append(i)
    for i, s in enumerate(kws):
        hit = set()
        for k in s:
            hit.update(inv.get(k, ()))
        out[i] = len(hit)
    return out


def build_rows(items, t_dt=None):
    """把一轮 hotspots.json 的 items 转成特征行列表（与 items 同序）。

    t_dt: 用于 hour/dow 特征的 datetime（默认取 now）。
    """
    if t_dt is None:
        from datetime import datetime
        t_dt = datetime.now()
    n = max(len(items), 1)
    hots = [_num(it.get("热度")) for it in items]
    pos_list = [_num(it.get("榜位"), 99) for it in items]
    hot_sorted = sorted(hots)
    med_hot = hot_sorted[len(hot_sorted) // 2] if hot_sorted else 1.0
    if med_hot <= 0:
        med_hot = 1.0
    max_hot = max(hots) if hots else 1.0
    if max_hot <= 0:
        max_hot = 1.0
    # 本轮内热度百分位：越高 = 相对越热
    hot_rank = {}
    for it, h in zip(items, hots):
        hot_rank[id(it)] = (sum(1 for x in hots if x > h) + 1) / n
    # 同领域内热度百分位（cohort 归一）
    by_dom = {}
    for it, h in zip(items, hots):
        d = (it.get("创作领域") or "未知").strip() or "未知"
        by_dom.setdefault(d, []).append(h)
    dom_sorted = {d: sorted(v) for d, v in by_dom.items()}
    clusters = _cluster_sizes(items)

    rows = []
    for idx, it in enumerate(items):
        h = hots[idx]
        pos = pos_list[idx]
        d = (it.get("创作领域") or "未知").strip() or "未知"
        arr = dom_sorted.get(d) or [h]
        pos_pct_dom = (sum(1 for x in arr if x > h) + 1) / len(arr)
        lab = str(it.get("标签") or "").strip()
        rows.append({
            "pos": pos,
            "pos_rel": pos / n,
            "log_hot": math.log1p(max(h, 0.0)),
            "rel_hot": min(max(h / med_hot, 0.01), 50.0),
            "hot_share": min(max(h / max_hot, 0.0), 1.0),
            "hot_pct": hot_rank[id(it)],
            "pos_pct_dom": pos_pct_dom,
            "span_h": _num(it.get("在榜小时")),
            "streak": _num(it.get("连续轮数"), 1.0),
            "rounds": _num(it.get("在榜轮数"), 1.0),
            "pos_slope": max(min(_num(it.get("榜位斜率")), 50.0), -50.0),
            "hot_gain": max(min(_num(it.get("热度增速")), 10.0), -0.95),
            "is_new": 1.0 if _num(it.get("连续轮数"), 1.0) <= 1 else 0.0,
            "is_returning": 1.0 if _num(it.get("在榜轮数"), 1.0) > _num(it.get("连续轮数"), 1.0) else 0.0,
            "rounds_gap": max(_num(it.get("在榜轮数"), 1.0) - _num(it.get("连续轮数"), 1.0), 0.0),
            "span_rate": _num(it.get("在榜小时")) / max(_num(it.get("连续轮数"), 1.0), 1.0),
            "hour": float(t_dt.hour),
            "dow": float(t_dt.weekday()),
            "title_len": float(len(str(it.get("title") or ""))),
            "cluster_size": float(clusters[idx]),
            # 类别原始值（编码在 encode 阶段做）
            "_domain": d,
            "_sentiment": (it.get("情感倾向") or "中性").strip() or "中性",
            "_form": (it.get("内容形态") or "未知").strip() or "未知",
            "_nature": (it.get("话题性质") or "未知").strip() or "未知",
            "_label_tier": str(LABEL_TIERS.get(lab, 0)),
        })
    return rows


def make_encoders(rows):
    """从训练样本学类别编码（0 保留给未知）。"""
    maps = {}
    for col, key in (("domain", "_domain"), ("sentiment", "_sentiment"),
                     ("form", "_form"), ("nature", "_nature"), ("label_tier", "_label_tier")):
        vals = sorted({r[key] for r in rows})
        maps[col] = {v: i + 1 for i, v in enumerate(vals)}
    return maps


def encode(rows, encoders):
    """行 → 特征矩阵（list[list[float]]）。未登录类别一律编码 0。"""
    X = []
    for r in rows:
        row = [float(r[f]) for f in NUM_FEATURES]
        for col, key in (("domain", "_domain"), ("sentiment", "_sentiment"),
                         ("form", "_form"), ("nature", "_nature"), ("label_tier", "_label_tier")):
            row.append(float(encoders.get(col, {}).get(r[key], 0)))
        X.append(row)
    return X


def category_names(encoders):
    """类别取值表（推理时给前端/日志做可读解释，不参与特征）。"""
    return {k: list(v.keys()) for k, v in encoders.items()}
