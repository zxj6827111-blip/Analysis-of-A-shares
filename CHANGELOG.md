# 更新日志 (Changelog)

本文件记录每个版本的变更内容。**每次版本更新必须在此记录，
并在 GitHub Releases 中发布对应的版本说明。**

版本号规则：
- 语义版本号维护在 `wtpy/apps/astock/version.py` 的 `APP_VERSION`
- 每次发版递增版本号（如 2.0 → 2.1 → 2.2），并打 `v{版本号}` 的 git tag
- 提交后右上角版本号自动显示新版本

## [3.3.2] - 2027-01-01

### 修复
- **节前最后交易日导出的周报月卦仍停留在上月（应进入当月已收官月K）**：
  - 场景：2026-12-31（周四）为当周最后交易日（周五 1/1 元旦休市），EOD 链尾
    自动生成的周报 query_date=20261231，月卦列仍显示 `月卦月线-组合(2026-11)`
    （适用 12/28-12/31，已结束的本周），而不是下一交易周 2027-01-04~01-08
    应使用的 `2026-12` 月卦；
  - 根因：周报目标周锚定仍用「查询日 + 3 天所在 ISO 周」近似——12/31 + 3 天
    = 2027-01-03（周日）落在 2026-W53，仍指向刚结束的本周；有交易日历后应
    按「查询日之后第一个交易日所在 ISO 周」判定；
  - 修复：新增 `_next_open_after` / `_target_week_monday`，有日历（前瞻
    `trade_cal_forward.json` 或历史 `calendar_path`）且可判定时目标周 = 查询日
    之后第一个交易日所在周（节前最后交易日自动看下一交易周）；无日历/不可
    判定仍退化旧「+3 天」近似；
  - 效果：2026-12-31 导出月卦列恢复为单组 `月卦月线-组合(2026-12)`
    （meta `2026-12:适用1/4-1/8`）；2026-12-25 导出仍为 `2026-11` 单组不变；
  - meta note 同步改写目标周口径说明。

### 测试
- `test_bagua_query.py` 新增 / 扩展：2026-12-31 切段单组 `2026-12 / 1/4-1/8`、
  前瞻日历读取覆盖该日、2026-12-31 导出 17 列 `月卦月线-组合(2026-12)` 集成
  测试；63 项通过。

## [3.3.1] - 2026-12-30

### 修复
- **跨月周月卦切段改用真实交易日历，节假日休市不再被误当成交易日**：周五晚/周末
  导出看下周时，切段原先只看周一~周五；如 2026-12-25（周五）导出，目标周
  12/28~1/1 把 2027-01-01（元旦休市）当交易日，多出「月卦月线-组合(2026-12,适用1/1)」
  一列（且按 12 月未收官月K 计算的临时卦）。
  - 新增 `_trading_open_dates_for_week`：优先读 `storage_root/trade_cal_forward.json`
    （Tushare `trade_cal` 前瞻缓存，EOD 调度每周刷新），其次读 `cfg.calendar_path`
    历史日历；`_month_attributions` 按真实开市日切段与标注适用段，节假日休市不计；
  - 日历缺失或未覆盖目标周时退化为原周一~周五近似，不停摆；
  - 导出主表/信号 sheet 与跟踪页 `bagua_period_asof_map` 统一接入；
  - 2026-12-25 导出目标周 12/28~1/1 恢复为单组 `月卦月线-组合(2026-11)`；
    跨年周 2024-12-30 适用段修正为 `1/2-1/3`。

### 测试
- `test_bagua_query.py` 新增 4 项（元旦节假日切段、跨年适用段、前瞻日历读取、
  2026-12-25 导出 17 列单组集成测试），62 项通过。
- 同步补齐 `test_track_bagua_callchain.py` Node 桩件的 `window` 全局（v3.3.0
  引入 `window.__wbDailyActive` 后该测试 5 项报错），恢复 CI 全绿。

## [3.3.0] - 2026-12-24

