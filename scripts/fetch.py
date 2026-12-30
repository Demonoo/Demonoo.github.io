# -*- coding: utf-8 -*-
"""
热榜采集（微博 + 抖音 + B站 + Reddit）
- 微博：weibo.com/ajax/side/hotSearch（需 X-Requested-With 头）
- 抖音：so-landing.douyin.com/aweme/v1/hot/search/list/（与热榜落地页同源，免登录）
- B站 / Reddit / X：经 AnySearch（https://api.anysearch.com/v1/extract）检索页面内容后解析
    · B站：api.bilibili.com/x/web-interface/search/square（B站热搜 50 条，带官方 heat_score）
    · Reddit：r/popular + r/all 日榜 + 7 个热门版块的 compact 视图（AnySearch 抽取论坛帖子列表）
      Reddit 无公开热度值，热度用「名次折算分」= 1e6 / pos^0.7（仅保证单调，不跨平台比大小）
    · X：trends24.in 全球榜 + 美国榜（每小时快照，帖文量 19K/1.2M 作热度），两榜合并按帖文量排序
    · 需要环境变量 ANYSEARCH_API_KEY（匿名也可用、限流更低）；B站失败时回退直连官方接口
用法：
  python scripts/fetch.py                      # 微博优先，失败兜底抖音 → data/raw_hotspots.json
  python scripts/fetch.py --platform douyin    # 只抓抖音 → data/douyin_raw_hotspots.json
  python scripts/fetch.py --platform bilibili  # B站 → data/bilibili_raw_hotspots.json
  python scripts/fetch.py --platform reddit    # Reddit → data/reddit_raw_hotspots.json
  python scripts/fetch.py --platform x         # X → data/x_raw_hotspots.json
"""
import os, re, sys, json, time, argparse, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PATH = os.path.join(BASE, "data", "raw_hotspots.json")
DOUYIN_OUT_PATH = os.path.join(BASE, "data", "douyin_raw_hotspots.json")
BILI_OUT_PATH = os.path.join(BASE, "data", "bilibili_raw_hotspots.json")
REDDIT_OUT_PATH = os.path.join(BASE, "data", "reddit_raw_hotspots.json")
X_OUT_PATH = os.path.join(BASE, "data", "x_raw_hotspots.json")

ANYSEARCH_URL = os.environ.get("ANYSEARCH_API_URL", "https://api.anysearch.com/v1/extract")
ANYSEARCH_CLIENT = "skill/4.0.1"

# B站热搜（官方词条接口，AnySearch 抽取后拿到 JSON 原文）
BILI_SQUARE_URL = "https://api.bilibili.com/x/web-interface/search/square?limit=50"
BILI_SEARCH = "https://search.bilibili.com/all?keyword="

# Reddit：无单站热榜，用「全站 hot/top 日榜 + 热门版块 hot」的 compact 视图拼出热点池
# （AnySearch extract 对这些页面返回的是帖子列表文本：标题 / 版块 / 时间）
REDDIT_SOURCES = [
    "https://www.reddit.com/r/popular/hot/?feedViewType=compactView",
    "https://www.reddit.com/r/all/top/?t=day&feedViewType=compactView",
    "https://www.reddit.com/r/worldnews/hot/?feedViewType=compactView",
    "https://www.reddit.com/r/technology/hot/?feedViewType=compactView",
    "https://www.reddit.com/r/AskReddit/hot/?feedViewType=compactView",
    "https://www.reddit.com/r/gaming/hot/?feedViewType=compactView",
    "https://www.reddit.com/r/entertainment/hot/?feedViewType=compactView",
]
REDDIT_POST_RX = re.compile(
    r"^\[(.+?)\]\((https://www\.reddit\.com/r/([^/]+)/comments/([a-z0-9]+)/[^)]*)\)\s*$", re.M)

