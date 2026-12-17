#!/usr/bin/env python3
"""一行完成 pjob 终态回调挂载、process.json 核验与 Paperclip 工单停放（in_review + 预估兜底）。

专为 Paperclip 团队中的执行代理（如 DSH-Engineer / Codex-Manager）设计，将原本需要
8–12 次 shell 试错与查阅服务端文档的收尾流程压缩为 1 次调用，大幅降低上下文与 Token 消耗。

典型用法：
    pjob-park-issue <job-id> --minutes 45 --completion-marker MESH_QA_COMPLETED
    pjob-park-issue <job-id1> <job-id2> --minutes 90 --note "方案I网格与基线并行"
    pjob-park-issue <job-id> --minutes 45 --dry-run
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence
import urllib.error
import urllib.request

import pjob_monitor

DEFAULT_API_URL = pjob_monitor.DEFAULT_API_URL
DEFAULT_DB_PATH = pjob_monitor.DEFAULT_DB_PATH
DEFAULT_MONITOR_BIN = "$HOME/.local/bin/pjob-paperclip-monitor"


def _utc_z(dt: datetime) -> str:
    """将 UTC datetime 格式化为不带微秒的 Z 结尾 ISO 字符串。"""
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _lookup_job_output(db_path: Path, job_id: str) -> Path:
    """从只读 pjob SQLite 数据库中查询作业的绝对输出目录。

    Args:
        db_path: pjob 队列数据库路径。
        job_id: pjob 短作业 ID。

    Returns:
        作业绝对输出目录 Path。
    """
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as db:
        row = db.execute("SELECT output FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise SystemExit(f"unknown job ID: {job_id}")
    return Path(row[0])


def _pid_alive(pid: int) -> bool:
    """检查给定本地 PID 是否仍在运行。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _existing_monitor_pid(output: Path) -> Optional[int]:
    """若作业已有存活的监控器进程则返回其 PID，否则返回 None。"""
    proc_path = output / "monitor" / "process.json"
    if not proc_path.is_file():
        return None
    try:
        info = json.loads(proc_path.read_text())
        pid = int(info.get("pid", 0))
    except (OSError, ValueError, TypeError):
        return None
    return pid if _pid_alive(pid) else None


def launch_paperclip_monitor(
    job_id: str,
    output: Path,
    *,
    issue_id: str,
    api_url: str,
    completion_marker: Optional[str],
    interval: float,
    max_minutes: float,
    monitor_bin: str = DEFAULT_MONITOR_BIN,
) -> Dict[str, Any]:
    """为单个 pjob 作业拉起后台 pjob-paperclip-monitor 并核验 process.json 存活。

    优先使用 `systemd-run --user` 拉起独立用户单元，确保当前 Agent 心跳退出后监控
    进程不被进程组回收；若当前环境无 systemd 用户总线则回退到 `nohup` 独立会话启动。

    Args:
        job_id: pjob 作业 ID。
        output: 作业绝对输出目录。
        issue_id: 目标 Paperclip 工单 UUID 或编号。
        api_url: Paperclip API 基地址。
        completion_marker: 可选的相对完成标记文件路径。
        interval: 轮询队列间隔秒数。
        max_minutes: 监控器最长存活分钟数。
        monitor_bin: 监控器包装器绝对路径。

    Returns:
        包含 job_id、pid、mode 与 already_running 的状态字典。
    """
    alive_pid = _existing_monitor_pid(output)
    if alive_pid is not None:
        return {"job_id": job_id, "pid": alive_pid, "already_running": True, "mode": "existing"}

    cmd: List[str] = [
        monitor_bin,
        job_id,
        "--issue",
        issue_id,
        "--api-url",
        pjob_monitor.normalize_api_url(api_url),
        "--interval",
        str(interval),
        "--max-minutes",
        str(max_minutes),
    ]
    if completion_marker:
        cmd.extend(["--completion-marker", completion_marker])

    # 注意：不要把易失效的临时 PAPERCLIP_CURL_CONFIG 路径硬绑给长生命周期监控器；
    # 本地回环 board API 无需短期 run token，仅当用户显式设置持久 PAPERCLIP_API_KEY 时透传。
    child_env = dict(os.environ)
    child_env.pop("PAPERCLIP_CURL_CONFIG", None)
    child_env.pop("PAPERCLIP_API_KEY", None)

    mode = "nohup"
    systemd_run = shutil.which("systemd-run")
    if systemd_run:
        unit = f"pjob-mon-{job_id}-{int(time.time()) % 10000}"
        sd_cmd = [
            systemd_run,
            "--user",
            "--unit",
            unit,
            "--collect",
            "--setenv",
            f"PATH={os.environ.get('PATH', '$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin')}",
            *cmd,
        ]
        res = subprocess.run(
            sd_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
        )
        if res.returncode == 0:
            mode = f"systemd:{unit}"

    if mode == "nohup":
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        pid = _existing_monitor_pid(output)
        if pid is not None:
            return {"job_id": job_id, "pid": pid, "already_running": False, "mode": mode}
        if (output / "monitor" / "delivery.json").is_file():
            return {"job_id": job_id, "pid": None, "already_running": False, "mode": f"{mode}:delivered"}
        time.sleep(0.2)

    raise SystemExit(f"monitor failed to write live process.json for job {job_id}")