### 新增
- **「跟踪 → 日线指标报告」新增「底部红柱双回踩」与「30分钟监控」只读子页签**：
  - 只读消费共享目录 `survivor_report_v1/indicators/double_pullback/`（可用
    `ASTOCK_DAILY_INDICATOR_DIR` / `ASTOCK_DP_INTRADAY_DIR` 覆盖），不重复计算、不推送；
  - 日线指标报告展示全市场扫描数、五日预警密度、首次 RQ 主组/对照组、新增 B 预警、
    持续观察、失效/过期及逐股诊断搜索；30 分钟监控展示盘前区间/量上限与盘前+8 个
    时点的 A/D/B/C/待核/E 意见、等级变化、行业广度与风险/缺项说明；
  - 新增只读 API：`/api/v1/daily-indicators`、`/api/v1/daily-indicators/dates|report|stock|markdown`
    与 `/api/v1/daily-indicators/intraday`、`/intraday/dates|slots|report|stock|markdown`；
  - 严格校验报告修订标记/日期/状态/计数与配对关系，旧版或损坏文件不展示；Markdown 按合格 JSON
    渲染，与主仓导出一致。

### 测试
- `test_daily_indicator_reports.py`（8 例）与 `test_intraday_monitor_reports.py`（3 例）通过；
  前端沿用现有工作台样式，无新增依赖。

## [3.2.0] - 2026-09-23

### 新增
- **数据自动更新改为「每周最后一个交易日」触发**（原固定周五）：节假日前移自动
  提前——如 2026-09-25（周五，中秋节）休市，更新改在 9-24（周四）18:30 触发。
  判定依据 Tushare `trade_cal` 前瞻交易日历（交易所级 SSE 日历，沪深北节假日
  一致），按年/周缓存在 `storage/astock/trade_cal_forward.json`；日历缺失或覆盖
  不到本周时**自动退化为固定周五**（`ASTOCK_EOD_SYNC_WEEKDAY`），绝不静默停更。
  - `ASTOCK_EOD_SYNC_SCHEDULE=last_trading_day|weekday`（默认 last_trading_day，
    显式设 `weekday` 可完全退旧行为）；
  - 调度线程工作日每日在触发时点醒来一次做日历判定（日历读写均为本地 JSON）。
- **北交所（BSE）股票数据接入**（`ASTOCK_EOD_SYNC_INCLUDE_BSE=1` 默认开）：
  - EOD delta 链开启「新票发现」：Tushare 现行上市名单与 overlay 池做差，
    新上市票/首批北交所**逐票拉全历史播种入库**（raw + adj_factor 同批），
    consolidation 时自然并进 base；名单拉取失败回退 base 票池，不停更。
  - **池可见性闭环**：overlay 每次发布后链尾写 `eod_universe_latest.json`
    （现役全市场名单），`_universe_from_data_root`/`select_universe` 优先读它
    （TDX 时代 `universe.json` 退为兜底），`BaguaPlaneSession` 把 delta-only
    票合成记录纳入解析索引——新票「入库即入池」，不必等 consolidation
    （~60 交易日）。导出/复核/卦象查询同源生效。
  - `sync_tushare_incremental`（非 delta 路径）补齐 `--include-bse` 透传；
    名称/上市日期元数据缓存（`rizhu_list_dates.json`）同源纳入北交所；
    涨跌幅规则支持北交所 30%（`*ST` 亦是 30%，无 5% 特例）。
  - 卦象查询/筛选/导出票池与数据面同源，北交所票自动可查询、可导出
    （`stock-all` 含 BSE，代码列展示 `bj920xxx`）。
