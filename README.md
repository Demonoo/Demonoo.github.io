# DMEDIA — 量化营销平台

> 媒介即信息，信息创造价值。

一个数据驱动的量化营销工作室展示站。纯静态 HTML，零构建依赖，可直接部署到 GitHub Pages。

**在线地址**：https://demonoo.github.io/

---

## 社交媒体趋势 · Social Trends

站点核心功能：**自动抓取微博 / 抖音 / B站 / Reddit / X 热榜（B站、Reddit、X 经 AnySearch 检索），由 AI 完成多维度标注，渲染成一张可交互的趋势页**（`trends.html`）。

### 页面总览

顶部为品牌 hero（含背景视频、关键词搜索与平台切换），下方是实时榜单与 AI 洞察面板：

![社交媒体趋势 · 页面顶部](assets/trends-header.png)

### 话题气泡图 + AI 实时洞察

50 条词条按「热度 × 在榜时长」排布成气泡图，颜色 = 创作领域，气泡越大热度越高。
关联词条（同一事件的不同表述）由大模型聚类后，自动框出**大热门事件**（右上角红色虚线框），
悬停气泡可查看词条详情；右侧面板实时统计情感分布与领域占比：

![气泡图 + 实时洞察](assets/trends-overview.png)

每条词条由大模型标注五类标签：**情感倾向 / 创作领域 / 内容形态 / 生命周期 / 核心话题词**，
搜索框支持按词条、标签、关键词实时过滤。

### 话题参与作者

点击任意词条可就地展开该话题的**热门参与作者**（前 10 位），标注身份类型
（媒体 / 官方机构 / 企业品牌 / 认证博主 / 普通用户）、认证等级（金 V / 红 V / 橙 V / 蓝 V）与互动热度：

![展开词条 · 热门参与作者](assets/trends-authors.png)

### 趋势预测 · 大热门预选池（P1）

每条词条在卡片与气泡提示上显示两个校准概率：

| 指标 | 口径 | 微博回测 AP（相对榜位基线） | 抖音回测 AP（相对榜位基线） |
|---|---|---|---|
| **6h 留榜** | 6 小时后（±1h 对齐）仍在榜 | 0.51 vs 0.17（2.97×） | 0.77 vs 0.60（1.28×） |
| **24h 爆发** | 24h 内累计在榜 ≥ 平台阈值（微博 6 轮 / 抖音 16 轮） | 0.27 vs 0.12（2.26×） | 0.38 vs 0.17（2.23×） |

页面顶部 **Prediction 板块**分两块（配色与下方气泡图共用同一套领域色板与 gold / hot-red）：

1. **大热门事件 · 词条簇提炼**：同一事件的多条标题自动归并成簇（`data/events.json`），标出「起源 / 衍生（+滞后时长）」，簇级跨度 ≥72h 且 ≥3 天判长期；如「Anthropic 销毁书籍 → 知识禁运 → 收书 85 万公斤 → 焚书运动 → 全球程序员反击 Anthropic（+14 天衍生）」
2. **黑马预测曲线**：预选池内黑马（入池时榜位仍在 #10 之后）的 p24h 样本外轨迹折线；最近 3 周逐周滚动，每点都是当时模型能给出的概率（`data/pred_history_*.json`）
- 大热门预选池（内部口径，不在页面展示）：每轮按 p24h 取 Top 12，按首次入池时间（时）排序，入池时榜位仍在 #10 之后标「黑马」；`predictions_*.json` 的 `pool` / `dark_horses` 字段保留，供曲线与事件命中判断使用

- 模型：LightGBM 二分类 + 保序回归校准；特征全部来自本轮快照（榜位、热度、相对热度、在榜时长、连续轮数、榜位斜率、热度增速、领域、情感、形态、标签强度、同簇规模…）
- 验证：**时间滚动回测**（最近 4 周逐周留出，训练只用标签已成熟的更早样本）；随机切分会泄漏未来，不做
- 事件簇：`scripts/events.py`，锚点关键词（英文词 + 核心话题词）+ 时间相邻（96h）并查集聚类，跨平台共享锚点且时间重叠（±72h）合并；另外 `SEEDS` 里放了少量人工种子（说法完全不同、无共享关键词的同一梗，如「跳错埃及舞的人模仿挑战」12-22 →「替法老疼的人」12-28 归为「埃及法老」事件），启发式，可能有少量误归并
- 页面事件区：前 6 张卡片 + 「其余活跃事件」折叠列表 + 「历史事件档案」折叠列表，所有簇都能翻到
- 训练：`scripts/train_predictor.py`（数据来自 git 历史里的每轮 hotspots.json，`scripts/build_panel.py` 重建面板）
- 推理：`scripts/predict.py`，每小时在 CI 里轻量运行，不调用大模型

### 数据是怎么来的（GitHub Actions 全自动）

```
每小时（微博 :13 / 抖音 :28，自链式调度 + cron 兜底）
  ├─ 抓取热榜          fetch.py        微博 50 条 / 抖音 ~49 条
  ├─ 情感三分类        sentiment.py    本地微调小模型（senlou），不经大模型
  ├─ 热点基因分析      analyze.py      Agnes 3.0 Flash，全量实时、无缓存
  ├─ 趋势预测          predict.py      LightGBM：6h 留榜 / 24h 爆发概率（不耗模型额度）
  ├─ 话题参与作者      authors.py      headless Chrome + CDP 访客态采集
  └─ 校验 + 提交       data/*.json     逐个 JSON 校验，损坏文件不提交
```