# X（Twitter）趋势榜：trends24.in 的每小时快照（AnySearch 抽取 Markdown：`01. [词条](search 链接)19K`）
# 全球 + 美国 + 韩国与亚太主要地区；各地区按「榜内相对热度」归一后合并去重取 50
X_SOURCES = [
    ("全球", "https://trends24.in/"),
    ("美国", "https://trends24.in/united-states/"),
    ("韩国", "https://trends24.in/korea/"),
    ("日本", "https://trends24.in/japan/"),
    ("印度", "https://trends24.in/india/"),
    ("印尼", "https://trends24.in/indonesia/"),
    ("泰国", "https://trends24.in/thailand/"),
    ("菲律宾", "https://trends24.in/philippines/"),
    ("澳大利亚", "https://trends24.in/australia/"),
]
X_TREND_RX = re.compile(r"^(\d{2})\. \[(.+?)\]\((https://twitter\.com/search\?q=[^)]+)\)([^\n]*)$", re.M)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# 话题聚合页链接（实测结论，2026-09）：
#   s.weibo.com/weibo?q=...  未登录会被 302 到 passport.weibo.com/sso/signin → 页面空白 ❌
#   m.weibo.cn/search?containerid=100103type%3D1%26q%3D<话题>  无需登录、内容完整 ✅
WEIBO_TOPIC = "https://m.weibo.cn/search?containerid=100103type%3D1%26q%3D"
# 抖音热榜落地页（词条点击后的跳转目标，实测 2026-09）：
#   落地页词条点击 → so.douyin.com/s?keyword=<词>（未登录可打开、内容完整，等同话题聚合页）✅
#   www.douyin.com/search/<词> 会命中验证码中间页 ❌；douyin.com/hot/<词> 返回「视频不存在」❌
DOUYIN_HOTLIST = "https://so-landing.douyin.com/landings/hotlist"
DOUYIN_TOPIC = "https://so.douyin.com/s?keyword="

# 抖音热榜徽标：API 的 label 是数字码，含义需看图（label_url 指向 {n}.png），
# 实测 2026-09-12 逐张核对得出；0 表示无徽标。未知码一律留空，不猜。
DOUYIN_LABELS = {
    "1": "新",
    "3": "热",
    "5": "首发",
    "8": "独家",
    "9": "挑战",
    "16": "辟谣",
    "17": "热议",
}


def _get(url, headers=None, timeout=15):
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    resp = urllib.request.urlopen(req, timeout=timeout)
    return resp.read()


def fetch_weibo():
    """微博热搜：返回 [(title, hot, url), ...]"""
    url = "https://weibo.com/ajax/side/hotSearch"
    data = _get(url, headers={
        "Referer": "https://weibo.com/",
        "X-Requested-With": "XMLHttpRequest",
    })
    j = json.loads(data.decode("utf-8"))
    items = []
    for it in j.get("data", {}).get("realtime", []):
        word = it.get("word") or it.get("word_scheme", "").strip("#")
        if not word:
            continue
        # 话题词用 #话题# 形式检索，非话题词用裸词，命中率最高
        scheme = (it.get("word_scheme") or "").strip()
        if scheme.startswith("#") and scheme.endswith("#") and len(scheme) > 2:
            q = scheme
        elif it.get("topic_flag"):
            q = "#" + word + "#"
        else:
            q = word
        items.append({
            "title": word,
            "hot": it.get("num", 0),
            "realpos": it.get("realpos", 0),
            "label": it.get("label_name", ""),
            "url": WEIBO_TOPIC + urllib.parse.quote(q),
        })
    return items


