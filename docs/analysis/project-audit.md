# VPS Radar 工程全面体检报告

> **核销状态说明（更新于 2026-12-05）**：
> 本文原记录为 2026-12-04 的初版 MVP 基线审计（当时后端 11 项单测）。文中所列全部 **P0（P0-1 ~ P0-5）、P1（P1-1 ~ P1-6）与 P2（P2-1 ~ P2-2）** 问题均已在后续演进（加固轮 + 路线 A / B / C / D + 收官整合）中分阶段彻底落地闭环：
> - **P0 全部闭环**：ECharts Tooltip HTML 转义与 `safeHttpUrl` 协议校验、有界 LRU+TTL+singleflight 缓存、RSS 同步异常二次兜底与 Worker 容错、事务外解析 + 增量跳过 + Pydantic 强校验、PG Advisory Lock / SQLite RLock+`BEGIN IMMEDIATE` 互斥与全局锁序；
> - **P1 全部闭环**：Docker 默认 `127.0.0.1:8000` + `URL.create` 密码编码 + `is_relative_to` + 公开模式脱敏、`*:general` 排除出闭环/基准与预警、独占 `standalone_patterns` 与短别名语境约束、ETag/304 条件请求与内存复用重算、前端骨架/AbortController/防抖/状态一致性、`React.lazy` 分包 + URL 双向同步 + 静态缓存头；
> - **P2 全部闭环**：非 root 锁版本容器 + `/api/healthz` + Worker 心跳探活、展示时区（`DISPLAY_TIMEZONE`）日聚合与正午点位对齐、平滑列迁移与存量自动回填；
> - **当前质量基线**：后端 **139 项 pytest** 全通、前端 **13 项 Vitest** 全通 + `tsc -b && vite build` 0 报错，并接入 GitHub Actions CI 自动门禁。完整现状架构见 [docs/solution/radar-v2-architecture.md](../solution/radar-v2-architecture.md)。以下保留原始基线体检全文供追溯。

- **评估日期**：2026-12-04
- **评估范围**：`backend/`、`frontend/`、`Dockerfile`、`docker-compose.yml`、`Caddyfile.example`、`start.sh`、`.env.example`、`README.md`、`docs/`
- **当前基线**：后端 11 项单元测试全部通过（`uv run pytest -v`），整体代码结构清晰、MVP 闭环完整；主要优化空间集中在**公网安全、内存与并发稳定性、解析准确度、数据库扩展性、前端首屏/状态一致性及工程化基线**。

---

## 一、架构与技术栈概览

- **项目定位**：面向 NodeSeek VPS 二手交易场景的行情监控、净溢价趋势与倒手特征雷达，消费官方公开 RSS（`https://rss.nodeseek.com/`），支持 Docker + PostgreSQL 公开免登录部署与本地 SQLite 零配置运行。
- **后端（`backend/app/`）**：FastAPI + SQLAlchemy Core（7 张表，兼容 SQLite / PostgreSQL）+ `httpx` + `pydantic`；包含 `config.py`、`db.py`、`cache.py`、`parser.py`、`vendors.json`、`collector.py`、`analyzer.py`、`worker.py`、`main.py`、`seed.py`。
- **前端（`frontend/src/`）**：React 19 + TypeScript + Vite 6 + ECharts 5（按需引入）+ Lucide Icons；包含 `App.tsx`、`api.ts`、`storage.ts`、`OverviewTab.tsx`、`TrendTab.tsx`、`TradersTab.tsx`、`UserTimelineTab.tsx`。
- **部署**：多阶段 `Dockerfile`（Node 22 + Python 3.12 + `uv`）、`docker-compose.yml`（`postgres` + `worker` + `web`）、`Caddyfile.example`、`start.sh`。

---

## 二、P0（高危 / 阻塞：安全漏洞、OOM、稳定性与数据一致性风险）