- **EOD 链尾自动生成「全市场数据表」供前端一键下载**（`ASTOCK_EOD_AUTO_EXPORT_ENABLED`
  默认开）：内容为大盘指数（index-all）、ETF（etf-all）、所有 A 股（stock-all，
  含北交所），**不含指标筛选 sheet**（显式 `review_rules=[]`）。
  - 产物落 `storage/astock/bagua_exports/auto_weekly_<date>_*.xlsx`（独立前缀，
    保留最近 `ASTOCK_AUTO_EXPORT_KEEP` 份，默认 4）；
  - 状态写 `storage/astock/auto_export_state.json`（原子），新增
    `GET /api/v1/bagua/export/auto/latest|download`（重启后可下载，路径越界 403）；
  - CLI 补跑：`python -m wtpy.apps.astock export-weekly [--date YYYYMMDD]`；
    重任务走 heavy-job 全局锁，抢锁失败记待办自动退避重试
    （`api._heavy_job_command` 新增 `auto_export_<YYYYMMDD>` 映射）；
  - 数据页新增「📊 全市场数据表」卡片：状态 + 生成时间 + 下载按钮。

### 修复
- 调度链各编排单测补 day-gate 桩并固定 `weekday` 模式（避免单测触网拉日历）。

### 测试
- `test_eod_last_trading_day.py`（17 例：周界判定/退化/缓存刷新）、
  `test_bse_support.py`（BSE 归一/显示/涨跌幅/元数据）、
  `test_auto_export.py`（状态文件/保留期/CLI 接线/下载 API 越界防护）、
  `test_delta_chain_bse.py`（delta 链新票发现与全历史播种、失败回退）；
  EOD 链编排测试断言链尾五段新增自动导出段。

## [3.1.1] - 2026-09-17

### 修复
- **跟踪页名称列整列显示「—」（Tushare-only 部署）**：股票名称解析原先只认三个
  通达信导入时代的本地来源（TDX infoharbor、`universe.json`、预测周报快照），
  纯 Tushare 部署三者全无，导致结算时把空名写进产物（`rows[].name` 为空串），
  跟踪页 L2 名称列、导出 xlsx 的「周明细」名称列整列为空。
  - `service/stock_names.py` 新增第 4 个名称来源：读 `rizhu_list_dates.json` 的
    `stock_names`/`etf_names`（Tushare `stock_basic` 缓存）。**只补前面三源缺失的
    代码、不覆盖本地来源、只读本地文件不联网**（该路径会被表格读取调用）；
    来源指纹纳入该文件，缓存随内容变化失效。
  - 新增 `fill_missing_names()` 公共函数：把 `name` 为空的记录按当前名称源补齐。
  - `api_routes/tracking.py`：L2 明细读取时补齐历史空名行，**不回写不可变产物**
    （已结算的周无需重算）。
  - `service/track_export.py`：导出前同样补齐，避免「页面有名字、导出空列」的口径割裂。
  - 补不到名称仍如实留空，绝不拿代码冒充。
- **测试**：新增 `tests/apps/astock/test_stock_names.py`（9 例）；补跟踪读取路径与
  导出路径各 1 例。修掉 `test_l2_pending_picks_carry_name` 隐含依赖「本机安装通达信」
  的断言（改为显式隔离名称源，CI 与本地结论一致）。

## [2.9] - 2026-08-15