def fetch_douyin():
    """抖音热榜：返回 [(title, hot, url), ...]

    数据源：so-landing.douyin.com/aweme/v1/hot/search/list/
    - 与热榜落地页（so-landing.douyin.com/landings/hotlist）同源，页面渲染的正是这个 API
    - 实测（2026-09-12）免登录、免签名，直连返回 200，data.word_list 即热点榜词条
    """
    url = "https://so-landing.douyin.com/aweme/v1/hot/search/list/"
    data = _get(url, headers={"Referer": "https://so-landing.douyin.com/landings/hotlist"})
    j = json.loads(data.decode("utf-8"))
    items = []
    for it in j.get("data", {}).get("word_list", []):
        word = it.get("word", "")
        if not word:
            continue
        items.append({
            "title": word,
            "hot": int(it.get("hot_value") or 0),
            "realpos": int(it.get("position") or 0),
            "label": it.get("label", ""),
            "label_text": DOUYIN_LABELS.get(str(it.get("label")), ""),
            "video_count": int(it.get("video_count") or 0),
            "discuss_count": int(it.get("discuss_video_count") or 0),
            # 聚合页构造参数（authors.py 拼完整 URL 用）：
            #   gid 话题分组 id、position 榜位、event_time 入榜时间戳
            "gid": it.get("group_id", ""),
            "position": it.get("position", ""),
            "event_time": it.get("event_time", ""),
            # 词条点击 → 搜索聚合页（与落地页点击行为一致）；HOTLIST 仅作为榜单本身
            "url": DOUYIN_TOPIC + urllib.parse.quote(word),
        })
    return items


def _anysearch_key():
    return os.environ.get("ANYSEARCH_API_KEY", "").strip()


def anysearch_extract(url, timeout=50):
    """AnySearch 内容抽取：POST /v1/extract → data.content（文本 / JSON 原文）。"""
    body = json.dumps({"url": url}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": UA,
        "X-Anysearch-Client": ANYSEARCH_CLIENT,
    }
    key = _anysearch_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(ANYSEARCH_URL, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        j = json.loads(resp.read().decode("utf-8"))
    if j.get("code") not in (0, None):
        raise RuntimeError(f"anysearch code={j.get('code')} {j.get('message')}")
    content = ((j.get("data") or {}).get("content") or "").strip()
    if not content:
        raise RuntimeError("anysearch 返回空内容")
    return content


def _bili_items_from_json(text):
    """解析 B站热搜 JSON → 词条列表（榜位=列表顺序，热度=官方 heat_score）。"""
    text = text.strip()
    try:
        j = json.loads(text)
    except Exception:
        # AnySearch 偶尔在 JSON 前后包一层 markdown，截取第一个 { 到最后一个 }
        a, b = text.find("{"), text.rfind("}")
        if a < 0 or b <= a:
            raise
        j = json.loads(text[a:b + 1])
    lst = (((j.get("data") or {}).get("trending") or {}).get("list") or [])
    items = []
    for i, it in enumerate(lst, 1):
        kw = (it.get("keyword") or it.get("show_name") or "").strip()
        if not kw:
            continue
        items.append({
            "title": kw,
            "hot": int(it.get("heat_score") or 0),
            "realpos": i,
            "label": "",
            "label_text": "",
            "url": BILI_SEARCH + urllib.parse.quote(kw),
        })
    return items


def fetch_bilibili():
    """B站热搜：AnySearch 抽取官方热搜 JSON；失败则直连官方接口兜底。"""
    try:
        content = anysearch_extract(BILI_SQUARE_URL)
        items = _bili_items_from_json(content)
        if len(items) >= 10:
            print(f"[anysearch] B站热搜 {len(items)} 条")
            return items
        print(f"[SKIP] anysearch B站返回不足（{len(items)} 条），尝试直连", file=sys.stderr)
    except Exception as e:
        print(f"[WARN] anysearch 抽取 B站失败：{e}，尝试直连官方接口", file=sys.stderr)
    data = _get(BILI_SQUARE_URL, headers={"Referer": "https://www.bilibili.com/"})
    items = _bili_items_from_json(data.decode("utf-8"))
    return items


def _unescape_md(t):
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!>])", r"\1", t).strip()


