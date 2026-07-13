# TradingAgents scripts 交接说明

本文件适用于 `scripts/` 目录。后续会话在修改这里的脚本前，应先阅读本文件，并保留仓库中与当前任务无关的用户改动。

## 当前任务目标

`batch_tradingagents_monthly.py` 用于读取股票池，从 2023 年 1 月起为每只股票按月运行一次 TradingAgents，将生成的完整分区报告压缩成 ZIP，再上传到 FinanceNews 的个股分析服务。

默认配置：

- 股票池：`/Users/bytedance/Develop/DataSets/stock_analyze/stocks.txt`
- TradingAgents 根目录：`/Users/bytedance/Develop/Investigation/TradingAgents`
- 报告输出目录：`/Users/bytedance/Develop/Investigation/TradingAgents/batch_reports`
- 上传服务：`http://10.37.2.206:3000`
- 开始月份：`2023-01`
- 结束月份：运行时的当前月份
- 当前月份的分析日期使用当天；历史月份使用该月最后一个自然日

截至 2026-07-13，股票池原始文件有重复代码，去重后为 30 只股票；2023-01 至 2026-07 共 43 个月、1290 个任务。最近一次检查时，本地上传标记显示已完成 1/1290。这个数字会随跑批推进而变化，必须使用 `--status` 重新查询。

## 已实现功能

### 股票池和任务生成

- 每行读取一个股票代码。
- 忽略空行、`#` 后的注释和重复代码，保留首次出现顺序。
- 校验股票代码字符格式。
- `--symbols` 可只处理股票池中的指定代码。
- `--start-month`、`--end-month` 控制月份范围。
- `--dry-run` 只打印任务，不运行分析或上传。

### TradingAgents CLI 自动化

现有 `cli.main` 没有 `--ticker`、`--analysis-date`、`--save-path`、`--non-interactive` 等正式参数。脚本没有修改 CLI，而是使用 Python `pty` 启动原始命令：

```bash
uv run -m cli.main --checkpoint
```

脚本按提示文本自动回答：

1. 股票代码。
2. 分析日期。
3. 分析师全选，向 checkbox 发送 `a` 和回车。
4. 选择保存报告。
5. 输入确定性的报告目录。
6. 不在终端展示完整报告。

通过环境变量跳过其余选择，且只在外部环境没有设置时才使用这些默认值：

```text
TRADINGAGENTS_LLM_PROVIDER=deepseek
TRADINGAGENTS_QUICK_THINK_LLM=deepseek-v4-flash
TRADINGAGENTS_DEEP_THINK_LLM=deepseek-v4-pro
TRADINGAGENTS_OUTPUT_LANGUAGE=Chinese
TRADINGAGENTS_MAX_DEBATE_ROUNDS=1
TRADINGAGENTS_MAX_RISK_ROUNDS=1
TRADINGAGENTS_LLM_MAX_RETRIES=5
```

TradingAgents 根目录的 `.env` 必须提供有效的模型密钥和数据源配置。当前环境使用 `DEEPSEEK_API_KEY`、`TUSHARE_TOKEN` 以及相应的 `TRADINGAGENTS_*_VENDOR` 配置。不要把任何密钥写入脚本、日志或本文件。

每个 CLI 子进程默认最多运行 7200 秒，可用 `--timeout` 修改。超时或退出异常时会终止整个子进程组。每次 CLI 的终端输出写入单任务日志。

### 报告验证、压缩和上传

CLI 正常结束后，脚本要求以下文件存在且非空，否则任务判定失败：

```text
3_trading/trader.md
```

输出目录结构：

```text
batch_reports/
  reports/<SYMBOL>_<YYYYMMDD>_batch/
  archives/<SYMBOL>_<YYYYMMDD>_batch.zip
  logs/<SYMBOL>_<YYYYMMDD>.log
  state/<SYMBOL>/
    memory/trading_memory.md
    cache/
    results/
```

### 并发执行和状态隔离

`--workers N` 控制并发股票数，默认值为 `1`，因此不传参数时保持原有串行行为。并发遵守以下约束：

- 不同股票可以并发。
- 同一股票的月份始终按时间顺序串行，保证历史记忆的时间顺序。
- 每只股票使用独立的 `state/<SYMBOL>/`，隔离 memory log、checkpoint SQLite、数据缓存和内部 results，避免不同 CLI 子进程并发写同一个文件。
- 单任务报告、ZIP 和日志本来就包含股票和日期，继续保持相互独立。
- 实际 worker 数不会超过本次待处理的股票组数。

`--max-tasks` 会从不同股票轮询选取各自最早的待处理月份，既维持单股月份顺序，也允许小批测试覆盖并发调度。并发会同时消耗模型和数据接口配额，正式运行应从 `--workers 2` 开始，根据限流情况逐步调整。

ZIP 保留报告根目录，并排除 `.uploaded.json`。上传接口为：