### 新增
- **AStock 行情仓库增量化（overlay_v1）**：例行 EOD 不再每日重写完整行情
  NPZ，改为「稳定基准 blob + DuckDB 版本化增量 + 虚拟 L1/L2 视图」，
  目标将服务器每日净增长控制在 10MB 以内：
  - `DeltaStore`（`data/delta_store.py`）：DuckDB 三表 `sync_batches` /
    `daily_bars` / `adj_factors`，主数据按 symbol + trade_date + batch_seq
    追加不覆盖；同一窗口重复执行幂等；指定 watermark 读取最新可见版本，
    保留数据修订与回测复现
  - `DatasetManifest` 扩展 `storage_mode` / `base_dataset_id` /
    `delta_watermark` / `factor_watermark` / `view_type` 等字段，旧 manifest
    缺省 `blob_snapshot` 完全兼容
  - `MarketDataRepository` 新增 `load_bar_arrays()` / `load_bars_batch()`；
    `load_bars()` 兼容包装；overlay 模式下正式 L1/L2 `latest` 解析到虚拟
    视图，旧显式 dataset id 继续读原 blob
  - 虚拟 L2 = active 基准 + delisted 基准组合股票池 + DuckDB 增量覆盖同日
    数据；虚拟 L1/QFQ = raw × adj_factor_asof/anchor 运行时派生（保持
    4dp 四舍五入、缺因子、leading-gap 规则）
  - EOD 写入：`sync_market_data.py --write-mode delta` 增量事务（短连接、
    单写者、delta 写锁），健康校验成功后才原子发布 overlay watermark；
    发布失败 batch 保持不可见由 72h 治理清理
  - 迁移工具 `scripts/migrate_market_data_overlay.py --plan/--apply/--status`：
    自动选择最新 ready 基准（拒绝 partial/孤儿窗口）
  - 治理工具 `scripts/govern_market_data.py`：`--audit`（磁盘/24h 增长/
    新增 NPZ/水印滞后/孤儿）、`--pin/--unpin/--list-pins`、`--consolidate`
    （60 交易日或 512MB 触发基准合并并重置增量）
  - GC 扩展：overlay 基准按 latest/pin/基准依赖/在途任务计算保留闭包；
    overlay 引用缺失时 fail-closed 拒绝运行
  - 健康接口/EOD 状态：overlay 模式下 freshness 改由 watermark 计算，
    并附带 storage_mode / 基准 id / delta 大小 / watermark 等治理指标
  - 依赖新增 `duckdb>=1.1.0,<2`（requirements.txt / setup.py / 部署自动
    安装）
- 新增测试：`test_overlay_delta.py`（增量幂等/修订/watermark 回放/停牌空
  窗口/事务失败/重复日期/因子 anchor 变化/旧 blob 兼容）、
  `test_overlay_eod_chain.py`（EOD delta 链端到端）、`test_overlay_gc.py`
  （GC 保留闭包 + fail-closed）、`test_overlay_tools.py`（迁移/治理工具）
- 新增对拍验证脚本 `scripts/verify_overlay_parity.py`：200 股 × 3 交易日
  模拟 EOD，虚拟 L2 逐 bar 与完整快照对拍（40600 bars 全对）、L1 QFQ
  逐 bar 一致、0 新增 NPZ
- 性能：500 股批量 L2 读取 ≈0.4x、批量 L1/QFQ ≈0.7x 于旧完整 blob 读取

### 运维
- overlay 启用：`ASTOCK_MARKET_STORAGE_MODE=overlay_v1` + 先跑迁移 --apply
- 回滚：清空该 env 并重启服务（基准 blob 在观察期不修改、不删除）

## [2.8] - 2026-08-15

### 修复
- **卦象导出 name 列在 Tushare-only 部署下全空**：
  - 根因：`resolve_stock_name` 的三个数据源（universe.json / TDX infoharbor / forecast weekly 快照）在 Tushare-only 服务器上均不存在，导致导出 name 列全空（etf-all 仅剩硬编码 watchlist 的 10 个知名宽基有名字）
  - `ensure_name_coverage`：复用日柱补齐的 Tushare 元数据拉取（`stock_basic`/`fund_basic` 的 name 与 list_date 同源），对 `resolve_stock_name` 返回空的代码按 code6 兜底补齐中文名
  - 元数据缓存升级 schema v2：`rizhu_list_dates.json` 同时落盘 `stocks`/`etfs`（list_date）与 `stock_names`/`etf_names`（名称），向后兼容 v1 缓存；name 与日柱共用一次拉取，不重复触网
  - 导出 meta 新增 `name_note` 说明 name 列补齐口径

## [2.7] - 2026-08-15