def _parse_reddit_listing(content):
    """从 compact 视图抽取文本里取帖子：(pid, subreddit, title, link)，按出现顺序去重。"""
    out, seen = [], set()
    for m in REDDIT_POST_RX.finditer(content):
        title = _unescape_md(m.group(1))
        link, sub, pid = m.group(2), m.group(3), m.group(4)
        if pid in seen:
            continue
        # 纯表情 / 无字母数字的标题不进榜（无法做话题分析）
        if not re.search(r"[A-Za-z0-9]{2,}", title):
            continue
        seen.add(pid)
        out.append((pid, sub, title, link))
    return out


def fetch_reddit():
    """Reddit 热门：AnySearch 并行抽取多个榜单/版块的 compact 列表，按来源优先级去重排序。"""
    def one(u):
        try:
            return _parse_reddit_listing(anysearch_extract(u))
        except Exception as e:
            print(f"[WARN] Reddit 来源失败 {u.split('/r/')[-1].split('/')[0]}：{e}", file=sys.stderr)
            return []

    merged, seen = [], set()
    with ThreadPoolExecutor(max_workers=4) as ex:
        for posts in ex.map(one, REDDIT_SOURCES):
            for pid, sub, title, link in posts:
                if pid in seen:
                    continue
                seen.add(pid)
                merged.append({"pid": pid, "sub": sub, "title": title, "link": link})
    items = []
    for i, p in enumerate(merged[:50], 1):
        # 无公开热度值 → 名次折算分（单调递减，只在本平台内比较）
        hot = int(round(1_000_000 / (i ** 0.7)))
        items.append({
            "title": p["title"],
            "hot": hot,
            "realpos": i,
            "label": "r/" + p["sub"],
            "label_text": "r/" + p["sub"],
            "subreddit": p["sub"],
            "url": p["link"],
        })
    return items


def _parse_x_count(tail):
    t = (tail or "").strip().replace(",", "").replace("+", "")
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)([KMB]?)$", t)
    if not m:
        return 0
    n = float(m.group(1))
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[m.group(2).upper()]
    return int(round(n * mult))


def _parse_x_listing(content):
    """取 trends24 抽取文本里「最新一小时」的 01~50 榜（遇到下一个 01 重新开块即停）。"""
    out = []
    for m in X_TREND_RX.finditer(content):
        rank, text, link, tail = m.group(1), _unescape_md(m.group(2)), m.group(3), m.group(4)
        if rank == "01" and out:
            break
        out.append({"rank": int(rank), "title": text, "url": link, "hot": _parse_x_count(tail)})
    return out


def fetch_x():
    """X 热榜：AnySearch 并行抽 trends24 各地区榜，按榜内相对热度合并去重取 50。

    · 有帖文量（19K / 1.2M）：相对热度 = 帖文量 / 该地区榜首帖文量
    · 无帖文量（trends24 韩国等页面不显示）：按名次线性折算（榜首 0.6 → 榜尾趋 0）
    · 同一词条出现在多个地区：取相对热度最高的一条
    """
    def one(item):
        label, u = item
        try:
            rows = _parse_x_listing(anysearch_extract(u))
            print(f"[anysearch] trends24 {label} → {len(rows)} 条")
            return label, rows
        except Exception as e:
            print(f"[WARN] trends24 来源失败（{label}）：{e}", file=sys.stderr)
            return label, []

    merged, seen = {}, set()
    order = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(one, X_SOURCES))
    for label, rows in results:
        n = len(rows)
        if not n:
            continue
        maxh = max((r["hot"] for r in rows), default=0)
        for idx, r in enumerate(rows):
            if maxh > 0:
                rel = (r["hot"] / maxh) if r["hot"] > 0 else (n - idx) / n * 0.4
            else:
                rel = (n - idx) / n * 0.6
            key = r["title"].strip().lower()
            if not key:
                continue
            if key not in seen:
                order += 1
                seen.add(key)
                merged[key] = {"title": r["title"], "url": r["url"], "rel": rel,
                               "region": label, "order": order}
            elif rel > merged[key]["rel"]:
                merged[key]["rel"] = rel
                merged[key]["region"] = label
    ranked = sorted(merged.values(), key=lambda r: (-r["rel"], r["order"]))
    items = []
    for i, r in enumerate(ranked[:50], 1):
        items.append({
            "title": r["title"],
            "hot": max(1, int(round(r["rel"] * 1_000_000))),
            "realpos": i,
            "label": "",
            "label_text": "",
            "region": r["region"],
            "url": r["url"],
        })
    print("[X] 合并后 " + " / ".join(
        f"{lab}:{sum(1 for it in items if it['region'] == lab)}" for lab, _ in X_SOURCES))
    return items


