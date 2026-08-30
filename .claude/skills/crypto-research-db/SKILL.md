---
name: crypto-research-db
description: crypto-msgflow research.db 的地图——表结构、字段口径、常用只读查询。所有其他 crypto-* 分析 skill 的地基。只讲"怎么取数据"，不讲"怎么判断"。
---

# crypto-research-db — 库的地图

crypto-msgflow 的 DuckDB 单文件在 `crypto-msgflow/research.db`。所有采集器 append-only 写入，分析层**只读**。
本 skill 是取数地基：给出每张表的字段口径和可直接跑的查询。**它不下任何判断**——判断是 crypto-news-triage / crypto-priced-in-check / crypto-verdict-write 的事。

## 连接

本 skill 在项目内（`<项目根>/.claude/skills/crypto-research-db/SKILL.md`），所以项目根就是
自身往上 3 层。**不要写 `duckdb.connect("research.db")`**——相对路径取决于 cwd，会连错库，
或者悄悄建一个空库让你以为表都没了。用项目自带的 `connect_ro()`，它内部已解析绝对路径：

```python
import sys
from pathlib import Path

# 从本文件位置推项目根：.claude/skills/<name>/SKILL.md → 上 3 层
MSGFLOW = Path(__file__).resolve().parents[3]     # 脚本放在 skill 目录里时
sys.path.insert(0, str(MSGFLOW))

from collectors.dbpath import connect_ro
conn = connect_ro()                       # 已内置 read_only=True + 绝对路径
df = conn.execute("SELECT ...").fetchdf()
```

临时脚本一般不放在 skill 目录里，此时最省事的是先 `cd` 到项目根再跑，`sys.path` 用 `"."`：

```bash
cd <项目根>            # 即本仓库 crypto-msgflow 的检出位置
.venv/bin/python3 your_query.py
```

跑脚本**必须用项目 venv**（`duckdb`、`httpx` 等依赖装在里面，系统 python 没有）。

**并发**：cron 每 10–15 分钟就有采集器写库。只读查询一般不冲突，但批量/长查询前加锁更稳：
`flock -x -w 300 /tmp/msgflow-collectors.lock .venv/bin/python3 ...`

只读连接是硬约束（`connect_ro` 已强制）：分析层写库会污染 append-only 语义，
也会和 cron 采集器抢锁。`research_db_path()` 返回绝对路径字符串，供需要自己
控制连接参数时使用。

## 表清单（21 张，核心 13 张）

| 表 | 内容 | 主键 | 粒度 |
|---|---|---|---|
| `macro_series` | 宏观时序（FRED/BLS/BEA/Treasury） | (series_id, obs_date, source) | 日/周/月 |
| `oi_funding` | OKX 持仓量 + 资金费率 | (inst_id, ts, granularity) | 1m / 1h / 1d |
| `events` | 归并后的事件（去重后唯一） | event_id (=content_hash) | — |
| `sightings` | 每个源看到某事件的记录 | (event_id, source, seen_ts) | — |
| `price_candles` | OKX OHLCV（1H + 1D 两层） | (inst_id, ts, bar) | 1H / 1D |
| `corp_events` | 加密股前瞻财报日历（BigData） | (entity_id, category, event_datetime) | 前瞻 |
| `macro_calendar` | FOMC 前瞻会议日历 | (event_type, event_date, source) | 前瞻 |
| `polymarket_snapshots` | 预测市场隐含概率快照（Gamma） | (ts, market_slug, outcome) | 快照 |
| `ofac_crypto_addresses` | OFAC 制裁加密地址黑名单 | (address, symbol) | append-only |
| `gdelt_tone` | GDELT 地缘/宏观报道量+情绪 | (ts_hour, theme_bucket) | 小时聚合 |
| `verdicts` | 判断记录（系统产出） | verdict_id | — |
| `news_fulltext` | 全文 7 天 LRU 缓存 | (event_id, url) | — |
| `collector_runs` | 采集健康日志 | (collector, started_at) | 每次运行 |

**快照表**（每 series 仅存最新一行，upsert 覆盖，行数天然只有 2–3 条，不是缺数据）：
`eia_energy`、`cftc_cot`、`alpha_vantage_fx`、`alpha_vantage_commodities`、
`market_indicators`、`tiingo_crypto`、`polygon_equities`、`regulatory_events`。

## 字段口径（易错点）

