import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from types import SimpleNamespace

from scripts import batch_tradingagents_monthly as batch


def test_pending_task_selection_round_robins_symbols_and_preserves_month_order(tmp_path):
    tasks = [
        batch.Task("AAA.SH", date(2024, 1, 31)),
        batch.Task("AAA.SH", date(2024, 2, 29)),
        batch.Task("BBB.SZ", date(2024, 1, 31)),
        batch.Task("BBB.SZ", date(2024, 2, 29)),
    ]

    selected = batch.select_pending_tasks(tasks, tmp_path, max_tasks=3)

    assert selected == [tasks[0], tasks[2], tasks[1]]
    grouped = batch.group_tasks_by_symbol(selected)
    assert grouped == {
        "AAA.SH": [tasks[0], tasks[1]],
        "BBB.SZ": [tasks[2]],
    }


def test_pending_task_selection_ignores_uploaded_marker(tmp_path):
    uploaded = batch.Task("AAA.SH", date(2024, 1, 31))
    pending = batch.Task("BBB.SZ", date(2024, 1, 31))
    marker = batch.task_paths(uploaded, tmp_path)[3]
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")

    assert batch.select_pending_tasks([uploaded, pending], tmp_path, None) == [pending]


def test_child_environment_isolates_mutable_state_per_symbol(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_LLM_PROVIDER", "custom-provider")
    monkeypatch.setenv("TRADINGAGENTS_CACHE_DIR", "/shared/cache")
    state_dir = tmp_path / "state" / "AAA.SH"

    env = batch.child_environment(state_dir)

    assert env["TRADINGAGENTS_LLM_PROVIDER"] == "custom-provider"
    assert env["TRADINGAGENTS_MEMORY_LOG_PATH"] == str(state_dir / "memory" / "trading_memory.md")
    assert env["TRADINGAGENTS_CACHE_DIR"] == str(state_dir / "cache")
    assert env["TRADINGAGENTS_RESULTS_DIR"] == str(state_dir / "results")


def test_symbol_groups_run_concurrently_but_each_symbol_stays_ordered(monkeypatch):
    tasks = [
        batch.Task("AAA.SH", date(2024, 1, 31)),
        batch.Task("AAA.SH", date(2024, 2, 29)),
        batch.Task("BBB.SZ", date(2024, 1, 31)),
        batch.Task("BBB.SZ", date(2024, 2, 29)),
    ]
    groups = batch.group_tasks_by_symbol(tasks)
    sequence = {task: index for index, task in enumerate(tasks, start=1)}
    first_tasks_meet = threading.Barrier(2)
    calls: dict[str, list[date]] = {"AAA.SH": [], "BBB.SZ": []}

    def fake_process_task(task, *_args):
        calls[task.symbol].append(task.analysis_date)
        if len(calls[task.symbol]) == 1:
            first_tasks_meet.wait(timeout=2)
        return "succeeded"

    monkeypatch.setattr(batch, "process_task", fake_process_task)
    progress = batch.BatchProgress(total=4, completed=0, started_at=0)
    stop_event = threading.Event()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                batch.process_symbol_tasks,
                symbol_tasks,
                sequence,
                len(tasks),
                SimpleNamespace(),
                progress,
                stop_event,
            )
            for symbol_tasks in groups.values()
        ]
        for future in futures:
            future.result()

    assert calls == {
        "AAA.SH": [date(2024, 1, 31), date(2024, 2, 29)],
        "BBB.SZ": [date(2024, 1, 31), date(2024, 2, 29)],
    }
    assert progress.succeeded == 4


def test_state_directory_is_stable_and_scoped_to_symbol(tmp_path):
    assert batch.state_dir_for("688981.SH", tmp_path) == tmp_path / "state" / "688981.SH"
    assert batch.state_dir_for("../unsafe", tmp_path) == tmp_path / "state" / ".._UNSAFE"