### P0-1. ECharts Tooltip 存在存储型 XSS 风险，外部帖子链接未校验协议
- **现状与位置**：
  - `frontend/src/components/TrendTab.tsx:125-161`：`tooltip.formatter` 直接拼接未转义的 `${raw.title}`、`${raw.creator}`、`${raw.expire_date}`、`${raw.transfer_type}` 返回 HTML 字符串，ECharts 默认以 `innerHTML` 渲染；后端 `backend/app/collector.py:188` 入库 `title`/`creator` 时未做 HTML 转义。
  - `frontend/src/components/TrendTab.tsx:432`、`frontend/src/components/UserTimelineTab.tsx:353-370, 420-426`：直接渲染 `<a href={rec.link}>`，未校验协议是否为 `http://` 或 `https://`。
- **潜在影响**：公开 RSS 标题或用户名携带恶意 HTML/事件属性可触发存储型 XSS；异常 `link` 字段可能导致 `javascript:` 执行。
- **推荐方案**：新增 `escapeHtml()` 转义所有拼入 ECharts `formatter` 的动态文本；新增 `safeHttpUrl()` 校验外部链接仅允许 `http://` / `https://`，不合法则禁用跳转。
- **工作量**：小。

### P0-2. 进程内 `TTLCache` 无容量上限与过期淘汰，公开部署可被打爆 OOM
- **现状与位置**：
  - `backend/app/cache.py:12-38`：`TTLCache._store` 为无上限 `dict`，过期键永不主动清理。
  - `backend/app/main.py:232, 249, 323, 343`：将任意路径/查询参数直接拼入 `cache_key`（如 `user:{creator}`、`trend:{sku_key}`、`skus:...:{vendor}`、`alerts:...:{alert_type}:{severity}`），且对不存在的用户/SKU 依然缓存完整空响应。
  - 在 Docker 独立 `worker` + `PUBLIC_MODE=1` 架构下，`worker` 与 `web` 进程隔离，`web` 侧 `api_cache.clear()` 几乎不会被触发。
- **潜在影响**：公网高频遍历随机路径可导致 `web` 容器内存持续上涨直至 OOM；缺少防缓存击穿（singleflight）机制，TTL 过期瞬间易高并发穿透数据库。
- **推荐方案**：改造 `TTLCache` 为有界 LRU+TTL 缓存（`OrderedDict` + `maxsize` + 过期淘汰）并增加按 key 的并发去重锁；对枚举类查询参数做白名单校验；空结果（未收录用户/无记录 SKU）不缓存或仅极短缓存。
- **工作量**：小。

### P0-3. RSS 同步异常分支二次访问数据库无兜底，DB 瞬断直接杀死 `worker` 与内置调度器
- **现状与位置**：
  - `backend/app/collector.py:216-227`：`sync_rss_once` 的 `except Exception as exc:` 分支直接写 `sync_meta` 无二次容错。
  - `backend/app/worker.py:45-58` 与 `backend/app/main.py:98-107`：调用 `sync_rss_once()` 时无顶层异常捕获。
- **潜在影响**：数据库抖动或锁超时会导致异常处理分支抛二次异常：Docker 下 `worker` 反复崩溃重启；本地单进程模式下 `_rss_scheduler_loop` 协程静默永久退出。
- **推荐方案**：`collector.py` 异常分支的 `sync_meta` 写入独立 `try/except` 兜底；`worker.py` 主循环和 `main.py` 调度循环加顶层异常捕获与退避重试。
- **工作量**：小。