### macro_series
- `obs_date` 是**观测日**，不是抓取日。宏观数据 obs_date 天然滞后发布（月度数据可滞后 1–2 个月）。
- `value` 可为 NULL（FRED 用 `"."` 表示缺失，已转 NULL，**不是 0**）。
- `source` 进主键：同一指标可有多源。TGA 同时来自 `fred`（WTREGEN 周均）和 `treasury_fiscal`（日频），并存，下游自己选。
- 当前 series（按 source）：
  - `fred`: WALCL, WTREGEN, RRPONTSYD, DGS10, T10YIE, DFII10, FEDFUNDS, BAMLH0A0HYM2(HY OAS)
  - `bls`: CUUR0000SA0(CPI), CUUR0000SA0L1E(核心CPI), LNS14000000(失业率), CES0000000001(非农), CES0500000003(时薪)
  - `bea`: PCEPI(PCE价格指数), PCEPILFE(核心PCE)
  - `treasury_fiscal`: TGA(日频)

> **单位陷阱（务必知情）**：净流动性 = WALCL − WTREGEN − RRPONTSYD，但
> **WALCL/WTREGEN 单位是百万美元，RRPONTSYD 是十亿美元**。直接相减差 1000 倍。
> 算之前先统一单位：`RRPONTSYD * 1000` 转成百万。

### oi_funding
- `ts` 是 **UTC**（全系统统一 UTC-naive）。
- `oi_usd` 是美元计持仓量，`oi_ccy` 是币本位。做分位/比较用 `oi_usd`。
- `funding_rate` 是当期费率（小数，非百分比）。
- `funding_source` 标 funding 的来源：`okx` = 官方 8h 结算端点（权威）；`coinalyze_4h` =
  第三方 4h 桶在 16:00 UTC 结算点的开盘值，用于回填 OKX 已不再提供的历史（官方窗口仅 ~3 个月）。
  85 天重叠期校准，中位绝对误差 1.8e-07，可与官方值混用。NULL = 加列之前写入的行。
  **不要用 Coinalyze 的 daily 桶**：它按 00:00 UTC 分日，与本库 1d 网格的 16:00 UTC 错位，
  中位误差 2.7e-05（相对误差 ~27%，振幅本身只有 ±1e-04），填进来比留 NULL 更糟。
- 三个粒度层：`rt15`/`1m` 实时纹理（15 分钟一次）、`1h` 骨架、`1d` 骨架。
  分位该用哪层见 [[crypto-priced-in-check]]。
- **实测覆盖度（2026-08-25）**，OI 与 funding 跨度不同，算分位前先确认样本池：

  | inst_id | 层 | OI 起点 | funding 起点 |
  |---|---|---|---|
  | BTC-USDT-SWAP | 1d | 2023-12-31 (968d，**2026-08-25 后冻结**) | **2025-09-25 (334d)**，早于此为 NULL |
  | ETH-USDT-SWAP | 1d | 2023-12-31 (968d，**2026-08-25 后冻结**) | **2025-09-25 (334d)**，早于此为 NULL |
  | BTC/ETH-AGG-SWAP | 1d | 2026-01-19 (218d) | 2026-01-19，**全覆盖** |
  | BTC/ETH-AGG-SWAP | 1h | 2026-06-18 (69d) | 全覆盖 |
  | BTC-USDT-SWAP | 1h | 2026-06-26 (61d，**2026-08-25 后冻结**) | 全覆盖 |
  | ETH-USDT-SWAP | 1h | 2026-06-26 (61d，**2026-08-25 后冻结**) | 全覆盖 |
  | BTC/ETH-USDT-SWAP | rt15 | 2026-07-18 (38d) | 全覆盖，有 ~13% 空洞 |

- AGG 与单合约口径差异**因币种而异**：BTC AGG 溢价 ~28%，ETH AGG 溢价 ~11–15%（2026-08 实测）。
  不可用 BTC 数字套 ETH，更不能混用口径——见 [[msgflow-oi-agg-vs-single]]。
- 1h/1d 的单合约 OI 是 2026-08-25 回填后留下的冻结历史，不是活跃骨架；当前 cron 只维护 `BTC/ETH-AGG-SWAP`。
  算 OI 分位只能使用 AGG，不能把单合约 1h/1d 与 AGG 样本混在一起。
- **funding 不受口径影响**：funding_rate 是合约级结算，AGG 和 USDT-SWAP 同 ts 的值几乎相同
  （ETH 实测平均绝对差 1.2e-07，可跨口径混用）。OI 绝对不行，funding 可以。
- BTC/ETH USDT-SWAP 1d 层 2025-09-25 之前的 634 天 funding 无任何源可达，**跨这条边界不要算 funding 分位**。
- 回填脚本：`scripts/backfill_funding_coinalyze.py --dry-run`（幂等，只填 NULL，不覆盖官方值）。