```text
POST /api/stock-analyses/ingest/archive
```

multipart 字段包括：

- `archive`
- `symbol`
- `name`
- `exchange`
- `asset_type=stock`
- `analysis_date`
- `source_label=TradingAgents Batch`

内置 `STOCK_NAMES` 覆盖当前股票池的 30 个名称；未知代码退化为代码本身。交易所后缀映射为 `.SH -> SSE`、`.SZ -> SZSE`、`.HK -> HKEX`。

若环境变量 `INGEST_API_KEY` 或参数 `--ingest-key` 有值，上传时携带 `X-Ingest-Key`。当前部署环境最近一次测试未启用该密钥，但代码必须继续兼容启用密钥的环境。

### 断点续跑和进度

上传成功后，在报告目录写入 `.uploaded.json`，记录上传时间、服务地址和接口响应。重新运行时：

- 存在 `.uploaded.json`：跳过整个任务。
- 已存在 `3_trading/trader.md` 但没有上传标记：复用本地报告，重新压缩上传。
- 本地报告不存在：重新运行 CLI。
- 分析或上传失败：记录失败并继续下一个任务；下次运行会重试。

FinanceNews 的上传接口具有 upsert 行为，因此重复上传同一股票、分析日期和标题是可恢复的。

`--status` 根据本地报告和上传标记显示：已上传、已生成待上传、待分析。它不访问远端数据库，因此不能发现远端数据被手工删除或本地标记与远端不一致的情况。

正式运行每完成一个任务会输出：总体完成数、百分比、本次成功/失败数、累计耗时和 ETA。ETA 仅基于当前进程成功任务的平均耗时，初期误差会很大。stdout/stderr 已设置为行缓冲，使用 `nohup` 重定向时也应及时写日志。

## 常用命令

在仓库根目录执行：

```bash
cd /Users/bytedance/Develop/Investigation/TradingAgents
```

查看总体进度：

```bash
uv run python scripts/batch_tradingagents_monthly.py --status
```

查看完整任务：

```bash
uv run python scripts/batch_tradingagents_monthly.py --dry-run
```

低成本单任务验证：

```bash
uv run python scripts/batch_tradingagents_monthly.py \
  --symbols 688981.SH \
  --start-month 2023-01 \
  --end-month 2023-01 \
  --max-tasks 1
```

全量运行：

```bash
uv run python scripts/batch_tradingagents_monthly.py
```

使用 4 个 worker 并发运行：

```bash
uv run python scripts/batch_tradingagents_monthly.py --workers 4
```

并发小批验证（从不同股票各取最早任务）：

```bash
uv run python scripts/batch_tradingagents_monthly.py \
  --symbols 688981.SH,300750.SZ \
  --start-month 2023-01 \
  --end-month 2023-01 \
  --max-tasks 2 \
  --workers 2
```

后台运行：

```bash
nohup uv run python scripts/batch_tradingagents_monthly.py \
  > batch_tradingagents.log 2>&1 &
```

只上传已有报告：

```bash
uv run python scripts/batch_tradingagents_monthly.py --upload-only
```

## 当前验证状态

已完成：

- Python 语法检查。
- Ruff 检查。
- 股票池解析和重复代码去重。
- 30 个股票名称映射完整性检查。
- 月度任务生成检查。
- `--help`、`--dry-run`、`--status` 检查。
- 并发任务选择、同股票分组顺序和每股票状态目录隔离的单元测试。
- ZIP 上传接口已使用独立报告手工端到端验证。

尚未完成：

- 没有在当前版本上完整执行 1290 个任务。
- PTY 自动应答仅做了结构验证，CLI 提示语发生变化时可能失效。
- 尚未使用多个真实模型调用对 `--workers > 1` 做端到端压力验证。
- `--status` 尚未与远端接口进行一致性核验。
- 没有自动重试退避、失败任务清单/重跑过滤、信号安全的当前任务状态文件或结构化汇总报表。

## 后续修改注意事项

- 优先考虑给 `cli.main` 增加正式的非交互参数，再移除脆弱的 PTY 提示匹配；在 CLI 支持前不要简单改成 stdin 管道，`questionary` 需要 TTY。
- 如果修改 CLI 提示语，必须同步检查 `run_cli()` 的 prompt markers。
- 不要仅凭 CLI 退出码认定成功，继续验证 `3_trading/trader.md`。
- 不要在上传成功前写 `.uploaded.json`。
- 保持报告目录命名包含股票代码和八位日期，服务端和人工排查都依赖这一结构。
- 提高 `--workers` 前先确认模型和数据接口限流；状态文件已按股票隔离，但外部服务配额仍然共享。
- 新增股票时应补充名称映射，或实现可靠的代码到名称查询机制。
- 测试真实跑批时先使用 `--max-tasks 1` 和单月范围，避免意外触发大量模型调用。
- 不要提交 `.env`、API key、运行日志、报告 ZIP 或 `batch_reports/` 产物。