### P0-4. 数据库事务内执行同步 LLM HTTP 请求 + 重复消耗 LLM Token + 未校验 LLM 输出
- **现状与位置**：
  - `backend/app/collector.py:90-152, 198-210`：`upsert_posts_and_analyze` 在单个 DB 写事务内逐条调用 `parse_trade_post(..., allow_llm=True)`，而 `backend/app/parser.py:683-763` 会发起最高 15s 的同步 `httpx.Client.post()` 请求。
  - 每 120s 拉回 ~30 条最新帖子大多早已入库且无变化，但均重新解析；对于无标价帖（如“私聊询价”），`parser.py:846-855` 的 `needs_llm` 恒为 `True`，每 2 分钟重复消耗 LLM 费用。
  - `backend/app/parser.py:736-756` 未校验 LLM 返回的枚举值、字段最大长度（如 `String(16)`），且 `isinstance(val, (int, float))` 会放行 `bool`/`NaN`/`Inf`；PostgreSQL 下字段超长触发 `StringDataRightTruncation` 导致整批事务回滚失败。
- **潜在影响**：SQLite 长事务锁库报错、PostgreSQL 连接占用与表膨胀、LLM 费用浪费以及整批同步失败。
- **推荐方案**：将解析与 LLM 调用移出写事务；先查询已存在帖子的 `(post_id, title, description)`，仅对新增或内容有变更的帖子重新解析与调用 LLM；使用 Pydantic 模型对 LLM 输出做严格枚举、长度截断、`math.isfinite` 与非 `bool` 校验，并复用 `httpx.Client`。
- **工作量**：中。

### P0-5. 并发分析重算与多进程冷启动建表无互斥锁
- **现状与位置**：
  - `backend/app/analyzer.py:337-345, 510-530`：`recompute_analytics` 全量 `DELETE + INSERT` `flip_pairs`/`trader_scores` 并循环 `UPSERT` `alerts`，全程无锁保护；`worker` 定时同步与 `POST /api/sync` 并发时易在 PG 上死锁或唯一键冲突。
  - `backend/app/main.py:111` 与 `backend/app/worker.py:36`：Docker 启动时 `worker` 和 2 个 Uvicorn `web` 共 3 个进程并发 `metadata.create_all(engine)`，冷库建表易报 `pg_type_typname_nsp_index` 唯一冲突；且 `web` 的 `init_db()` 无重试机制，关闭时未释放连接池。
- **潜在影响**：新环境首次启动偶发失败；手动同步与后台同步并发时偶发 500/死锁。
- **推荐方案**：PG 使用 `pg_advisory_xact_lock`、SQLite 使用进程内 `threading.Lock`（配合 `BEGIN IMMEDIATE`）保护重算与建表；`web` 启动 `init_db()` 增加就绪重试并在 `lifespan` `finally` 调用 `dispose_all_engines()`。
- **工作量**：中。

---

## 三、P1（高价值优化：部署安全、数据准确度、性能与核心体验）

### P1-1. Docker 公网暴露与配置隐患
- **现状与位置**：
  - `docker-compose.yml:48-49`：端口映射 `"${WEB_PORT:-8000}:8000"` 默认监听 `0.0.0.0:8000`，与 `README.md:36` 的 `127.0.0.1:8000` 不符。
  - `docker-compose.yml:8, 27, 51`：直接拼接 `${POSTGRES_PASSWORD}` 构造 `DATABASE_URL`，密码含 `@:/#%?` 等特殊字符会解析失败。
  - `docker-compose.yml:50-60`：`web` 缺失 `NODESEEK_RSS_URL`、`LLM_TIMEOUT_SECONDS` 与全部 `FX_*` 环境变量，手动 `/api/sync` 与 `worker` 口径不一致。
  - `backend/app/main.py:446-448`：SPA 静态文件回退使用 `str(candidate).startswith(...)`，存在同前缀兄弟目录绕过隐患，应改为 `Path.is_relative_to()`。
  - `backend/app/collector.py:225` + `backend/app/main.py:168`：`sync_meta.error_message` 原始异常通过免登录 `/api/health`、`/api/overview` 暴露，可能泄露内部连接/URL 信息。
