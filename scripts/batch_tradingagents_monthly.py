#!/usr/bin/env python3
"""Run TradingAgents monthly for a stock pool and upload report ZIP files.

The TradingAgents CLI is interactive, so this runner starts the unchanged
``uv run -m cli.main`` command in a pseudo-terminal and answers only the stable
prompts needed for unattended execution. Completed reports and upload markers
make the job safe to restart.
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

DEFAULT_STOCKS_FILE = Path("/Users/bytedance/Develop/DataSets/stock_analyze/stocks.txt")
DEFAULT_TRADINGAGENTS_DIR = Path("/Users/bytedance/Develop/Investigation/TradingAgents")
DEFAULT_API_BASE = "http://10.37.2.206:3000"
DEFAULT_OUTPUT_DIR = DEFAULT_TRADINGAGENTS_DIR / "batch_reports"

STOCK_NAMES = {
    "688981.SH": "中芯国际",
    "300750.SZ": "宁德时代",
    "600519.SH": "贵州茅台",
    "600036.SH": "招商银行",
    "600900.SH": "长江电力",
    "601318.SH": "中国平安",
    "600030.SH": "中信证券",
    "600309.SH": "万华化学",
    "600887.SH": "伊利股份",
    "603259.SH": "药明康德",
    "601899.SH": "紫金矿业",
    "601138.SH": "工业富联",
    "600690.SH": "海尔智家",
    "600660.SH": "福耀玻璃",
    "002594.SZ": "比亚迪",
    "000333.SZ": "美的集团",
    "002475.SZ": "立讯精密",
    "000651.SZ": "格力电器",
    "000538.SZ": "云南白药",
    "002415.SZ": "海康威视",
    "000001.SZ": "平安银行",
    "000858.SZ": "五粮液",
    "300059.SZ": "东方财富",
    "300760.SZ": "迈瑞医疗",
    "300274.SZ": "阳光电源",
    "300418.SZ": "昆仑万维",
    "688008.SH": "澜起科技",
    "688111.SH": "金山办公",
    "688036.SH": "传音控股",
    "688256.SH": "寒武纪-U",
}

ANSI_RE = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


@dataclass(frozen=True)
class Task:
    symbol: str
    analysis_date: date


class BatchInterrupted(Exception):
    """Raised inside a worker when the batch is stopping."""


@dataclass
class BatchProgress:
    total: int
    completed: int
    started_at: float
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def write(self, message: str, *, error: bool = False) -> None:
        with self._lock:
            print(message, file=sys.stderr if error else sys.stdout)

    def record(self, status: str) -> None:
        with self._lock:
            if status == "succeeded":
                self.succeeded += 1
                self.completed += 1
            elif status == "failed":
                self.failed += 1
            elif status == "skipped":
                self.skipped += 1
            else:
                raise ValueError(f"未知任务状态: {status}")
            show_progress(
                self.completed,
                self.total,
                self.succeeded,
                self.failed,
                self.started_at,
            )


def parse_month(value: str) -> tuple[int, int]:
    try:
        parsed = datetime.strptime(value, "%Y-%m")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("月份格式应为 YYYY-MM") from exc
    return parsed.year, parsed.month


def month_dates(start: tuple[int, int], end: tuple[int, int], today: date) -> list[date]:
    year, month = start
    result: list[date] = []
    while (year, month) <= end:
        last_day = calendar.monthrange(year, month)[1]
        candidate = date(year, month, last_day)
        if year == today.year and month == today.month:
            candidate = min(candidate, today)
        if candidate <= today:
            result.append(candidate)
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return result


def load_symbols(path: Path, selected: set[str] | None) -> list[str]:
    seen: set[str] = set()
    symbols: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        symbol = raw.split("#", 1)[0].strip().upper()
        if not symbol or symbol in seen:
            continue
        if not re.fullmatch(r"[A-Z0-9.^=_-]{1,32}", symbol):
            raise ValueError(f"股票代码格式不合法: {symbol!r}")
        seen.add(symbol)
        if selected is None or symbol in selected:
            symbols.append(symbol)
    if selected:
        missing = selected.difference(seen)
        if missing:
            raise ValueError(f"指定股票不在股票池中: {', '.join(sorted(missing))}")
    return symbols


def exchange_for(symbol: str) -> str:
    suffix = symbol.rsplit(".", 1)[-1] if "." in symbol else ""
    return {"SH": "SSE", "SZ": "SZSE", "HK": "HKEX"}.get(suffix, suffix)


def clean_terminal(data: bytes) -> str:
    return ANSI_RE.sub(b"", data).decode("utf-8", errors="replace").replace("\r", "")


def terminate_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def child_environment(state_dir: Path) -> dict[str, str]:
    """Build CLI environment with process-safe state isolated per symbol."""
    env = os.environ.copy()
    env.setdefault("TRADINGAGENTS_LLM_PROVIDER", "deepseek")
    env.setdefault("TRADINGAGENTS_QUICK_THINK_LLM", "deepseek-v4-flash")
    env.setdefault("TRADINGAGENTS_DEEP_THINK_LLM", "deepseek-v4-pro")
    env.setdefault("TRADINGAGENTS_OUTPUT_LANGUAGE", "Chinese")
    env.setdefault("TRADINGAGENTS_MAX_DEBATE_ROUNDS", "1")
    env.setdefault("TRADINGAGENTS_MAX_RISK_ROUNDS", "1")
    env.setdefault("TRADINGAGENTS_LLM_MAX_RETRIES", "5")

    # These paths must not be inherited from a shared .env when workers run in
    # parallel. A symbol keeps one state directory so its monthly memory remains
    # chronological, while different symbols never share SQLite or log files.
    env["TRADINGAGENTS_MEMORY_LOG_PATH"] = str(state_dir / "memory" / "trading_memory.md")
    env["TRADINGAGENTS_CACHE_DIR"] = str(state_dir / "cache")
    env["TRADINGAGENTS_RESULTS_DIR"] = str(state_dir / "results")
    return env


def run_cli(
    task: Task,
    tradingagents_dir: Path,
    report_dir: Path,
    log_path: Path,
    timeout_seconds: int,
    state_dir: Path,
    stop_event: threading.Event,
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    env = child_environment(state_dir)

    master_fd, slave_fd = pty.openpty()
    process = subprocess.Popen(
        ["uv", "run", "-m", "cli.main", "--checkpoint"],
        cwd=tradingagents_dir,
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        start_new_session=True,
    )
    os.close(slave_fd)

    prompts = [
        ("Enter ticker symbol", f"{task.symbol}\r".encode()),
        ("Step 2: Analysis Date", f"{task.analysis_date.isoformat()}\r".encode()),
        ("Select Your [Analysts Team]", b"a\r"),
        ("Save report?", b"Y\r"),
        ("Save path (press Enter for default)", f"{report_dir}\r".encode()),
        ("Display full report on screen?", b"N\r"),
    ]
    prompt_index = 0
    searchable = ""
    started_at = time.monotonic()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with log_path.open("w", encoding="utf-8") as log:
            while True:
                if stop_event.is_set():
                    raise BatchInterrupted("批处理收到停止信号")
                if time.monotonic() - started_at > timeout_seconds:
                    raise TimeoutError(f"CLI 超过 {timeout_seconds} 秒仍未完成")
                ready, _, _ = select.select([master_fd], [], [], 1.0)
                if ready:
                    try:
                        chunk = os.read(master_fd, 65536)
                    except OSError:
                        chunk = b""
                    if chunk:
                        text = clean_terminal(chunk)
                        log.write(text)
                        log.flush()
                        searchable = (searchable + text)[-12000:]
                        if prompt_index < len(prompts):
                            marker, answer = prompts[prompt_index]
                            if marker in searchable:
                                time.sleep(0.35)
                                os.write(master_fd, answer)
                                prompt_index += 1
                                searchable = ""
                return_code = process.poll()
                if return_code is not None:
                    if return_code != 0:
                        raise RuntimeError(f"TradingAgents CLI 退出码为 {return_code}")
                    break
    finally:
        os.close(master_fd)
        terminate_process(process)

    trader_report = report_dir / "3_trading" / "trader.md"
    if not trader_report.is_file() or trader_report.stat().st_size == 0:
        raise RuntimeError(f"CLI 已结束，但缺少有效交易报告: {trader_report}")


def make_archive(report_dir: Path, archive_path: Path) -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive_path.with_suffix(".zip.tmp")
    if temporary.exists():
        temporary.unlink()
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(report_dir.rglob("*")):
            if path.is_file() and path.name != ".uploaded.json":
                archive.write(path, Path(report_dir.name) / path.relative_to(report_dir))
    temporary.replace(archive_path)


def upload_report(task: Task, archive_path: Path, api_base: str, ingest_key: str | None) -> dict:
    symbol = task.symbol
    command = [
        "curl",
        "--fail-with-body",
        "--silent",
        "--show-error",
        "--request",
        "POST",
        f"{api_base.rstrip('/')}/api/stock-analyses/ingest/archive",
        "--form",
        f"archive=@{archive_path};type=application/zip",
        "--form",
        f"symbol={symbol}",
        "--form",
        f"name={STOCK_NAMES.get(symbol, symbol)}",
        "--form",
        f"exchange={exchange_for(symbol)}",
        "--form",
        "asset_type=stock",
        "--form",
        f"analysis_date={task.analysis_date.isoformat()}",
        "--form",
        "source_label=TradingAgents Batch",
    ]
    if ingest_key:
        command.extend(["--header", f"X-Ingest-Key: {ingest_key}"])
    completed = subprocess.run(command, check=True, capture_output=True, text=True)
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"导入接口返回的不是 JSON: {completed.stdout[:500]}") from exc


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "计算中"
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}小时{minutes:02d}分"
    if minutes:
        return f"{minutes}分{secs:02d}秒"
    return f"{secs}秒"


def task_paths(task: Task, output_dir: Path) -> tuple[Path, Path, Path, Path]:
    compact_date = task.analysis_date.strftime("%Y%m%d")
    report_dir = output_dir / "reports" / f"{task.symbol}_{compact_date}_batch"
    archive_path = output_dir / "archives" / f"{task.symbol}_{compact_date}_batch.zip"
    log_path = output_dir / "logs" / f"{task.symbol}_{compact_date}.log"
    uploaded_marker = report_dir / ".uploaded.json"
    return report_dir, archive_path, log_path, uploaded_marker


def state_dir_for(symbol: str, output_dir: Path) -> Path:
    safe_symbol = re.sub(r"[^A-Z0-9.^=_-]", "_", symbol.upper())
    return output_dir / "state" / safe_symbol


def select_pending_tasks(tasks: list[Task], output_dir: Path, max_tasks: int | None) -> list[Task]:
    """Select unfinished work round-robin so small batches can use all workers."""
    queues: dict[str, deque[Task]] = defaultdict(deque)
    for task in tasks:
        if not task_paths(task, output_dir)[3].is_file():
            queues[task.symbol].append(task)

    selected: list[Task] = []
    while queues and (max_tasks is None or len(selected) < max_tasks):
        for symbol in list(queues):
            selected.append(queues[symbol].popleft())
            if not queues[symbol]:
                del queues[symbol]
            if max_tasks is not None and len(selected) >= max_tasks:
                break
    return selected


def group_tasks_by_symbol(tasks: list[Task]) -> dict[str, list[Task]]:
    groups: dict[str, list[Task]] = defaultdict(list)
    for task in tasks:
        groups[task.symbol].append(task)
    return dict(groups)


def show_status(tasks: list[Task], output_dir: Path) -> None:
    uploaded = local_only = 0
    for task in tasks:
        report_dir, _, _, marker = task_paths(task, output_dir)
        if marker.is_file():
            uploaded += 1
        elif (report_dir / "3_trading" / "trader.md").is_file():
            local_only += 1
    total = len(tasks)
    pending = total - uploaded - local_only
    percentage = uploaded / total * 100 if total else 100.0
    print(f"总体进度: {uploaded}/{total} ({percentage:.2f}%)")
    print(f"已上传: {uploaded}，已生成待上传: {local_only}，待分析: {pending}")


def show_progress(
    completed: int,
    total: int,
    succeeded: int,
    failed: int,
    started_at: float,
) -> None:
    elapsed = time.monotonic() - started_at
    percentage = completed / total * 100 if total else 100.0
    average = elapsed / succeeded if succeeded else None
    eta = average * (total - completed) if average is not None else None
    print(
        f"总体进度: {completed}/{total} ({percentage:.2f}%) | "
        f"本次成功: {succeeded} | 本次失败: {failed} | "
        f"耗时: {format_duration(elapsed)} | ETA: {format_duration(eta)}"
    )


def parse_args() -> argparse.Namespace:
    today = date.today()
    parser = argparse.ArgumentParser(description="逐股票、逐月运行 TradingAgents 并上传报告")
    parser.add_argument("--stocks-file", type=Path, default=DEFAULT_STOCKS_FILE)
    parser.add_argument("--tradingagents-dir", type=Path, default=DEFAULT_TRADINGAGENTS_DIR)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--api-base", default=DEFAULT_API_BASE)
    parser.add_argument("--ingest-key", default=os.getenv("INGEST_API_KEY"))
    parser.add_argument("--start-month", type=parse_month, default=parse_month("2023-01"))
    parser.add_argument(
        "--end-month",
        type=parse_month,
        default=(today.year, today.month),
        help="默认到当前月份，格式 YYYY-MM",
    )
    parser.add_argument(
        "--symbols",
        help="只处理指定股票，逗号分隔；默认处理股票池全部股票",
    )
    parser.add_argument("--max-tasks", type=int, help="最多处理多少个未完成任务，便于小批验证")
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="并发股票数；同一股票的月份仍串行，默认 1",
    )
    parser.add_argument("--timeout", type=int, default=7200, help="单次 CLI 超时秒数，默认 7200")
    parser.add_argument("--dry-run", action="store_true", help="只打印任务，不执行分析和上传")
    parser.add_argument("--status", action="store_true", help="显示总体进度后退出")
    parser.add_argument("--upload-only", action="store_true", help="只上传已有报告，不运行缺失分析")
    return parser.parse_args()


def process_task(
    task: Task,
    sequence: int,
    selected_total: int,
    args: argparse.Namespace,
    progress: BatchProgress,
    stop_event: threading.Event,
) -> str:
    report_dir, archive_path, log_path, uploaded_marker = task_paths(task, args.output_dir)
    label = f"[{sequence}/{selected_total}] {task.symbol} {task.analysis_date.isoformat()}"

    if stop_event.is_set():
        raise BatchInterrupted("批处理收到停止信号")
    if uploaded_marker.is_file():
        progress.write(f"{label} 跳过：已上传")
        return "skipped"

    try:
        trader_report = report_dir / "3_trading" / "trader.md"
        if not trader_report.is_file():
            if args.upload_only:
                progress.write(f"{label} 跳过：本地报告不存在")
                return "skipped"
            progress.write(f"{label} 开始分析")
            run_cli(
                task,
                args.tradingagents_dir,
                report_dir,
                log_path,
                args.timeout,
                state_dir_for(task.symbol, args.output_dir),
                stop_event,
            )
        else:
            progress.write(f"{label} 复用已有报告")

        if stop_event.is_set():
            raise BatchInterrupted("批处理收到停止信号")
        make_archive(report_dir, archive_path)
        response = upload_report(task, archive_path, args.api_base, args.ingest_key)
        uploaded_marker.write_text(
            json.dumps(
                {
                    "uploaded_at": datetime.now().astimezone().isoformat(),
                    "api_base": args.api_base,
                    "response": response,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        progress.write(f"{label} 完成，report_id={response.get('id')}")
        return "succeeded"
    except BatchInterrupted:
        raise
    except Exception as exc:
        progress.write(f"{label} 失败: {exc}", error=True)
        return "failed"


def process_symbol_tasks(
    tasks: list[Task],
    sequence_by_task: dict[Task, int],
    selected_total: int,
    args: argparse.Namespace,
    progress: BatchProgress,
    stop_event: threading.Event,
) -> None:
    """Process one symbol chronologically within a single worker."""
    for task in tasks:
        if stop_event.is_set():
            return
        status = process_task(
            task,
            sequence_by_task[task],
            selected_total,
            args,
            progress,
            stop_event,
        )
        progress.record(status)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)
    args = parse_args()
    if args.start_month > args.end_month:
        raise ValueError("start-month 不能晚于 end-month")
    if args.max_tasks is not None and args.max_tasks <= 0:
        raise ValueError("max-tasks 必须大于 0")
    if args.workers <= 0:
        raise ValueError("workers 必须大于 0")
    if shutil.which("uv") is None:
        raise RuntimeError("未找到 uv 命令")
    if shutil.which("curl") is None:
        raise RuntimeError("未找到 curl 命令")
    if not (args.tradingagents_dir / "cli" / "main.py").is_file():
        raise FileNotFoundError(f"TradingAgents 目录无效: {args.tradingagents_dir}")

    selected = None
    if args.symbols:
        selected = {item.strip().upper() for item in args.symbols.split(",") if item.strip()}
    symbols = load_symbols(args.stocks_file, selected)
    dates = month_dates(args.start_month, args.end_month, date.today())
    tasks = [Task(symbol, analysis_date) for symbol in symbols for analysis_date in dates]

    print(f"股票数: {len(symbols)}，月份数: {len(dates)}，总任务数: {len(tasks)}")
    print(f"报告目录: {args.output_dir}")
    if args.status:
        show_status(tasks, args.output_dir)
        return 0
    if args.dry_run:
        for task in tasks:
            print(task.symbol, task.analysis_date.isoformat())
        return 0

    initially_uploaded = sum(task_paths(task, args.output_dir)[3].is_file() for task in tasks)
    pending = select_pending_tasks(tasks, args.output_dir, args.max_tasks)
    progress = BatchProgress(len(tasks), initially_uploaded, time.monotonic())
    show_progress(
        progress.completed,
        progress.total,
        progress.succeeded,
        progress.failed,
        progress.started_at,
    )
    if not pending:
        print("没有待处理任务")
        return 0

    groups = group_tasks_by_symbol(pending)
    effective_workers = min(args.workers, len(groups))
    print(f"本次任务数: {len(pending)}，股票组数: {len(groups)}，并发 worker: {effective_workers}")
    sequence_by_task = {task: index for index, task in enumerate(pending, start=1)}
    stop_event = threading.Event()
    executor = ThreadPoolExecutor(
        max_workers=effective_workers,
        thread_name_prefix="tradingagents-batch",
    )
    futures = [
        executor.submit(
            process_symbol_tasks,
            symbol_tasks,
            sequence_by_task,
            len(pending),
            args,
            progress,
            stop_event,
        )
        for symbol_tasks in groups.values()
    ]
    interrupted = False
    try:
        for future in as_completed(futures):
            future.result()
    except KeyboardInterrupt:
        interrupted = True
        stop_event.set()
        progress.write("收到中断信号，正在停止运行中的 CLI...", error=True)
        for future in futures:
            future.cancel()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    if interrupted:
        progress.write(
            f"批处理已中断：成功 {progress.succeeded}，失败 {progress.failed}，"
            f"跳过 {progress.skipped}",
            error=True,
        )
        return 130
    print(f"批处理结束：成功 {progress.succeeded}，失败 {progress.failed}，跳过 {progress.skipped}")
    return 1 if progress.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
