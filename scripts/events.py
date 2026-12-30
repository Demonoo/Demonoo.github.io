# -*- coding: utf-8 -*-
"""大热门事件簇提炼（每周重训时跑一次，产出 data/events.json）。

为什么需要它：热榜词条是「一条标题」级别的，同一个事件会被拆成多条标题
（Anthropic 销毁书籍 → 知识禁运 → 收书 85 万公斤 → 全球程序员反击 Anthropic），
单条词条生命周期都很短（1~4 小时），但事件簇可以跨天甚至跨周：
  - 词条簇：同一事件的不同标题按「共享关键词 + 时间相邻（默认 96h）」并查集聚类
  - 生命周期：簇级 span_h（首末出现跨度）、rounds（累计在榜轮次）、active_days
  - 衍生关系：晚于簇起点 24h 才出现的成员词条标记为「衍生」，记录 lag_h
  - 跨平台：微博 / 抖音同锚点且时间相邻（默认 72h）的簇合并，孤立标题按锚点补挂

纯标准库、确定性输出（无 LLM、无随机）。
"""
import argparse
import collections
import json
import os
import re
import zlib
from datetime import datetime, timedelta

PLATFORMS = ("weibo", "douyin", "bilibili", "reddit", "x")

LAT = re.compile(r"[A-Za-z]+")
DIGIT = re.compile(r"\d")

# 泛词不进图（即使 df 小也不能作为事件锚点 —— 否则会把无关事件桥接在一起）
STOP = set("""
回应 通报 官方 网友 视频 现场 最新 消息 发布 宣布 曝光 后续 记者 独家 热搜 话题 事件
公司 孩子 女子 男子 警方 医生 法院 判决 调查 情况 问题 时间 今天 明天 今年 中国 美国
全球 世界 国家 中央 新闻 媒体 专家 评论 提醒 注意 警惕 直播 突发 快讯 热点 热议 关注
扩散 转发 收藏 点赞 上市 发布会 新品 价格 降价 涨价 官方回应 最新消息 互联网 公司回应
工作人员 当事人 网友热议 警方通报 情况通报 最新进展 后续来了 视频曝光 咋回事 为什么
""".split())

LATIN_STOP = {"ai", "tv", "vs", "app", "ip", "cp", "vlog", "mv", "pk", "ok", "up", "web"}

# 通用事件词缀：中文词条若以这些词结尾，说明是「事情本身」而非「主体」，不能当锚点连边
# （否则「DeepSeek 发布补偿方案」会把「白鹿工作室公布见面会补偿方案」桥接成同一事件）
GENERIC_SUFFIX = (
    "方案", "回应", "声明", "通报", "公告", "通知", "发布会", "见面会", "演唱会", "工作室",
    "补偿", "故障", "崩溃", "风波", "争议", "话题", "活动", "消息", "视频", "现场", "直播",
    "节目", "舞台", "造型", "官宣", "恋情", "门票", "福利", "周边", "名单", "进展", "结果",
    "原因", "影响", "细节", "过程", "情况", "问题", "措施", "政策", "规定", "标准", "调整",
    "变化", "后续", "回应", "辟谣", "起诉", "判决", "道歉", "处罚", "罚款", "整改", "下架",
)


def _generic(tok):
    if re.match(r"^[a-z]+$", tok):
        return False
    return any(tok.endswith(x) for x in GENERIC_SUFFIX)

# 关键词里含这些虚词/泛指字的一律不要（LLM 关键词里混进了「我的年度」「的年度」这类碎片）
GLUE = set("的了是在有和与将被把对就都也很太吗吧啊哦个这那们我你他她它上下里中后前时说要会能哪又再还只才别没")

DF_CAP = {"latin": 45, 3: 4, 4: 8}

# 人工种子事件：同一梗的不同说法之间没有共享关键词，锚点聚类拼不起来，用模式串强制归并
# （如「跳错埃及舞的人模仿挑战」12-22 与「替法老疼的人」12-28 是同一个「埃及法老」梗的衍生）
SEEDS = [
    {"name": "埃及法老", "patterns": ["埃及舞", "替法老疼", "埃及法老"],
     "anchors": ["埃及舞", "法老疼", "埃及法老"], "min_rounds": 20},
]