### price_candles
- 主键含 `bar`，**查询必须带 `bar` 过滤**。不带就会把 1H 和 1D 混在一起（同一 ts 两行都存在，不冲突）。
- `ts` 是 K 线**开盘时刻**，UTC。
- **实测覆盖（2026-08-25）**，BTC-USDT-SWAP 与 ETH-USDT-SWAP 完全对称：

  | bar | 行数/标的 | 跨度 | 完整性 |
  |---|---|---|---|
  | 1D | ~2462 | 2019-11-27 → 今 | 无空洞 |
  | 1H | 23300 | 2023-12-28 17:00 → 今 | **零空洞零 NULL**，逐小时连续 |

- 1H 起点 2023-12-28 是特意对齐 `oi_funding` 1d 层 BTC-USDT-SWAP 的起点（2023-12-31），
  再往前没有 OI 可以配对。想更深就跑 `scripts/backfill_price_1h.py --days N`（幂等，
  端点无地板，实测能走到 2020-12）。
- **cron 采集器只维护 45 天滚动窗口**（`okx_price.LOOKBACK_DAYS`），深度靠上面那个
  一次性脚本。别为了拉长历史去改采集器的 LOOKBACK_DAYS——那会让它每天两次重复分页 2 万多根再全部当重复键丢掉。

### events / sightings
- `events.first_seen_ts` 是 priced-in 判据之一，**永不更新**。
- `events.coins` 是 `VARCHAR[]`，用 `list_contains(coins, 'BTC')` 过滤。
- **breadth（多少家在说）= sightings 里某 event_id 的 DISTINCT source 数**，事后重建不出来。
- `sightings.source` 形如 `rss:coindesk`、`x:@ki_young_ju`、`rss:fomc`。
- 列名易记错：events 用 `first_seen_ts`（不是 `first_seen`），sightings 用 `seen_ts`（不是 `seen_at`）。

### news_fulltext（全文按需取，别直接查表）
采集层**不存全文**，`sightings` 只有 url+title。要读正文走入口函数，不要直接
查 `news_fulltext` 表（它是缓存，未必有你要的那条）：
```python
from collectors.fulltext import get_fulltext
body = get_fulltext(event_id, url)   # 命中返回；未命中现 fetch 并缓存 7 天
```
返回 None = fetch 失败（付费墙/反爬/404），调用方自行处理。

### verdicts
- 唯一允许 UPDATE 的表（只 `realized_ret` / `realized_at` 两字段回填）。
- `label`: KNOWN|COMPUTED|INFERRED|COMMON|FRAME|GUESS
- `confidence`: HIGH|MED|LOW|VERY_LOW|UNKNOWN
- priced-in 快照字段（oi_pctile/funding_pctile/breadth）是判断当时状态，不可事后重算。

### polymarket_snapshots（地缘 § Polymarket）
- `ts` 是**入库时刻**（point-in-time），不是市场时间。信号看 `implied_prob` 的**跳变**。
- `implied_prob` 是 0–1 小数（outcomePrice = 市场隐含概率），**不是百分比**。
- `market_slug` 是稳定 id，`outcome` 是 'Yes'/'No' 等选项。同一 market 多行（每 outcome 一行）。
- tag 过滤（crypto/fed/economy）已在采集器完成，表里无体育娱乐噪声。
- 这是**全库最大的表**（近 700 万行，10 分钟一次快照）。查询务必带 `ts` 和 `market_slug` 过滤，别裸 SELECT。

### ofac_crypto_addresses（地缘 § OFAC）
- `first_seen` 是**我方首次见到该地址的时刻** = 新制裁落地的信号（append-only）。
- `fetched_at` 每日刷新（确认地址仍在名单上）。`first_seen` 永不变。
- `symbol`: XBT/ETH/TRX/SOL/USDT... 18 个币种。同一地址可跨链出现（不同 symbol）。
- **这是三条地缘源里"信号最硬"的一条**：制裁落地 = 硬事件，常伴随板块即时反应。

### gdelt_tone（地缘 § GDELT）
- `ts_hour` 是小时聚合桶（UTC）。GDELT GKG 每 15 分钟发布，collector 按小时聚合。
- `theme_bucket`: rates / centralbank / sanctions / conflict（宏观/地缘主题，不是加密新闻）。
- `doc_count` 突增 + `avg_tone` 骤降 = risk-off 压力（软领先量，**当特征用不当触发器**）。
- **定位**：不是加密新闻源（GDELT 对币圈覆盖薄且噪），是 risk-on/off 的宏观背景特征。
- 空窗常见：90 分钟窗口经常 0 行（主题稀疏），这是正常的。

## 时区（最容易踩的坑）

`collector_runs.started_at` 等所有时间列都是 **UTC-naive**，但 DuckDB 的
`current_timestamp` / `now()` 返回**本机时区（CST，UTC+8）**。直接比较会凭空多出
8 小时偏移，让所有数据看起来都 stale。