- **推荐方案**：绑定改为 `${WEB_BIND_HOST:-127.0.0.1}:${WEB_PORT:-8000}:8000`；后端支持通过 `POSTGRES_HOST/PORT/USER/PASSWORD/DB` 使用 `sqlalchemy.engine.URL.create(...)` 安全构造连接；`docker-compose.yml` 抽取 `x-common-env` 共享环境配置；`serve_spa` 改用 `is_relative_to()`；`PUBLIC_MODE` 下对外脱敏 `error_message`。
- **工作量**：小~中。

### P1-2. 倒手配对与价格预警混入 `*:general` 通用 SKU
- **现状与位置**：`backend/app/analyzer.py:65, 275, 437` 仅排除 `sku_key != "unknown"`，未排除 `dmit:general`、`bwh:general`、`vmiss:general` 等兜底 SKU。
- **潜在影响**：同一商家下不同档次未收录机型混在一起计算中位数与闭环配对，造成错误倒手加分与大量无效价格偏离预警。
- **推荐方案**：在闭环配对、`_compute_sku_sell_medians` 及价格偏离预警中统一排除 `sku_key.endswith(":general")`（SQL 层过滤 `~sku_key.like("%:general")`），`*:general` 仅作为兜底归类展示。
- **工作量**：小。

### P1-3. 规则解析器存在泛化线路词误归属与过去日期误作到期日
- **现状与位置**：
  - `backend/app/parser.py:221-241` + `backend/app/vendors.json:279-369`：无商家名时允许匹配 `priority == 1` 商家的全部 SKU，但 VMISS 包含 `美西[\s]*cn2`、`洛杉矶[\s]*cn2`、`日本[\s]*iij`、`香港[\s]*bgp` 等通用线路词，易把其他商家帖子高置信度误归属。
  - `backend/app/vendors.json:379, 515, 583` + `backend/app/parser.py:302-305`：`rn`、`claw`、`alice` 等短英文别名无上下文约束直接判为 VPS。
  - `backend/app/parser.py:438-450, 479`：兜底日期提取会把“购买日期”（过去日期）误作到期日，折算为 `residual_value_cny = 0.0`，导致整笔一口价全计入 `net_premium_cny`，污染中位数并产生误报。
- **推荐方案**：为 `vendors.json` 拆分高独占型号专用的 `standalone_patterns` 供无商家名时匹配；收紧短英文别名匹配条件；兜底日期过滤早于 `pub_dt - 3 天` 的过去日期，且 `exp_dt < pub_dt` 时 `residual_value_cny` 保持 `None`。
- **工作量**：中。

### P1-4. 全量重算与只读聚合随历史增长线性劣化
- **现状与位置**：
  - `backend/app/collector.py:153`：即使 `added == 0` 且无内容变更仍每 120s 全量重算；`recompute_analytics` 重复全表扫描 `trade_records` 4~5 次（`_compute_sku_sell_medians` 被连调两次），循环逐条 `UPSERT` `alerts`；RSS 请求未利用 `ETag` / `If-Modified-Since` 且无瞬时网络重试。
  - `backend/app/analyzer.py:611-1054`：`get_overview` 单次 10 条 SQL、`list_skus` 全表拉回 Python 分组、`get_sku_trend` 无时间窗口与条数上限。
  - `backend/app/db.py:70-74, 167-204`：`_ENGINES` 懒初始化缺线程锁；缺少 `(is_demo, asset_type, direction, pub_date)` 复合索引。
- **推荐方案**：支持 RSS `ETag`/`If-Modified-Since` 与轻重试；无变更跳过重算；`recompute_analytics` 复用内存数据并批量 `UPSERT` 预警；`get_sku_trend` 增加 `days`（如默认 90 天，支持全量）与 `limit` 上限；补复合索引与 `_ENGINES` 锁。
- **工作量**：中~大。