```
每 2 小时（B站 / Reddit / X :43，自链式调度 + cron 兜底）
  ├─ 抓取热榜          fetch.py        经 AnySearch /v1/extract 检索：
  │                                    · B站：官方热搜 JSON 50 条（带 heat_score）
  │                                    · Reddit：r/popular hot + r/all top 日榜 + 5 个热门版块 compact 列表，
  │                                      按来源优先级去重；无公开热度值，热度=名次折算分 1e6/pos^0.7
  │                                    · X：trends24.in 全球 + 美国 + 韩国/日本/印度/印尼/泰国/菲律宾/澳大利亚 8 个地区榜，
  │                                      帖文量（19K/1.2M）折算榜内相对热度（韩国等无帖文量按名次折算），跨区合并取 50
  ├─ 情感三分类        sentiment.py    B站中文模型；Reddit 英文模型（twitter-roberta）；X 多语种模型（twitter-xlm-roberta）
  ├─ 热点基因分析      analyze.py      Agnes 3.0 Flash（与微博/抖音同一套口径）
  ├─ 趋势预测          predict.py      模型未就绪时写 available=false，页面显示「暂无预测数据」
  └─ 校验 + 提交       data/*.json     bilibili_* / reddit_* / x_*
```

- **B站 / Reddit / X**：2 小时一轮，只做词条级热点分析，不采集参与作者；每轮约 150 次 LLM 调用。抓取需环境变量 `ANYSEARCH_API_KEY`（仓库 secret，可不配走匿名，限流更低）。模型需要 ≥84 轮（约 7 天）样本才训练，周一重训自动接入预测与事件簇
- 全流程跑在 GitHub Actions 的免费 runner 上，**零服务器、零费用**
- 任一环节失败自动跳过、下一轮补齐；整轮成功率 < 50% 时保留上一份完整数据
- 数据文件：`data/hotspots.json`（微博）、`data/douyin_hotspots.json`（抖音）、`data/bilibili_hotspots.json`（B站）、`data/reddit_hotspots.json`（Reddit）、`data/x_hotspots.json`（X），
  情感 `sentiment.json`、作者 `authors.json`、历史 `history.json`、预测 `predictions_*.json`、事件簇 `events.json`、样本外预测历史 `pred_history_*.json`
- 预测模型：`data/model_*`（LightGBM），由每周一 `hotspot-retrain.yml` 回溯 git 历史重训并时间滚动回测，同时刷新 `events.json` 与 `pred_history_*.json`

---

## 目录结构

```
dmedia-site/
├── index.html          # 首页
├── about.html          # 创始人页
├── trends.html         # 社交媒体趋势（核心功能页）
├── reports/            # 报告页（每篇自包含，可独立分享）
│   ├── 早春晴朗评论区舆情分析.html
│   ├── 全球社交媒体上的奥德赛时期.html
│   └── 中国电动汽车营销趋势报告.html
├── data/               # CI 自动更新的热榜数据（前端直接 fetch）
├── scripts/            # 数据管线（fetch / sentiment / analyze / authors / predict / train_predictor）
├── .github/workflows/  # 定时分析（hotspot-weibo / hotspot-douyin 每小时；hotspot-extra 每 2 小时 B站/Reddit/X；hotspot-retrain 每周重训）
├── assets/             # 图片 / 视频 / 截图素材
├── models/             # 情感分析本地模型
└── fonts/              # 自定义字体
    └── Marcellus-Regular.ttf
```

## 首页板块

- **LLM SEARCH** — 基于大语言模型的搜索
- **CONTENT CREATOR** — 内容创作支持
- **MACHINE LEARNING** — 机器学习技术应用
- **KOL VALUE** — 关键意见领袖价值评估

## 技术要点

- **字体**：品牌字（DMEDIA）与英文大标题用衬线体 `Marcellus`（`@font-face` + preload），
  其余文字（含中文）全部走 Arial 字体链
- **主题**：三页共享 `assets/theme.js`，暗夜 / 白昼双主题（`data-theme` + localStorage），默认暗夜
- **报告预览**：首页卡片使用静态首屏截图（`assets/*-preview.jpg`，无头 Chrome 生成），
  图片仅 ~50-100KB，不加载整份报告
- **动效**：滚动 reveal、ticker、气泡图悬停均支持 `prefers-reduced-motion` 降级
- **数据新鲜度**：趋势页数据每小时由 CI 自动刷新并提交，Pages 随之重新部署
- **部署友好**：全部使用相对路径，GitHub Pages 根路径或子路径部署均可用

## 本地预览

页面会 fetch `data/*.json`，必须走 http（`file://` 不行）：

```bash
python -m http.server 8899
# 打开 http://127.0.0.1:8899/
```

## 部署到 GitHub Pages

```bash
git push origin main
# Settings → Pages → Source 选 main / (root)
```

## 自定义

- 颜色 / 主题变量 → 各页 `:root` 与 `[data-theme="light"]`
- 四大板块内容 → 搜索 `pillar-title`
- Ticker 文案 → 各 `section-ticker` 的 `data-ticker` 属性
- 报告卡片 → 搜索 `hero-report-card`
- 气泡图 / 大热门判定 → `trends.html` 内 `BUBBLE` 渲染与聚类逻辑

## 新增一篇报告

1. 把报告 HTML 放入 `reports/`（自包含样式，便于独立分享）
2. 用无头 Chrome 生成首屏封面到 `assets/<name>-preview.jpg`
3. 在 `index.html` 的 `.pillar-reports` 中复制一个 `hero-report-card`，填好链接 / 图片 / 标题与简介
4. 如需在创始人页 `about.html` 展示，复制一个 `.campaign.split` 板块，右栏换成 `.report-card`（图片 + `READ →` 页脚）

— © 2026 DMEDIA Studio