### 新增
- **卦象导出日柱列补齐（次新股 / ETF）**：
  - Excel 日柱表（`日柱(1).xlsx`）是静态快照，只覆盖约 5395 只股票、无 ETF；次新股与全部 ETF 的日柱列此前为空
  - `ensure_rizhu_coverage`：按上市日期（Tushare `stock_basic` / `fund_basic` 的 list_date）推算 60 甲子日干支补齐缺失代码，锚点 1899-12-22=甲子，口径=上市日当天干支（已与 Excel 表已知值对拍 100% 一致）
  - 上市日期缓存落盘 `storage/astock/rizhu_list_dates.json`，缓存命中不调网络；Tushare 不可用时静默降级，不中断导出
  - Excel 表值永远优先（补齐结果在前、Excel 表覆盖）；导出 meta 新增 `rizhu_note` 说明口径
  - 新增测试：60 甲子对拍、缓存命中/落盘、Tushare 失败降级、导出补齐链路

## [2.6] - 2026-08-15

### 修复
- **股票链增量同步父数据集选择排除指数/ETF 集**：
  - 根因：`_infer_incremental_resume` 选父只用行数+符号数启发式；纯 ETF/指数数据集（`--asset-class index|etf|all` 产物）与股票共用 `tushare/none/1d` scope 且行数达标，被选为股票增量同步的父后历史合并为空（符号 IDX/ETF 与 STK 不匹配），每日增量变孤儿窗口，reconcile 的 base 检查拒绝发布 → 正式 L1/L2 冻结在最后一个全量 base（生产 2026-08-11 起，8-14 晚 raw/factor 已到 0814 但 L1/L2 停在 0810）
  - `_infer_incremental_resume` 排除 `universe_type=index_etf` 标记与纯指数/ETF 符号集，与 `_infer_index_etf_parent` 过滤完全对称
  - `_sync_dataset` 新增 `universe_type` 参数并写入 manifest；ETF 链 full/incremental 产物打 `index_etf` 标记（结构化标记，替代符号名启发式）
  - `_is_tushare_raw_base_candidate` 结构化排除 `index_etf` 标记（正式 L1/L2 base 选择双保险）
  - 新增回归测试 `tests/apps/astock/test_sync_resume_parent.py`（复现生产故障场景）

## [2.5] - 2026-08-14

### 新增
- **Tushare 成分股数据源**：指数/ETF 成分股查询改由 Tushare 提供（`tushare_constituents.py`），替代通达信本地数据；服务器无 TDX 部署可用
- **全市场导出池从数据仓库推导**：导出 ETF 池与全市场股票池统一从 raw 数据根推导；剔除仅含 ETF 的数据集
- **退市股票池自动回补与手动产品合并**：`sync_tushare_delisted.py` 增量自动回补；数据中心新增手动合并产品入口
- **Tushare 依赖正式声明**：`requirements.txt`/`setup.py` 补 `tushare>=1.4.0`（此前仅本机手动安装，服务器部署会导致链路失败）
- **服务端部署就绪性**：`deploy/install_astock.sh`、`deploy/astock.env.example`；日历缺失时 Tushare 兜底；首日全量同步与 ETF 锁

### 修复
- **Tushare bar 顺序归一**：`_sync_dataset` 落盘前按 trade_date 升序排序（Tushare daily 返回倒序，曾导致 blob 倒序、freshness 门与 QFQ 推导失效）
- **Tushare null/NaN OHLC 容错**：指数/基金日线历史空值回落 close、成交量/金额归零，不再崩溃
- **Tushare 全链节流与重试**：跨进程共享限流门（rate gate），整链滞后时退避重试
- **同步状态卡显示**：EOD 自动同步徽标与上次结果展示修复
- **正式面基线排除 ETF-only 数据集**：raw base 选择排除不含股票符号的数据集

## [2.3] - 2026-08-10