def park_issue_in_review(
    api_url: str,
    issue_id: str,
    job_ids: Sequence[str],
    *,
    minutes: float,
    note: Optional[str] = None,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    """将 Paperclip 工单停放为 in_review，并设置按预估耗时计算的一次性兜底 monitor。

    Args:
        api_url: Paperclip API 基地址。
        issue_id: 目标工单 UUID 或编号。
        job_ids: 已挂载监控的 pjob 作业 ID 列表。
        minutes: 预估全程耗时 + 余量（分钟）。
        note: 可选的简短备注说明。
        timeout: HTTP 超时秒数。

    Returns:
        包含 status、nextCheckAt 与 timeoutAt 的结果字典。
    """
    base = pjob_monitor.normalize_api_url(api_url)
    issue_url = f"{base}/issues/{issue_id}"
    _, raw = pjob_monitor._paperclip_request("GET", issue_url, timeout=timeout)
    issue = json.loads(raw)

    now = datetime.now(timezone.utc)
    next_check = _utc_z(now + timedelta(minutes=minutes))
    timeout_at = _utc_z(now + timedelta(minutes=minutes + 5.0))
    jobs_str = ", ".join(job_ids)
    monitor_notes = (
        f"等待 pjob [{jobs_str}] 终态回调（已挂 pjob-paperclip-monitor，正常回调后自动解除）；"
        f"预估 {minutes:g} 分钟后一次性兜底核对。"
    )
    if note:
        monitor_notes = f"{note}；{monitor_notes}"

    policy_obj = issue.get("executionPolicy")
    updated_policy: Dict[str, Any] = dict(policy_obj) if isinstance(policy_obj, dict) else {
        "mode": "normal",
        "stages": [],
        "commentRequired": True,
    }
    updated_policy["monitor"] = {
        "kind": "external_service",
        "serviceName": "pjob",
        "nextCheckAt": next_check,
        "timeoutAt": timeout_at,
        "maxAttempts": 1,
        "notes": monitor_notes[:480],
    }

    patch_payload = {
        "status": "in_review",
        "executionPolicy": updated_policy,
    }
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    auth = pjob_monitor.authorization_header()
    if auth:
        headers["Authorization"] = auth
    run_id = os.environ.get("PAPERCLIP_RUN_ID", "").strip()
    if run_id:
        headers["X-Paperclip-Run-Id"] = run_id
    req = urllib.request.Request(
        issue_url,
        data=json.dumps(patch_payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="PATCH",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        status_code = resp.status
        resp_text = resp.read().decode("utf-8", errors="replace")
    if not (200 <= status_code < 300):
        raise SystemExit(f"PATCH {issue_url} failed: HTTP {status_code}: {resp_text[:300]}")
    return {
        "issue": issue_id,
        "status": "in_review",
        "nextCheckAt": next_check,
        "timeoutAt": timeout_at,
        "http_status": status_code,
    }


def main(argv: Optional[Sequence[str]] = None) -> None:
    """命令行入口：挂载零 Token 回调器并一步停放 Paperclip 工单。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_ids", nargs="+", help="一个或多个已提交的 pjob 作业 ID")
    parser.add_argument(
        "--minutes",
        type=float,
        required=True,
        help="预估作业全程耗时 + 合理余量（分钟），用于一次性超时兜底 monitor",
    )
    parser.add_argument(
        "--issue",
        default=os.environ.get("PAPERCLIP_TASK_ID"),
        help="目标 Paperclip 工单 ID 或编号（默认读取 $PAPERCLIP_TASK_ID）",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("PAPERCLIP_API_URL", DEFAULT_API_URL),
        help="Paperclip API 地址（默认 http://127.0.0.1:3100/api）",
    )
    parser.add_argument(
        "--completion-marker",
        help="相对完成标记文件路径（仅在单作业时应用，多作业建议留空）",
    )
    parser.add_argument("--note", help="可选的兜底监控简短备注")
    parser.add_argument("--interval", type=float, default=30.0, help="监控轮询队列间隔秒数（默认 30）")
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=None,
        help="监控进程最大存活分钟数（默认 max(minutes + 60, 180)）",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅打印计划动作而不实际挂载或修改工单")
    args = parser.parse_args(argv)

    if args.minutes < 5:
        raise SystemExit("--minutes must be >= 5")
    if not args.issue:
        raise SystemExit("provide --issue <PAPERCLIP_TASK_ID> or set $PAPERCLIP_TASK_ID")
    if args.completion_marker and len(args.job_ids) > 1:
        raise SystemExit("--completion-marker only applies to a single job ID")

    db_path = Path(os.environ.get("PJOB_DB", DEFAULT_DB_PATH))
    max_minutes = args.max_minutes if args.max_minutes is not None else max(args.minutes + 60.0, 180.0)
    outputs = {jid: _lookup_job_output(db_path, jid) for jid in args.job_ids}

    if args.dry_run:
        now = datetime.now(timezone.utc)
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "issue": args.issue,
                    "api_url": pjob_monitor.normalize_api_url(args.api_url),
                    "jobs": {jid: str(out) for jid, out in outputs.items()},
                    "nextCheckAt": _utc_z(now + timedelta(minutes=args.minutes)),
                    "max_minutes": max_minutes,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    monitors = []
    for jid, out in outputs.items():
        monitors.append(
            launch_paperclip_monitor(
                jid,
                out,
                issue_id=args.issue,
                api_url=args.api_url,
                completion_marker=args.completion_marker,
                interval=args.interval,
                max_minutes=max_minutes,
            )
        )

    try:
        parked = park_issue_in_review(
            args.api_url,
            args.issue,
            args.job_ids,
            minutes=args.minutes,
            note=args.note,
        )
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        print(f"ERROR parking issue {args.issue}: HTTP {exc.code}: {err_body}", file=sys.stderr)
        raise SystemExit(1)

    print(json.dumps({"monitors": monitors, "issue": parked}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