### P1-5. 前端关键交互缺陷
- **现状与位置**：
  - `frontend/src/App.tsx:24, 35-36, 154-203`：`overview` 返回前 `publicMode` 默认 `false`，导致公开站首屏闪烁管理按钮并触发 `/api/alerts` 二次请求。
  - `frontend/src/components/OverviewTab.tsx:88-91, 129`：公网未读预警 KPI 基于筛选后的列表计算，切换下拉框时全局 KPI 乱跳。
  - `TrendTab.tsx` / `TradersTab.tsx` / `UserTimelineTab.tsx`：本地模式下用 `server.is_watched || localPrefs.has(...)` 显示、却用 `localPrefs.toggleWatched*()` 决定动作，服务端已关注时首次点“取消关注”反触发 `addWatch`。
  - `OverviewTab.tsx` / `TradersTab.tsx` 缺少 `catch` 与 `AbortController`；`UserTimelineTab.tsx` 用户搜索无防抖；`api.ts` GET/DELETE 带 `Content-Type`、无超时且直接弹 FastAPI 原始 JSON 错误。
- **推荐方案**：确定 `publicMode` 前渲染占位骨架；未读数与筛选解耦；修正 `toggleWatch` 目标状态；统一补全 `AbortController`、超时、错误解析和搜索防抖。
- **工作量**：中。

### P1-6. 前端首屏单 Chunk 767 KB + 缺少 URL 路由与静态缓存策略
- **现状与位置**：`frontend/dist/assets/index-*.js` 达 767 KB（静态导入全部 Tab 导致首页即加载 ECharts）；Tab/SKU/用户状态全在内存 `useState` 无法分享或刷新保留；`main.py` 和 `Caddyfile.example` 未配 `/assets/*` 长期缓存与 `index.html` `no-cache`。
- **推荐方案**：`React.lazy` 懒加载图表 Tab + `vite.config.ts` `manualChunks` 拆分 `echarts`/`react`；URL query 双向同步 Tab/SKU/用户；补静态缓存头与 Caddy 限流示例。
- **工作量**：中。

---

## 四、P2（架构与工程化改进）

### P2-1. 容器安全基线与可观测性
- `Dockerfile` 非 root 运行、锁定 `uv` 镜像版本、`uv sync --frozen` 与严格 `npm ci`；`docker-compose.yml` 共享 `image` 并为 `worker` 增健康检查；`main.py` 补全日志配置并拆分轻量 `/api/healthz`。

### P2-2. 日聚合时区偏差与 Schema 迁移管理
- `analyzer.py:738` 按 UTC 截断日期导致北京时间 00:00–08:00 落入前一天，应按配置时区（默认 `Asia/Shanghai`）聚合；中长期引入 Alembic 管理迁移与 `TIMESTAMPTZ`。

### P2-3. 模块解耦与代码/文档去重
- 拆分 1155 行的 `analyzer.py` 为物化重算与只读查询模块；清理 `parser.py` 重复分支并预编译 `vendors.json` 正则；抽取前端重复的风险常量和 `useWatchlist` Hook；同步更新 `docs/solution/radar-mvp-design.md` 中残留旧文案。

### P2-4. 测试覆盖与 CI
- 补齐 `collector.py`、`worker.py`、`cache.py`、LLM 脏输出防御、SPA 路径越界及 PostgreSQL 集成测试；引入 `ruff`、`tsc --noEmit` 与 GitHub Actions CI。

---

## 五、分阶段优化路线图

| 阶段 | 包含条目 | 目标 |
| --- | --- | --- |
| **Phase 1（安全与稳定性止血）** | P0-1、P0-2、P0-3、P1-1 | 消除 XSS、公网 OOM、DB 瞬断崩溃与 Docker/路径/错误信息暴露隐患 |
| **Phase 2（数据准确度与核心性能）** | P0-4、P0-5、P1-2、P1-3、P1-4 | 事务外增量解析与 LLM 校验、并发互斥锁、排除 `*:general` 与解析纠偏、增量重算/ETag/查询限窗 |
| **Phase 3（前端体验与工程化）** | P1-5、P1-6、P2-1 ~ P2-4 | 修复前端交互 Bug、懒加载拆包与 URL 路由、容器安全/时区/解耦与 CI 补全 |