### 新增
- **EOD 自动同步可见性与失败重试**：
  - 子进程输出落盘 `sync_logs/eod_sync_<date>.log`（此前写入 DEVNULL，"同步似乎什么都没做"的根因）；watcher 线程记录退出码与结束时间
  - 失败当天以 `ASTOCK_EOD_SYNC_POLL_SECONDS`（默认 30 分钟）间隔自动重试，最多 `ASTOCK_EOD_SYNC_MAX_RETRIES`（默认 2）次；成功即清零
  - `last_trigger_date` 持久化启动恢复：重启不会重复触发当日全链，也不会丢掉失败重试资格
  - `/api/v1/eod-sync/status` 新增 `last_sync_exit_code / last_sync_finished_at / retry_count / pending_retry_at / state_suspect`；数据仓库页状态卡显示上次结果（成功/失败+已重试次数）
  - 启动时校验数据根存在：无可用数据集时醒目提示并给出体检命令，不再静默跳过
- **手动同步互斥与自动续传**：
  - tushare raw 增量加入跨进程 `SyncTaskLock` 硬互斥（EOD 自动同步 / UI 按钮 / cron 并发运行禁止重叠）
  - `data_sync_start` 检测到 EOD 子进程存活返回 409（明确提示等待结束）；反向由脚本内锁兜底
  - 检测到残留 checkpoint（中断/被杀进程遗留）自动附加 `--resume`，不再以 "sync failed" 形式失败关闭
- **CA 公司行为每日自动更新**：由「启动时 30 天检查」改为每个交易日 `ASTOCK_CA_SYNC_TIME`（默认 18:35）定时自动增量同步，日志与退出码落盘，失败次日自动重跑
- **数据中心 UI 分组**：数据卡片按「📥 从 Tushare 拉取 / 🏭 本地自动合成」分组并标注角色（正式L2=成交/估值·卦象面，正式L1=信号面）；去除编号与截止/起始日期输入（手动同步始终拉最新增量）；数据集明细表默认收起
- **新增 `scripts/check_data_root.py` 数据根体检**：检查预置数据根能否被系统直接识别（manifests/blobs/各数据面状态/滞后/完整度），退出码 0=可用、1=不可用、2=可用但不完整

### 修复
- 自动同步启动失败（Popen 异常）不再被当作"当日已完成"：写入非 0 退出码并进入重试闭环
- 服务重启后不再绕过 30 分钟重试间隔立即重试（`pending_retry_at` 未到不触发）
- EOD 与 CA 两个 watcher 线程并发写 `eod_sync_state.json` 加锁并原子替换，避免丢失更新/损坏 JSON
- 测试不再污染真实 `storage/astock/eod_sync_state.json`（新增 `ASTOCK_EOD_STATE_PATH` 隔离；曾因写入未来日期导致次日自动同步被误判"已触发"而跳过）
- 数据健康日历判断修正：仅当数据日期超过日历最后一天才判日历过期（数据未追平今天属正常态）

## [2.2] - 2026-08-10

### 新增
- **收盘后自动更新行情数据**（无需手动点击）：
  - 服务启动时后台检查数据新鲜度（raw lag），工作日到达 `ASTOCK_EOD_SYNC_TIME`（默认 18:30）后定时检查，发现滞后 ≥ `ASTOCK_EOD_SYNC_MIN_LAG_DAYS`（默认 1）个交易日自动触发 Tushare 全链增量同步（raw→factor→reconcile）
  - 调度优化：未到设定时间不空转（直接睡到 18:30 到点才检查）；数据晚出时以 `ASTOCK_EOD_SYNC_POLL_SECONDS`（默认 30 分钟）重试；每自然日最多触发一次；周末睡到周一
  - 触发记录持久化到 `storage/astock/eod_sync_state.json`；新增 `/api/v1/eod-sync/status` 接口与数据仓库页「🤖 收盘后自动更新」状态卡（开关、定时时间、上次自动同步时间、数据状态）
  - 全部可配置：`ASTOCK_EOD_SYNC_ENABLED / _STARTUP / _TIME / _MIN_LAG_DAYS / _POLL_SECONDS`（见 `.env.example`），默认开启
