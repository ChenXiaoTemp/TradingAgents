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
import time
import zipfile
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


def run_cli(
    task: Task,
    tradingagents_dir: Path,
    report_dir: Path,
    log_path: Path,
    timeout_seconds: int,
) -> None:
    env = os.environ.copy()
    env.setdefault("TRADINGAGENTS_LLM_PROVIDER", "deepseek")
    env.setdefault("TRADINGAGENTS_QUICK_THINK_LLM", "deepseek-v4-flash")
    env.setdefault("TRADINGAGENTS_DEEP_THINK_LLM", "deepseek-v4-pro")
    env.setdefault("TRADINGAGENTS_OUTPUT_LANGUAGE", "Chinese")
    env.setdefault("TRADINGAGENTS_MAX_DEBATE_ROUNDS", "1")
    env.setdefault("TRADINGAGENTS_MAX_RISK_ROUNDS", "1")
    env.setdefault("TRADINGAGENTS_LLM_MAX_RETRIES", "5")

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
    parser.add_argument("--timeout", type=int, default=7200, help="单次 CLI 超时秒数，默认 7200")
    parser.add_argument("--dry-run", action="store_true", help="只打印任务，不执行分析和上传")
    parser.add_argument("--status", action="store_true", help="显示总体进度后退出")
    parser.add_argument("--upload-only", action="store_true", help="只上传已有报告，不运行缺失分析")
    return parser.parse_args()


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

    initially_uploaded = sum(
        task_paths(task, args.output_dir)[3].is_file() for task in tasks
    )
    processed = succeeded = failed = skipped = 0
    completed = initially_uploaded
    started_at = time.monotonic()
    show_progress(completed, len(tasks), succeeded, failed, started_at)
    for task in tasks:
        report_dir, archive_path, log_path, uploaded_marker = task_paths(
            task, args.output_dir
        )

        if uploaded_marker.is_file():
            skipped += 1
            continue
        if args.max_tasks is not None and processed >= args.max_tasks:
            break
        processed += 1
        label = f"[{processed}] {task.symbol} {task.analysis_date.isoformat()}"
        try:
            trader_report = report_dir / "3_trading" / "trader.md"
            if not trader_report.is_file():
                if args.upload_only:
                    print(f"{label} 跳过：本地报告不存在")
                    skipped += 1
                    continue
                print(f"{label} 开始分析")
                run_cli(task, args.tradingagents_dir, report_dir, log_path, args.timeout)
            else:
                print(f"{label} 复用已有报告")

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
            succeeded += 1
            completed += 1
            print(f"{label} 完成，report_id={response.get('id')}")
        except Exception as exc:
            failed += 1
            print(f"{label} 失败: {exc}", file=sys.stderr)
        show_progress(completed, len(tasks), succeeded, failed, started_at)

    print(f"批处理结束：成功 {succeeded}，失败 {failed}，已完成跳过 {skipped}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