def _save(path, source, items):
    out = {
        "source": source,
        "count": len(items),
        "titles": [it["title"] for it in items],
        "items": items,
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"[OK] 来源 {source}，抓到 {len(items)} 条 → {path}")
    for i, it in enumerate(items, 1):
        print(f"  {i}. {it['title']} ({it['hot']})")


def main():
    parser = argparse.ArgumentParser(description="热榜采集（微博/抖音/B站/Reddit）")
    parser.add_argument("--platform", choices=["weibo", "douyin", "bilibili", "reddit", "x"], default="weibo")
    args = parser.parse_args()

    if args.platform in ("bilibili", "reddit", "x"):
        name = {"bilibili": "B站", "reddit": "Reddit", "x": "X"}[args.platform]
        fn = {"bilibili": fetch_bilibili, "reddit": fetch_reddit, "x": fetch_x}[args.platform]
        out_path = {"bilibili": BILI_OUT_PATH, "reddit": REDDIT_OUT_PATH, "x": X_OUT_PATH}[args.platform]
        try:
            items = fn()
            if not items or len(items) < 10:
                print(f"[SKIP] {name} 返回不足 10 条（{len(items) if items else 0}）", file=sys.stderr)
                sys.exit(1)
            _save(out_path, name, items[:50])
            return
        except Exception as e:
            print(f"[FAIL] {name}: {e}", file=sys.stderr)
            sys.exit(1)

    if args.platform == "douyin":
        try:
            items = fetch_douyin()
            if not items or len(items) < 10:
                print(f"[SKIP] 抖音返回不足 10 条（{len(items) if items else 0}）", file=sys.stderr)
                sys.exit(1)
            items = items[:50]
            out = {
                "source": "抖音",
                "count": len(items),
                "titles": [it["title"] for it in items],
                "items": items,
            }
            os.makedirs(os.path.dirname(DOUYIN_OUT_PATH), exist_ok=True)
            with open(DOUYIN_OUT_PATH, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
            print(f"[OK] 来源 抖音，抓到 {len(items)} 条 → {DOUYIN_OUT_PATH}")
            for i, it in enumerate(items, 1):
                print(f"  {i}. {it['title']} ({it['hot']})")
            return
        except Exception as e:
            print(f"[FAIL] 抖音: {e}", file=sys.stderr)
            sys.exit(1)

    # 微博优先，失败兜底抖音 → 单文件 raw_hotspots.json（历史行为不变）
    sources = [
        ("微博", fetch_weibo),
        ("抖音", fetch_douyin),
    ]
    last_err = None
    for name, fn in sources:
        try:
            items = fn()
            if items and len(items) >= 10:
                items = items[:50]
                out = {
                    "source": name,
                    "count": len(items),
                    "titles": [it["title"] for it in items],
                    "items": items,
                }
                os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
                with open(OUT_PATH, "w", encoding="utf-8") as f:
                    json.dump(out, f, ensure_ascii=False, indent=2)
                print(f"[OK] 来源 {name}，抓到 {len(items)} 条")
                for i, it in enumerate(items, 1):
                    print(f"  {i}. {it['title']} ({it['hot']})")
                return
            else:
                print(f"[SKIP] {name} 返回不足 10 条")
        except Exception as e:
            last_err = e
            print(f"[FAIL] {name}: {e}")
    print(f"所有数据源均失败（最后错误：{last_err}）", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