- **卦象导出修复与提速**：
  - 修复全市场导出后台任务卡死在 `queued` 的问题：`_bq_start_export_job` 启动工作线程时漏传 `ctx`，线程启动即抛 TypeError 崩溃，job 永不进入 running（前端永远显示「已排队」）；补回归测试
  - 日柱表（桌面 28MB xlsx）解析结果持久化到 `storage/astock/rizhu_cache.json`，冷解析 20s+ 降至毫秒级（进程重启也不再重读）
  - `BaguaPlaneSession` 构建走只读路径（`deep_copy=False`，跳过 13.8 万条 symbol 记录的 deepcopy）
  - 新增诊断接口 `/api/v1/bagua/export/jobs`（列出所有导出/同卦任务状态与进度）
  - 卦象导出调整：月卦默认取查询月份的上一个月（8月查询导出7月月卦，避免未收官月卦）；周卦维持查询周；导出表列序改为先周卦后月卦，表头标注周/月（如 周卦(2026-W33) / 月卦(2026-07)）
  - 全市场导出升级：A股与全量ETF（通达信本地目录枚举）合并为同一 Excel 的两个 sheet（stock-all / etf-all）；导出表格的卦象组合与爻辞列去除卦符字符（如 ䷉履卦 → 履卦），减小表格体积
- **页面刷新性能优化**（F5 长时间加载问题）：
  - `/api/v1/market-data/status` 冷扫描从约 13 秒降至约 0.5 秒：新增 30s 响应缓存 + blob 目录统计独立 300s 缓存（blob 目录约 13.8 万个文件，不再每次全量 stat）；`load_manifest` 新增 `deep_copy=False` 只读路径（跳过对 13.8 万条 symbol 记录的 deepcopy），`market_data_status` 与 `resolve_active_tushare_product_pair` 只读调用复用
  - `/api/v1/version` git 构建信息缓存 TTL 从 5s 提至 300s（消除 Windows 上每次刷新触发 `git status` 的 ~0.6s 阻塞）
- **同卦 / 同日柱股票检索**：查询卦象页查询单只股票后，结果下方新增「查看同卦股票」（全市场扫描主卦+动爻完全相同，384态）与「查看同日柱」（静态日柱表 code6→日柱）按钮；新增后端接口 `/api/v1/bagua/same-gua`、`/api/v1/bagua/same-rizhu`（GET/POST，支持 scope 限定股票池与 limit 截断）
  - 全市场同卦扫描耗时数分钟，`/api/v1/bagua/same-gua` POST 默认转后台任务（`/jobs/{id}` 轮询进度、`/jobs/{id}/result` 取结果），前端按钮事件改为容器委托（修复批量查询后按钮点击无响应）
  - 同卦扫描带**可视化进度条**（百分比 + 扫描 x/5217 + 成功/失败计数）；同卦/同日柱结果页与进度面板均提供「← 返回卦象查询结果」按钮，可随时回到原个股卦象界面
  - 同卦扫描任务**幂等**：同参数任务已在排队/运行时不重复创建（前端记住活跃任务直接复用轮询；后端 `/api/v1/bagua/same-gua` POST 幂等兜底，刷新页面后重复提交也返回在跑任务）

## [2.1] - 2026-08-08

### 新增
- **Tushare-only 正式产品链**：新增 `data/tushare_product.py` 产品协调器，构建 raw → factor → L2（composite_none）→ L1（composite_tushare_factor_qfq）的原子产品链
  - 正式 L1/L2 由 `resolve_active_tushare_product_pair` 原子解析，`validate_tushare_product_pair` 强制校验 lineage
  - lineage 校验 fail-closed：L1 raw/factor parent、L2 base/supplement parent 必须存在、ready、来源与 role 正确，缺失或畸形即拒绝发布
  - 默认执行面从 local_vendor/TDX 切换为正式 L2；`tdx_front` 价格面停用（返回明确 400）
