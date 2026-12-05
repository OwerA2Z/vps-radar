# VPS Radar v2 系统架构与工程设计文档

> 本文档完整梳理 VPS Radar 历经路线 A（实时多通道推送与滑动窗口基准）、路线 B（LLM 提纯升级、帖子生命周期与解析质量看板）、路线 C（多 SKU 对比、关注备份与残值计算器）及路线 D（静态加密、滑动窗口限流、AI 行情简报、浅/深主题与响应式适配）演进后的当前生产架构。初版 MVP 算法推演仍保留于 [radar-mvp-design.md](radar-mvp-design.md)。

---

## 1. 整体架构

```mermaid
flowchart LR
    RSS["NodeSeek 官方 RSS\nhttps://rss.nodeseek.com/"] --> Worker["worker.py\n独立采集 Worker + 定时简报 + 心跳探活"]
    Worker --> Collector["collector.py\nETag/LM + 增量解析 + 定向重解析"]
    Collector --> Parser["parser.py\n动态词典 + 生命周期 + 精确Decimal + JSON Mode LLM"]
    AdminStore["admin_store.py + crypto.py\nFernet 凭据加密 / AI&推送&汇率&词典配置 / LLM 配额"] --> Parser
    AdminStore --> Notifier["notifier.py\nTG/Bark/飞书/Webhook + IP绑定 + 15s硬超时 + CAS重试"]
    Collector --> DB[("PostgreSQL 16 / SQLite WAL\n13 张业务与运维表")]
    Parser --> DB
    DB --> Analyzer["analyzer.py\n30D+IQR基准 / 7D去重 / 闭环 / 物化评分 / 质量看板"]
    Analyzer --> DB
    DB --> Digest["digest.py\n5维日报周报 + CAS定时生成与补推"]
    Digest --> Notifier
    Collector --> Notifier
    DB --> API["main.py + rate_limit.py + cache.py\nFastAPI + 单层代理头限流 + 有界LRU/TTL缓存"]
    API --> UI["frontend/dist\nReact 19 7视图 + ECharts + 浅深主题 + Vitest"]
```

### 运行形态
- **Docker 生产模式**：`postgres`（PG 16）+ `worker`（独立 RSS 采集、失败推送重试与定时简报巡检，原子写入心跳文件）+ `web`（多 Worker Uvicorn，`--no-proxy-headers`，`ENABLE_SCHEDULER=0`，默认绑定 `127.0.0.1:8000`）。
- **本地单机模式**：SQLite WAL（`PRAGMA journal_mode=WAL; synchronous=NORMAL; foreign_keys=ON; busy_timeout=15000;`），FastAPI `lifespan` 内置异步后台调度器。

---

## 2. 数据库表清单（13 张表，SQLAlchemy 2.x Core 双引擎兼容）