**统一写法**：比较时把 now 转成 UTC。

```sql
-- 对：
WHERE ts > (now() AT TIME ZONE 'UTC') - INTERVAL 24 HOUR
-- 错（差 8 小时）：
WHERE ts > now() - INTERVAL 24 HOUR
```

## 常用查询

### 净流动性（注意单位换算）
```sql
WITH latest AS (
  SELECT series_id, value,
         ROW_NUMBER() OVER (PARTITION BY series_id ORDER BY obs_date DESC) rn
  FROM macro_series
  WHERE series_id IN ('WALCL','WTREGEN','RRPONTSYD') AND source='fred' AND value IS NOT NULL
)
SELECT
  MAX(value) FILTER (WHERE series_id='WALCL')
  - MAX(value) FILTER (WHERE series_id='WTREGEN')
  - MAX(value) FILTER (WHERE series_id='RRPONTSYD') * 1000   -- 十亿→百万
  AS net_liquidity_musd
FROM latest WHERE rn=1;
```

### 事件传播广度
```sql
SELECT e.event_id, e.canonical_title, e.first_seen_ts, e.coins,
       COUNT(DISTINCT s.source) AS breadth,
       MIN(s.seen_ts) AS first_source_ts
FROM events e JOIN sightings s USING (event_id)
WHERE e.first_seen_ts > (now() AT TIME ZONE 'UTC') - INTERVAL 48 HOUR
GROUP BY 1,2,3,4
ORDER BY breadth DESC, first_seen_ts DESC;
```

### 未来宏观/财报事件
```sql
-- 未来 FOMC 会议
SELECT event_date, detail, has_press_conf FROM macro_calendar
WHERE event_type='FOMC' AND event_date >= current_date ORDER BY event_date;

-- 未来加密股财报
SELECT ticker, company, event_datetime, fiscal_period FROM corp_events
WHERE event_datetime >= (now() AT TIME ZONE 'UTC') ORDER BY event_datetime;
```

### 采集健康（分析前先自查）
```sql
SELECT collector,
       MAX(started_at) FILTER (WHERE status='ok') AS last_ok,
       MAX(started_at)                            AS last_run,
       arg_max(status, started_at)                AS last_status,
       round(date_diff('minute', MAX(started_at),
             (now() AT TIME ZONE 'UTC'))/60.0, 1) AS hrs_ago
FROM collector_runs GROUP BY 1 ORDER BY hrs_ago DESC;
```
> **分析前务必查这个**。如果某源 last_ok 很旧，说明"没数据"可能是采集器坏了（§P1 沉默故障），
> 而不是市场平静。基于坏数据的分析比没有分析更危险。
>
> **但别把正常节奏误判成故障**：`status='empty'` 多数是真没新数据——RSS 每 10 分钟跑
> 但新闻没那么密；polygon 只在美股交易时段（周一至五）跑；EIA/CFTC 是周报；
> PCE/CPI/非农是月频且滞后 1–2 个月。判断缺口前先核上游最新发布时间。

### Polymarket 隐含概率跳变（地缘信号）
```sql
SELECT ts, outcome, implied_prob, volume24hr
FROM polymarket_snapshots
WHERE market_slug LIKE '%fed%interest%'
  AND ts > (now() AT TIME ZONE 'UTC') - INTERVAL 7 DAY
ORDER BY market_slug, outcome, ts;
```

### OFAC 新制裁地址（硬信号）
```sql
SELECT symbol, COUNT(*) AS new_addresses, MIN(first_seen) AS first_detected
FROM ofac_crypto_addresses
WHERE first_seen > (now() AT TIME ZONE 'UTC') - INTERVAL 7 DAY
GROUP BY symbol ORDER BY new_addresses DESC;
```

### GDELT 地缘情绪（risk-on/off 背景）
```sql
SELECT theme_bucket, SUM(doc_count) AS total_docs, AVG(avg_tone) AS avg_tone_24h
FROM gdelt_tone
WHERE ts_hour > (now() AT TIME ZONE 'UTC') - INTERVAL 24 HOUR
GROUP BY theme_bucket ORDER BY total_docs DESC;
```
> **tone 解读**：负数 = 负面情绪，正数 = 正面。骤降（如从 +2 跌到 -5）= 情绪转负 = risk-off 压力。
> **doc_count 突增**（如平时 50/小时，突然 500）= 关注度爆发。两者结合是软领先量。

## 边界

- 本 skill **只讲怎么取**。分类/打分/判断分别是 [[crypto-news-triage]]、[[crypto-priced-in-check]]、[[crypto-verdict-write]] 的职责。
- 永远 `read_only=True`。
- 时间统一 UTC，见上面「时区」一节。