- **因子增量同步优化**（`sync_market_data.py`）：
  - 按 `trade_date` 批量拉取全市场复权因子（约 6000 次 API 调用 → 约 40 次，15 分钟 → 1 分钟）
  - 增量窗口与父数据集合并（窗口值优先）、空窗口保留父 blob（`no_new_rows_parent_retained`）
  - freshness 逐股票覆盖门禁（阈值 0.95，含 3 天因子侧容差与停牌/退市豁免），不信任 manifest provenance
  - 自动 universe 生成（full-market 双条件门禁 + 来源 dataset ID/时间元数据）
  - `--keep-raw-batches N` 自动清理旧批次快照；增量固定写入 `latest/` 目录
- **失败语义与可观测性**：
  - CLI 业务退出码：0=成功 / 1=失败 / 2=warning-partial，UI 任务中心同步适配
  - raw 非 success 立即停止（不执行 factor/reconcile）；factor 非 ready 不执行 reconcile
  - 同步日志持久化 freshness 指标（ratio/stale 样例/p50/p10/gate reason）
  - dashboard L1/L2 状态卡与 active pair 原子一致；factor tile 展示最新候选（含 freshness-blocked partial）
  - data-health 报告逐股票因子新鲜度与历史完整度

### 修复
- Tushare 因子全量同步被限速拖慢、且每次全量重建历史的问题（改为窗口增量 + 批量拉取）
- 空 trade_date probe 导致全窗口空仍发布 ready 的问题（空 probe 回溯 7 天，仍无数据回退逐股）
- 小池/孤儿窗口（16 行截断）被选为 factor baseline 或 universe 来源的问题
- 旧 ready factor 绕过 freshness 门禁、残缺 L1 进入正式产品的问题（reconcile/derive 均加发布前门禁）
- 指数/ETF 卦象查询在正式产品对存在时丢失仓库数据路径的问题
- 幂等 derive 返回全零统计误导运维的问题
- 长假期后 reconcile freshness 预检查误阻塞产品发布的问题
- local_vendor 同步成功后 checkpoint 未清理导致下次运行失败的问题

### 优化
- 卦象查询 `_score` 缓存 manifest 统计（消除全市场 O(N²) 扫描）
- 跨天 resume 自动降级为 fresh 窗口（不再强制 `--fresh`）
- `fetch_adj_factor` 参数互斥校验；no_data 门槛对小 universe 设置下限（至少容忍 2 只）

## [2.0] - 2026-08-03

### 新增
- 新增对**大盘指数、ETF 指数、ETF 个股的查询卦象**支持：
  - 指数（sh000001 上证指数、sh000300 沪深300、sz399001 深证成指、sz399006 创业板指等）
    与 ETF（sh510300 沪深300ETF、sz159915 创业板ETF、sh588000 科创50ETF 等）可直接查询卦象
  - 查询指数/ETF 后可一键「查看成分股卦象」批量计算成分股
  - 指数/ETF 预设下拉（指数 9 项 + ETF 10 项），页面打开即时可用
  - Tushare 数据源新增指数/ETF 日线同步（index_daily / fund_daily）与全量/增量同步脚本
- 版本号体系：页面右上角显示版本号（V2.0），随 git 提交自动更新
- 卦象查询页新增「操作说明」面板（替代原「算法说明」），写明完整操作方法

### 修复
- 点号形式符号（如 510300.SH）被误判为股票，导致 ETF 查询失败的问题
- 多 symbol 请求下 bar 标的错乱的问题
- 指数与 ETF 增量同步共用 checkpoint 文件互相冲突的问题
- manifest 缓存返回共享可变对象、修改可能泄漏到其他调用方的问题

### 优化
- 指数/ETF 预设下拉加载提速：静态项即时渲染 + 前端缓存 + 后端 60 秒缓存
- 顶部导航精简：移除帮助/系统诊断入口，显示版本号