| 表名 | 主键 / 唯一约束 | 核心职责与关键字段 |
|---|---|---|
| `raw_posts` | `post_id (PK)` | 全站 RSS 原始帖元数据（`title`, `description`, `category`, `creator`, `link`, `pub_date`, `fetched_at`, `is_demo`）；缺日期帖仅元数据变化时保留首次 `fetched_at` |
| `trade_records` | `post_id (PK)` | 结构化交易记录，含 `direction`、`trade_status`（`active`/`closed`，旧库升级自动纯规则回填）、`asset_type`、`vendor`、`sku_key`、`price_mode`、`ask_price_cny`、`renew_price`、`residual_value_cny`、`net_premium_cny`、`transfer_type`、`parse_source`、`confidence` |
| `flip_pairs` | `id (PK)`, `UQ(buy_post_id, sell_post_id)` | 同用户同具体已注册 SKU 先收后出闭环配对（`0 <= hold_days <= 30`） |
| `trader_scores` | `id (PK)`, `UQ(creator, is_demo)` | 物化四维倒手特征评分表（含 7 天同机短窗去重后的频次与溢价偏离、标签与主营商家） |
| `alerts` | `id (PK)`, `alert_key (UNIQUE)` | 自动预警（`flip_loop` / `high_freq_trader` / `price_spike` / `bargain_drop`），重算幂等保留 `is_read`，已完结帖自动剔除活跃价格预警 |
| `watchlist` | `id (PK)`, `UQ(target_type, target_value)` | 本地模式关注列表（`user` / `sku`）；公开模式存访客浏览器 `localStorage`（`ns_radar_prefs_v2`） |
| `sync_meta` | `id (PK=1)` | 最近一次 RSS 同步时间、状态、新增条数与错误信息（公开模式脱敏） |
| `http_fetch_state` | `url (PK)` | RSS 条件请求水位（`etag`, `last_modified`, `updated_at`），支持 `304 Not Modified` 与防旧水位覆写 |
| `app_settings` | `key (PK)` | 系统动态配置与轻量元数据（`llm_config`, `notify_config`, `fx_rates`, `non_vps_keywords`, `digest_config`, `catalog_revision`, 跨进程操作租约与一次性迁移标记等） |
| `vendor_catalog` | `vendor_id (PK)` | 在线可维护的商家与 SKU 规则词典（支持别名、正则、独占规则、负向排除与默认续费参数） |
| `alert_deliveries` | `id (PK)`, `UQ(alert_key, channel_id)` | 实时推送与简报投递审计与重试队列（`status`, `attempt_count`, `next_retry_at`, `payload_json`, `error_message`） |
| `llm_usage_daily` | `day (PK, YYYY-MM-DD)` | 按展示时区统计的每日 LLM 配额与用量（`calls`, `success_calls`, `failed_calls`, `json_fallback_calls`, `quota_skipped`, Token 与耗时） |
| `market_digests` | `id (PK)`, `digest_key (UNIQUE)` | 市场行情日报/周报持久化表（`status`: `generating`/`ready`；`push_status`: `idle`/`pending`/`pushing`/`sent`/`failed`；`content_version`、`push_generation`、`push_attempt_count`、`next_push_retry_at`、`pushed_at`） |

---

## 3. 并发锁序、状态机与安全设计

### 3.1 全局升序写域锁（杜绝 PG/SQLite AB-BA 死锁）
`get_write_conn` 内部对请求的锁集合强制 `sorted({...})` 按升序获取（PostgreSQL 使用 `pg_advisory_xact_lock`，SQLite 先获取按 `(engine_key, lock_id)` 隔离的 `RLock` 再开启 `BEGIN IMMEDIATE`）：

| 常量名 | 编号 | 保护域 |
|---|---|---|
| `ADVISORY_LOCK_INIT_DB` | `742001` | 启动建表与列补齐（释放后再做存量回填） |
| `ADVISORY_LOCK_ANALYTICS_REAL` | `742010` | 真实数据域入库、重算、重试复核帖子状态 |
| `ADVISORY_LOCK_ANALYTICS_DEMO` | `742011` | 演示数据域入库、重算、清空 |
| `ADVISORY_LOCK_ADMIN` | `742020` | 后台配置、词典修改、跨进程操作租约、历史重解析写回 |
| `ADVISORY_LOCK_NOTIFY` | `742030` | `alert_deliveries` 原子认领、取消与回写 |
| `ADVISORY_LOCK_LLM_USAGE` | `742040` | `llm_usage_daily` 每日配额原子预占与结算 |
| `ADVISORY_LOCK_DIGEST` | `742050` | `market_digests` 定时生成占位、手动防逆序覆盖与推送代次 CAS |

关键约束：
- **所有外部 HTTP 请求（RSS、LLM、通知推送）严格在 DB 写事务之外执行**；
- 推送到期重试复核帖子生命周期时，在同一短写事务内按升序同时持有 `(742010, 742030)`，消除 PostgreSQL 下「采集已完结 vs 重试仍认领」的跨锁域间隙。

