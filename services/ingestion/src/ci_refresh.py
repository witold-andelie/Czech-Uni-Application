"""One bounded scheduler tick for GitHub Actions; no unreviewed publication."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from engine.runtime import require_http_fetcher, write_runtime_report
from schedule import ScheduleManager, VOLATILE_TASKS, parse_iso
from storage.postgres import load_database_env, require_database, store_from_env

ROOT = Path(__file__).resolve().parents[3]
# Seconds between a task's graceful budget and its hard timeout.
GRACE_SECONDS = 180
# A task is not started with less time than it needs to do anything useful:
# a shard started with 52 s left was killed and recorded as failed (2026-10-05).
MIN_START_SECONDS = {"shard_refresh": 300, "job_discovery": 180, "job_recheck": 180}
DEFAULT_MIN_START_SECONDS = 60
# Hard timeouts per task. Discovery reads ~60 registered sources and a shard
# reads a fifth of the schools; at 900 s each was cut off or never reached
# (2026-10-06). Both stop between sources on their own graceful budget.
TASK_TIMEOUT_SECONDS = {"job_discovery": 1800, "shard_refresh": 1200}
# Discovery's slowest sources (EURAXESS pages 60 result pages with their
# notices, AV ČR ~250 s) need more than the default grace: EURAXESS started
# 17 s before the graceful budget ended and the task was killed (2026-10-06).
TASK_GRACE_SECONDS = {"job_discovery": 420}
# Due work first: job closures, then new vacancies, then the rest in order of
# their last attempt (the site's core is the vacancy list; owner, 2026-09-27).
FIRST_TASKS = ("job_recheck", "job_discovery")
FLAGS = {
    "job_recheck": "--recheck-jobs",
    "job_discovery": "--discover-jobs",
    "programme_availability": "--refresh-programme-availability",
    "czu_programme_availability": "--refresh-czu-programmes",
    "czu_czech_programme_availability": "--refresh-czu-czech-programmes",
    "czu_doctoral_programme_availability": "--refresh-czu-doctoral-programmes",
    "programme_link_resolution": "--resolve-programme-links",
}


def _emit(message: str, log: Callable[[str], None] | None = None) -> None:
    if log is None:
        print(message, flush=True)
        return
    log(message)


def task_command(task: dict) -> list[str]:
    command = [sys.executable, "-u", str(ROOT / "services/ingestion/src/worker.py")]
    if task["type"] == "shard_refresh":
        shard = int(task["shardIndex"])
        if shard not in range(5):
            raise ValueError("Invalid shard")
        return command + ["--once", "--shard", str(shard)]
    return command + [FLAGS[task["type"]]]


def tick_budget_seconds(default: int = 2100) -> int:
    value = os.environ.get("CI_REFRESH_BUDGET_SECONDS", "").strip()
    return int(value) if value.isdigit() and int(value) > 0 else default


def run_tick(manager=None, *, budget=None, task_timeout=900,
             run=subprocess.run, clock=time.monotonic, output=None, log=None) -> dict:
    manager = manager or ScheduleManager()
    budget = tick_budget_seconds() if budget is None else budget
    output = output or ROOT / "work/runs/ci-refresh-summary.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    tasks = manager.get_pending_tasks()
    # Tasks another workflow owns (programme-links.yml resolves programme
    # pages in parallel shards; the shared tick never had the time for it).
    skip = {item.strip() for item in os.environ.get("CI_REFRESH_SKIP_TASKS", "").split(",") if item.strip()}
    tasks = [task for task in tasks if task.get("type") not in skip]
    # An operator can run a daily task now instead of at its next due time
    # (refresh.yml input force_tasks), e.g. to read newly registered sources.
    force = [item.strip() for item in os.environ.get("CI_REFRESH_FORCE_TASKS", "").split(",") if item.strip()]
    for kind in force:
        if kind not in VOLATILE_TASKS or kind in skip:
            continue
        queued = [task for task in tasks if task.get("type") == kind]
        for task in queued:
            task["priority"] = "forced"
        if not queued:
            tasks.append({"type": kind, "priority": "forced", "reason": "forced by the operator"})
    # Status checks get first use of the bounded runner; the existing queue
    # determines the other tasks, including today's ordinary daily shard.
    state = manager.load_state()
    def task_order(task):
        info = (state["shards"].get(str(task["shardIndex"]), {}) if task["type"] == "shard_refresh"
                else state.get(VOLATILE_TASKS[task["type"]]["stateKey"], {}))
        first = FIRST_TASKS.index(task["type"]) if task["type"] in FIRST_TASKS else len(FIRST_TASKS)
        return (first, info.get("lastAttemptAt") or "")
    tasks.sort(key=task_order)
    # A retry of a task that failed outright (a timeout, a crash) goes after
    # the day's due work: one failure must not crowd out the rest (owner,
    # 2026-10-04). Individual source failures are not retried at all.
    tasks.sort(key=lambda task: task.get("priority") == "retry")
    # A forced task is what the operator asked for now: it runs first, before
    # the tick's budget goes to rechecks and overdue shards (2026-10-04: the
    # forced discovery was deferred behind them).
    tasks.sort(key=lambda task: task.get("priority") != "forced")
    _emit(
        "ci_refresh: "
        + json.dumps(
            {"pending": [{"type": item.get("type"), "shardIndex": item.get("shardIndex")} for item in tasks]},
            ensure_ascii=False,
        ),
        log,
    )
    deadline = clock() + budget
    report = {"tasks": [], "deferred": [], "failed": False}
    worker_env = os.environ.copy()
    worker_env["PYTHONUNBUFFERED"] = "1"
    worker_env.setdefault("PLAYWRIGHT_LAUNCH_TIMEOUT", "30000")
    for task in tasks:
        remaining = int(deadline - clock())
        if remaining < MIN_START_SECONDS.get(task["type"], DEFAULT_MIN_START_SECONDS):
            report["deferred"].append(task)
            _emit(f"ci_refresh: defer {task.get('type')} remaining_s={remaining}", log)
            continue
        kind = task["type"]
        timeout = min(TASK_TIMEOUT_SECONDS.get(kind, task_timeout), remaining)
        error = None
        forced = task.get("priority") == "forced" and kind in VOLATILE_TASKS
        prior = manager.load_state()[VOLATILE_TASKS[kind]["stateKey"]] if forced else {}
        basis = parse_iso(prior.get("dueBasisAt")) or parse_iso(prior.get("lastSuccessAt"))
        _emit(f"ci_refresh: start {kind} timeout_s={timeout}", log)
        started = clock()
        try:
            # Leave room for the source already in flight to finish, so a task
            # that can stop between sources returns before the hard kill.
            grace = TASK_GRACE_SECONDS.get(kind, GRACE_SECONDS)
            task_env = {**worker_env, "WORKER_TASK_BUDGET_SECONDS": str(max(timeout - grace, 30))}
            result = run(
                task_command(task),
                cwd=ROOT,
                timeout=timeout,
                check=False,
                env=task_env,
            )
            if result.returncode:
                error = f"Worker exited with status {result.returncode}"
        except (subprocess.TimeoutExpired, OSError) as exc:
            error = str(exc)
        if error:
            if kind == "shard_refresh":
                manager.record_shard_failure(task["shardIndex"], error)
            else:
                manager.record_volatile_failure(kind, error)
        state = manager.load_state()
        info = (state["shards"][str(task["shardIndex"])] if kind == "shard_refresh"
                else state[VOLATILE_TASKS[kind]["stateKey"]])
        failed = bool(error) or info.get("status") != "completed"
        if forced and not failed:
            # An extra run the operator asked for keeps the daily run in place.
            manager.keep_regular_due(kind, basis)
        report["failed"] |= failed
        report["tasks"].append({"task": task, "failed": failed, "error": error or info.get("lastError")})
        _emit(
            f"ci_refresh: finish {kind} elapsed_s={int(clock() - started)} failed={failed} error={error}",
            log,
        )
        if failed:
            # The workflow step continues on error, so without an annotation a
            # task failed for weeks in green runs (directory, 2026-11 to 12).
            _emit(f"::warning title=Refresh task failed::{kind}: {error or info.get('lastError')}", log)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def tick_exit_code(report: dict) -> int:
    """A bounded tick that defers leftover work is success. Started-task failure is not.

    A mixed job recheck (for example 124/125 official pages answered) records the
    miss and still completes the hourly sweep; that does not fail the GitHub job.
    """
    return 1 if report.get("failed") else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_args()
    if args.plan:
        print(json.dumps(ScheduleManager().get_pending_tasks(), indent=2), flush=True)
    else:
        print("ci_refresh: start", flush=True)
        load_database_env()
        require_database()
        store = store_from_env()
        if store is not None:
            print(json.dumps({"supabase": store.ping()}, indent=2), flush=True)
            store.close()
        else:
            print("ci_refresh: supabase store not configured", flush=True)
        runtime = write_runtime_report(ROOT / "work" / "runs" / "scrapling-runtime.json")
        print(json.dumps({"scrapling": runtime}, indent=2), flush=True)
        require_http_fetcher(runtime)
        result = run_tick()
        print(json.dumps(result, indent=2), flush=True)
        store = store_from_env()
        if store is not None:
            from storage.retention import prune_ingest_history

            print(json.dumps({"retention": prune_ingest_history(store)}, indent=2), flush=True)
            store.close()
        sys.exit(tick_exit_code(result))