def _cap(tok):
    if re.match(r"^[a-z]+$", tok):
        return DF_CAP["latin"]
    return DF_CAP.get(len(tok), 12)


def eligible(tok, df):
    if _generic(tok):
        return False
    d = df.get(tok, 0)
    return 2 <= d <= _cap(tok)


class UnionFind:
    def __init__(self, keys):
        self.p = {k: k for k in keys}

    def find(self, x):
        p = self.p
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def title_tokens(title, kw):
    out = set()
    low = title.lower()
    for m in LAT.finditer(title):
        w = m.group(0).lower()
        if len(w) >= 2 and w not in LATIN_STOP:
            out.add(w)
    for k in kw or ():
        k = str(k).strip().lower().replace("#", "")
        if len(k) < 3 or k in STOP or k in LATIN_STOP or DIGIT.search(k):
            continue  # 两字关键词太泛（"阳光""时候"），只用来命名剧情/不用于连边
        if any(ch in GLUE for ch in k):
            continue
        if k not in low:  # LLM 关键词可能和标题无关（噪声），必须在标题里出现
            continue
        out.add(k)
    return out


def load_panel(panel_dir, platform):
    info, rounds = {}, []
    path = os.path.join(panel_dir, f"{platform}_panel.jsonl")
    with open(path, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            t = datetime.strptime(r["t"], "%Y-%m-%d %H:%M")
            items = {}
            for it in r["items"]:
                ti = it.get("title") or ""
                if not ti:
                    continue
                pos = it.get("pos")
                items[ti] = pos
                rec = info.get(ti)
                if rec is None:
                    rec = info[ti] = {"first": t, "last": t, "rounds": 0, "min_pos": 99,
                                      "kw": set(), "plat": platform}
                if t < rec["first"]:
                    rec["first"] = t
                if t > rec["last"]:
                    rec["last"] = t
                rec["rounds"] += 1
                if pos:
                    rec["min_pos"] = min(rec["min_pos"], pos)
                for k in (it.get("核心话题词") or ()):
                    rec["kw"].add(str(k))
            rounds.append((r["t"], t, items))
    return info, rounds


def cluster_platform(platform, panel_dir, window_h=96, max_titles=60, max_span_d=21):
    """单平台：按共享锚点 + 时间相邻并查集聚类。"""
    info, rounds = load_panel(panel_dir, platform)
    toks = {}
    df = collections.Counter()
    for ti, rec in info.items():
        s = title_tokens(ti, rec["kw"])
        toks[ti] = s
        for tk in s:
            df[tk] += 1

    inv = collections.defaultdict(list)
    for ti, s in toks.items():
        for tk in s:
            if eligible(tk, df):
                inv[tk].append(ti)
    uf = UnionFind(info.keys())
    for tk, titles in inv.items():
        if len(titles) < 2:
            continue
        titles.sort(key=lambda x: info[x]["first"])
        for a, b in zip(titles, titles[1:]):
            gap = (info[b]["first"] - info[a]["last"]).total_seconds() / 3600.0
            if gap <= window_h:
                uf.union(a, b)

    comp = collections.defaultdict(list)
    for ti in info:
        comp[uf.find(ti)].append(ti)

    good_tokens = {tk for tk, titles in inv.items() if len(titles) >= 2}

    clusters = []
    for titles in comp.values():
        if len(titles) < 2:
            continue
        first = min(info[t]["first"] for t in titles)
        last = max(info[t]["last"] for t in titles)
        span_h = (last - first).total_seconds() / 3600.0
        if len(titles) > max_titles or span_h > max_span_d * 24:
            continue
        cov = collections.Counter()
        for t in titles:
            for tk in toks[t]:
                if tk in good_tokens:
                    cov[tk] += 1
        anchors = [tk for tk, c in cov.most_common() if c >= 2]
        anchors.sort(key=lambda tk: (-cov[tk], not bool(re.match(r"^[a-z]+$", tk)), -len(tk), tk))
        clusters.append({"platform": platform, "titles": titles, "first": first, "last": last,
                         "anchors": anchors})
    return clusters, info, toks, good_tokens, rounds


def _overlap(fa, la, fb, lb, gap_h):
    g = timedelta(hours=gap_h)
    return fa - g <= lb and fb - g <= la


def _merge_cross(plats, all_info, all_toks, good_tokens, gap_h=72):
    """跨平台合并：共享锚点且时间相邻的簇合并为同一事件。"""
    events = []
    for plat in plats:
        for c in plats[plat]:
            events.append({
                "platforms": {plat},
                "members": [(plat, t) for t in c["titles"]],
                "anchors": list(c["anchors"]),
            })

    def anchors_of(ev):
        return set(ev["anchors"])

    spans = []
    for ev in events:
        ts = [all_info[p][t]["first"] for p, t in ev["members"]]
        te = [all_info[p][t]["last"] for p, t in ev["members"]]
        spans.append((min(ts), max(te)))
    ancs = [anchors_of(e) for e in events]
    parent = list(range(len(events)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    tok_ev = collections.defaultdict(list)
    for i, s in enumerate(ancs):
        for tk in s:
            tok_ev[tk].append(i)
    for tk, idxs in tok_ev.items():
        if len(idxs) < 2:
            continue
        for ai in range(len(idxs)):
            for bi in range(ai + 1, len(idxs)):
                a, b = idxs[ai], idxs[bi]
                if events[a]["platforms"] == events[b]["platforms"]:
                    continue
                fa, la = spans[a]
                fb, lb = spans[b]
                if _overlap(fa, la, fb, lb, gap_h):
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        parent[ra] = rb
    groups = collections.defaultdict(list)
    for i in range(len(events)):
        groups[find(i)].append(i)
    merged = []
    for idxs in groups.values():
        ev = {"platforms": set(), "members": [], "anchors": []}
        for i in idxs:
            e = events[i]
            ev["platforms"] |= e["platforms"]
            ev["members"] += e["members"]
            for a in e["anchors"]:
                if a not in ev["anchors"]:
                    ev["anchors"].append(a)
        merged.append(ev)
    return merged


def attach_singletons(events, all_info, all_toks, good_tokens, gap_h=72):
    """孤立标题：若含某事件锚点且时间在事件跨度 ±gap_h 内，补挂进事件。"""
    member_keys = set()
    for ev in events:
        for p, t in ev["members"]:
            member_keys.add((p, t))

    # 补全并重算每个事件的锚点（跨成员覆盖≥2 的合格 token）
    anchor_map = collections.defaultdict(list)
    for i, ev in enumerate(events):
        cov = collections.Counter()
        for p, t in ev["members"]:
            for tk in (all_toks[p][t] & good_tokens[p]):
                cov[tk] += 1
        ev["anchors"] = sorted([tk for tk, c in cov.items() if c >= 2],
                               key=lambda tk: (-cov[tk], not bool(re.match(r"^[a-z]+$", tk)), -len(tk), tk))[:10]
        ts = [all_info[p][t]["first"] for p, t in ev["members"]]
        te = [all_info[p][t]["last"] for p, t in ev["members"]]
        ev["_span"] = (min(ts), max(te))
        for tk in ev["anchors"]:
            anchor_map[tk].append(i)

    for p, inf in all_info.items():
        for ti, rec in inf.items():
            if (p, ti) in member_keys:
                continue
            cands = []
            for tk in all_toks[p][ti]:
                for i in anchor_map.get(tk, ()):
                    fa, la = events[i]["_span"]
                    if _overlap(fa, la, rec["first"], rec["last"], gap_h):
                        cands.append((len(tk), i))
            if not cands:
                continue
            cands.sort(reverse=True)
            best = cands[0][1]
            events[best]["members"].append((p, ti))
            events[best]["platforms"].add(p)
    return events


def apply_seeds(events, all_info, all_toks):
    """人工种子：按模式串把跨说法/跨平台的标题拼成同一事件簇。"""
    used = set()
    for seed in SEEDS:
        pats = seed.get("patterns") or []
        members = []
        for p, inf in all_info.items():
            for ti in inf:
                if any(pat in ti for pat in pats):
                    members.append((p, ti))
        if len(members) < 2:
            continue
        keys = set(members)
        for ev in events:
            ev["members"] = [m for m in ev["members"] if m not in keys]
        events = [ev for ev in events if ev["members"]]
        events.append({
            "platforms": {p for p, _ in members},
            "members": members,
            "anchors": list(seed.get("anchors") or []),
            "name": seed["name"],
            "seed": True,
            "min_rounds": seed.get("min_rounds", 0),
        })
        used |= keys
    return events


def finalize(events, all_info, title_rounds):
    out = []
    for ev in events:
        members, titles_all = [], []
        for p, t in ev["members"]:
            rec = all_info[p][t]
            members.append({
                "title": t, "platform": p, "first": rec["first"].strftime("%Y-%m-%d %H:%M"),
                "last": rec["last"].strftime("%Y-%m-%d %H:%M"), "rounds": rec["rounds"],
                "min_pos": rec["min_pos"] if rec["min_pos"] < 99 else None,
                "_first": rec["first"], "_last": rec["last"],
            })
            titles_all.append(t)
        members.sort(key=lambda m: (m["_first"], m["title"]))
        first = min(m["_first"] for m in members)
        last = max(m["_last"] for m in members)
        span_h = (last - first).total_seconds() / 3600.0
        agg = {}
        for p, t in ev["members"]:
            for tstr, pos in title_rounds[p].get(t, ()):
                cur = agg.get(tstr)
                if cur is None:
                    agg[tstr] = [1, pos if pos else None, p]
                else:
                    cur[0] += 1
                    if pos and (cur[1] is None or pos < cur[1]):
                        cur[1] = pos
        day_agg = {}
        for tstr, v in agg.items():
            d = tstr[:10]
            cur = day_agg.get(d)
            if cur is None:
                day_agg[d] = [v[0], v[1]]
            else:
                cur[0] += v[0]
                if v[1] and (cur[1] is None or v[1] < cur[1]):
                    cur[1] = v[1]
        series = [[d, v[0], v[1]] for d, v in sorted(day_agg.items())]
        days = len(series)
        rounds_total = sum(m["rounds"] for m in members)
        if span_h >= 72 and days >= 3:
            tier = "长期"
        elif span_h >= 24 or rounds_total >= 12:
            tier = "中期"
        else:
            tier = "短期"
        for m in members:
            lag = (m["_first"] - first).total_seconds() / 3600.0
            m["lag_h"] = round(lag, 1)
            m["role"] = "起源" if lag <= 24 else "衍生"
            m["derived"] = bool(m["role"] == "衍生")
        derived_n = sum(1 for m in members if m["derived"])
        anchors = [a for a in (ev.get("anchors") or []) if len(a) >= 2][:8]
        primary = anchors[0] if anchors else min(titles_all, key=len)
        if re.match(r"^[a-z]+$", primary):
            name = primary[:1].upper() + primary[1:]
        else:
            name = primary
        if ev.get("name"):
            name = ev["name"]
        score = round(rounds_total + len(members) * 4.0 + min(span_h, 72) * 0.4, 1)
        out.append({
            "id": "", "name": name, "anchor": primary, "anchors": anchors,
            "tier": tier, "span_h": round(span_h, 1), "span_days": round(span_h / 24.0, 1),
            "days": days, "rounds": rounds_total, "titles": len(members),
            "peak_pos": (min([m["min_pos"] for m in members if m["min_pos"]], default=0) or None),
            "first": first.strftime("%Y-%m-%d %H:%M"), "last": last.strftime("%Y-%m-%d %H:%M"),
            "platforms": sorted(ev["platforms"]), "score": score, "derived_n": derived_n,
            "series": series,
            "members": [{k: v for k, v in m.items() if not k.startswith("_")} for m in members],
            "_last": last, "_seed": bool(ev.get("seed")), "_min_rounds": ev.get("min_rounds", 0),
        })
    out.sort(key=lambda e: (-e["_last"].timestamp(), -e["score"]))
    return out


def build(panel_dir, out_path, verbose=True):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    plats, all_info, all_toks, good_tokens, all_rounds = {}, {}, {}, {}, {}
    for plat in PLATFORMS:
        ppath = os.path.join(panel_dir, f"{plat}_panel.jsonl")
        if not os.path.exists(ppath):
            continue  # 该平台还没有逐轮面板（新接入平台等首次重训生成）
        c, info, toks, good, rounds = cluster_platform(plat, panel_dir)
        if not rounds:
            continue
        plats[plat], all_info[plat], all_toks[plat] = c, info, toks
        good_tokens[plat], all_rounds[plat] = good, rounds
    events = _merge_cross(plats, all_info, all_toks, good_tokens)
    events = attach_singletons(events, all_info, all_toks, good_tokens)
    events = apply_seeds(events, all_info, all_toks)
    title_rounds = {}
    for plat in all_rounds:
        tr = collections.defaultdict(list)
        for tstr, tdt, items in all_rounds[plat]:
            for ti, pos in items.items():
                tr[ti].append((tstr, pos))
        title_rounds[plat] = tr
    evs = finalize(events, all_info, title_rounds)

    tmax = max(r[1] for p in all_rounds for r in all_rounds[p][-1:])
    for e in evs:
        last = e.pop("_last")
        e["seed"] = e.pop("_seed")
        min_rounds = e.pop("_min_rounds")
        dh = (tmax - last).total_seconds() / 3600.0
        e["last_gap_h"] = round(dh, 1)
        e["status"] = "进行中" if dh <= 4 else ("今日活跃" if dh <= 24 else ("近期活跃" if dh <= 72 else "历史"))
        e["_min_rounds"] = min_rounds
    for e in evs:
        stem = re.sub(r"[^a-z0-9]+", "", e["anchor"].lower())[:16]
        if not stem:
            stem = "seed" + str(zlib.crc32(e["name"].encode("utf-8")) % 90000 + 10000) if e.get("seed") else "ev"
        e["id"] = f"{stem}-{e['first'][5:10].replace('-', '')}"

    active = [e for e in evs if e["last_gap_h"] <= 72 and e["score"] >= 15]
    active_ids = {e["id"] for e in active}
    arch = [e for e in evs if e["id"] not in active_ids and (
        (e["rounds"] >= 20 and e["titles"] >= 3 and 24 <= e["span_h"] <= 96)
        or (e.get("seed") and e["rounds"] >= e.pop("_min_rounds", 20)))]
    for e in evs:
        e.pop("_min_rounds", None)
    arch.sort(key=lambda e: -e["rounds"])
    arch = arch[:150]
    payload = {"generated_at": now_str, "latest_round": tmax.strftime("%Y-%m-%d %H:%M"),
               "n_active": len(active), "n_archive": len(arch),
               "events": active, "archive": arch}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    if verbose:
        print(f"[events] total={len(evs)} active={len(active)} archive={len(arch)} "
              f"-> {out_path} ({os.path.getsize(out_path)/1024:.0f}KB)")
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel-dir", default=os.path.join(os.getcwd(), "panel"))
    ap.add_argument("--out", default=os.path.join(os.getcwd(), "data", "events.json"))
    ap.add_argument("--list", default="")
    a = ap.parse_args()
    p = build(a.panel_dir, a.out)
    if a.list:
        for kw in a.list.split(","):
            for e in p["events"] + p["archive"]:
                if kw.lower() in " ".join(m["title"] for m in e["members"]).lower():
                    print(f"\n== {kw}: {e['name']} [{e['tier']}] {e['first']} ~ {e['last']} "
                          f"span={e['span_h']}h days={e['days']} rounds={e['rounds']} titles={e['titles']} "
                          f"pos#{e['peak_pos']} derived={e['derived_n']} {e['platforms']} status={e['status']}")
                    for m in e["members"]:
                        print(f"   {m['role']} +{m['lag_h']}h | {m['first'][5:]} | {m['platform']} | r{m['rounds']} #{m['min_pos']} | {m['title']}")
                    break