### 3.2 核心 CAS 状态机
1. **实时推送与重试（`alert_deliveries`）**：
   - 发包前临近 CAS 认领（`status='pending'`, `attempt_count += 1`），发包前即扣减通道 `max_per_round` 预算且写库异常绝不返还；
   - 到期重试在同一写事务内复核 `trade_records.trade_status` 与活跃 `alerts`：若帖子已完结或预警失效，直接 CAS 推进 `attempt_count = MAX_TOTAL_ATTEMPTS`、`next_retry_at = None`，0 发包且不消耗通道预算；
   - 推送出站除单次读写超时与 16 KB 响应上限外，强制 15 秒全链路总预算（覆盖 DNS、建连、响应头与读流）：在受有界守护线程约束的限时边界内执行，每次 IP 尝试动态将 `httpx.Timeout` 压紧至剩余预算，超预算时调用方准时返回超时并在后台安全关闭晚到响应与连接，拦截慢 DNS、晚到空 `204` 及慢滴答流拖垮 300s `pending` 租约。
2. **行情简报生成与推送（`market_digests`）**：
   - 生成态（`status`）与投递态（`push_status`）解耦；
   - 定时生成采用 `status='generating'` + `updated_at == claim_ts` CAS 防多 Worker 并发双生成；手动生成基于单调发起时刻防早启动慢任务逆序覆盖新正文；
   - 推送 CAS 代次（`push_generation`）与定时自动重试次数（`push_attempt_count`）分离：手动推送仅推进 `push_generation`（不消耗定时重试额度），且与未超期的在途自动推送（`push_status='pushing'` 有效租约内）互斥直接返回 `push_in_progress`、版本陈旧时返回 `stale_digest_version` 均 0 发包；定时推送推进两者并在回写时按 `push_generation` + `content_version` CAS 校验，且 `pushed_at` 保证单调不倒退；定时补推每条认领与退避均取实时时钟。
3. **LLM 每日配额**：
   - 当 `max_calls_per_day > 0` 时，DB 写入异常或 SQLite 文件缺失均严格 **fail-closed** 熔断回退规则模式；仅成功预占（`status="reserved"`）的请求结算结果，杜绝 `success_calls > calls`。

### 3.3 网络、加密与限流安全
- **出站 SSRF 防护**：AI 与推送均在发包前解析全部 DNS IP 并校验非私网/环回/链路本地/保留/CGNAT 地址，直接向已验 IP 建连并注入 `Host` 与 TLS `sni_hostname`，禁用代理（`trust_env=False`）与重定向（`follow_redirects=False`）。
- **静态凭据加密（`crypto.py`）**：配置 `APP_SECRET_KEY` 后，AI API Key 与推送通道密钥以 `enc:v1:<fernet>` 密文落库；支持 `APP_SECRET_KEY_PREVIOUS` 在密钥轮换期透明解密旧密文。
- **滑动窗口限流与单层代理头（`rate_limit.py`）**：Uvicorn 关闭 `--no-proxy-headers`；应用层仅在 `TRUST_PROXY_HEADERS=1` 且直连 peer 属于 `TRUSTED_PROXY_IPS` 时解析一层可信代理头；保护管理员令牌校验、多 SKU 对比、倒手榜与用户搜索等高成本端点。

---

## 4. API 路由总览

### 4.1 健康检查与公开只读接口
| 方法与路径 | 说明 |
|---|---|
| `GET /api/healthz` / `GET /api/health` | 轻量数据库探活（`SELECT 1`） / 详细运行指标 |
| `GET /api/overview` | 总览统计、重点商家行情卡、最新同步状态与公开模式 `alert_keys`（最多返回 500 条，并附 `alert_keys_total` / `alert_keys_truncated` 标识） |
| `GET /api/vendors` / `GET /api/calculator/meta` | 活跃商家列表 / 残值计算器元数据（SKU 预设、周期与实时生效汇率） |
| `GET /api/skus` / `GET /api/skus/compare` / `GET /api/skus/{sku_key}/trend` | SKU 行情列表 / 最多 4 机型多 SKU 对比（带限流） / 单机型散点与时区日聚合趋势 |
| `GET /api/traders` | 倒手特征雷达榜（搜索、风险筛选、5 维排序、分页与 `creators` 批量查询，带限流） |
| `GET /api/users/search` / `GET /api/users/{creator}` | 用户搜索（带限流） / 单用户四维评分、板块成分与发帖时间轴 |
| `GET /api/alerts` | 预警列表（支持按类型、级别、已读状态与分页筛选） |
| `GET /api/digests/latest` / `GET /api/digests` | 获取最新或历史市场行情日报/周报 |

### 4.2 本地状态接口（公开模式禁止匿名写，改由浏览器 `localStorage` 管理）
| 方法与路径 | 说明 |
|---|---|
| `POST /api/alerts/{alert_id}/read` / `POST /api/alerts/read-all` | 单条或全部标记预警已读 |
| `GET / POST / DELETE /api/watchlist`、`POST /api/watchlist/import` | 本地关注列表增删查与备份导入 |

### 4.3 管理员受保护接口（`/api/admin/*`、`/api/sync`、`/api/demo*`）
| 分组 | 方法与路径 | 说明 |
|---|---|---|
| 鉴权探针 | `GET /api/admin/auth/status`、`POST /api/admin/auth/verify` | 公开只读布尔状态探针 / 令牌校验（带限流） |
| 采集与运维 | `POST /api/sync`、`POST /api/admin/reparse`、`GET /api/admin/ops/status` | 手动 RSS 同步 / 全量或定向历史重解析 / 跨进程任务状态查询 |
| 演示数据 | `POST /api/demo/load`、`DELETE /api/demo` | 导入或清空演示数据域 |
| AI 提纯 | `GET / PUT /api/admin/settings/ai`、`POST /api/admin/settings/ai/test`、`GET /api/admin/ai/usage` | AI 配置、连通性测试与近 N 日用量/配额统计 |
| 解析质量 | `GET /api/admin/parser/quality`、`POST /api/admin/parser/test` | 解析质量漏斗/未命中词看板与在线试跑沙箱（绝不写入帖子库或触发推送；仅在未启用 AI 提纯时不写入 `llm_usage_daily` 配额统计，开启 AI 时正常走配额预占与统计） |
| 推送通知 | `GET / PUT /api/admin/settings/notify`、`POST /api/admin/settings/notify/test`、`GET /api/admin/notify/logs` | 4 通道配置、草稿测试与投递日志 |
| 汇率与过滤 | `GET / PUT /api/admin/settings/fx` + `/reset`、`GET / PUT /api/admin/settings/non-vps-keywords` + `/reset` | 动态汇率与非 VPS 过滤关键词在线维护与恢复默认 |
| 行情简报 | `GET / PUT /api/admin/settings/digest`、`POST /api/admin/digests/generate`、`POST /api/admin/digests/{id}/push` | 简报定时配置、手动生成与手动推送 |
| 商家词典 | `GET / POST /api/admin/vendors`、`PUT / DELETE /api/admin/vendors/{id}`、`POST /api/admin/vendors/reset-defaults` | 商家与 SKU 正则词典在线管理与默认词典合并/覆盖恢复 |

---

## 5. 测试与 CI 门禁

- **后端测试（`backend/tests/`，143 项）**：覆盖解析规则与精确有理数/十进制舍入、帖子生命周期与多段更新、LLM 动态词典与配额熔断、滑动窗口基准与短窗去重、推送 SSRF/并发 CAS/全链路 15s 超时、简报并发与代次隔离、静态加密、限流、管理后台鉴权与跨进程租约。
- **前端测试（Vitest，14 项）**：
  - `frontend/src/storage.test.ts`：v1→v2 迁移、旧字段兼容与冲突拦截、防原型污染、`replace` 缺字段校验、strict 写失败抛错、256 KB 裁剪保留最新已读；
  - `frontend/src/utils/calculator.test.ts`：严格日历日期校验、`10.50 * 7.25 = 76.13` / `1.06 * 7.25 = 7.69` 精确舍入、过期明盘 `¥0 / ¥130 / ¥2026` 标准文案；
  - `frontend/src/theme.test.ts`：浅/深主题持久化、存储异常降级与图表主题色板。
- **GitHub Actions CI（`.github/workflows/ci.yml`）**：后端 `uv sync --frozen && uv run pytest -q`，前端 `npm ci && npm test && npm run build`。
