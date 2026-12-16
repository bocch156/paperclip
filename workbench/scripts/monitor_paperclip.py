#!/usr/bin/env python3
"""面向 Paperclip 工单的只读 pjob 终态回调监控器。

轮询本地只读 SQLite 队列与共享输出目录中的 result.json，在作业进入终态后，
一次性把结构化回执评论投递到指定 Paperclip 工单并唤醒负责 Agent，从而替代
高频 LLM 定时空轮询、避免并发回调时的 DSH 单会话写锁冲突。

用法：
    pjob-paperclip-monitor <job-id> --issue <issue-id> [--completion-marker <rel-path>]
    pjob-paperclip-monitor <job-id> --issue <issue-id> --dry-run
    pjob-paperclip-monitor <job-id> --record-only
"""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, Optional, Sequence, Tuple
import urllib.error
import urllib.request

TERMINAL = {
    "finished",
    "failed",
    "timeout",
    "cancelled",
    "monitor_query_failed",
    "missing_completion_marker",
    "missing_result_receipt",
    "monitor_deadline",
}

DEFAULT_API_URL = "http://127.0.0.1:3100/api"
DEFAULT_DB_PATH = "/var/tmp/pjob/queue.db"


def stamp() -> str:
    """返回当前 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def save(path: Path, record: Dict[str, Any]) -> None:
    """以临时文件原子替换的方式写入 JSON 记录。

    Args:
        path: 目标 JSON 文件路径。
        record: 待序列化的字典记录。
    """
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(record, ensure_ascii=False) + "\n")
    temp.replace(path)


def observe(db: sqlite3.Connection, ident: str, output: Path) -> Dict[str, Any]:
    """只读观察单条 pjob 作业的队列状态与共享回执。

    Args:
        db: 以只读模式打开的 pjob SQLite 连接。
        ident: pjob 短作业 ID。
        output: 作业绝对输出目录。

    Returns:
        包含 status、node、exit_code 的字典。
    """
    row = db.execute("SELECT status,node FROM jobs WHERE id=?", (ident,)).fetchone()
    if row is None:
        return {"status": "unknown"}
    status, node = row
    try:
        receipt = json.loads((output / "result.json").read_text())
    except (OSError, ValueError):
        receipt = {}
    if receipt and status in {"running", "unknown", *TERMINAL}:
        state = receipt.get("status")
        if state in TERMINAL or state in {"retry", "reschedule"}:
            status = "queued" if state in {"retry", "reschedule"} else state
            node = receipt.get("node", node)
    return {"status": status, "node": node, "exit_code": receipt.get("exit_code")}


def policy(
    record: Dict[str, Any],
    marker: Optional[Path],
    misses: int,
    unknowns: int,
) -> Tuple[str, int, int]:
    """根据连续观察结果判定终态或暂态重试计数。

    Args:
        record: observe() 返回的原始状态记录。
        marker: 可选的完成标记文件绝对路径。
        misses: 连续缺少回执或完成标记的次数。
        unknowns: 连续状态为 unknown 的次数。

    Returns:
        (判定状态, 更新后的 misses, 更新后的 unknowns)。
    """
    status = record["status"]
    if status == "unknown":
        unknowns += 1
        return ("monitor_query_failed" if unknowns >= 3 else status), 0, unknowns
    if status == "finished":
        if record.get("exit_code") != 0:
            misses += 1
            return (
                "missing_result_receipt" if misses >= 3 else "awaiting_result_receipt"
            ), misses, 0
        try:
            ready = marker is None or (marker.is_file() and marker.stat().st_size > 0)
        except OSError:
            ready = False
        if not ready:
            misses += 1
            return (
                "missing_completion_marker"
                if misses >= 3
                else "awaiting_completion_marker"
            ), misses, 0
    return status, 0, 0


def format_callback_comment(
    job_id: str,
    data: Dict[str, Any],
    output: Path,
) -> str:
    """构造投递给 Paperclip 工单的简洁中文终态回执评论。

    Args:
        job_id: pjob 作业 ID。
        data: 终态观测字典。
        output: 作业输出目录。

    Returns:
        结构化的 Markdown 回调评论正文。
    """
    return (
        f"### pjob 终态回调：`{job_id}`\n\n"
        f"| 项 | 值 |\n"
        f"| --- | --- |\n"
        f"| 作业 ID | `{job_id}` |\n"
        f"| 终态 | `{data['status']}` |\n"
        f"| 节点 | `{data.get('node')}` |\n"
        f"| 退出码 | `{data.get('exit_code')}` |\n"
        f"| 输出目录 | `{output}` |\n\n"
        "请先只读核对 `result.json`、日志与预期产物并简明汇报；"
        "若结果已验证且属于当前已授权任务的下一步，请直接继续；"
        "若失败、缺回执或超出能力边界，停在诊断并向上级汇报。请勿重复派发同一作业。"
    )


def authorization_header() -> Optional[str]:
    """读取本地 Paperclip API 的鉴权请求头。

    优先解析 `PAPERCLIP_CURL_CONFIG` 指向的 curl 配置文件中的 header 行，
    其次回退到 `PAPERCLIP_API_KEY`。凭据文件缺失时返回 None，保持只读监控
    在无鉴权配置下仍能启动并把 404 写入 delivery.json。

    Returns:
        `Authorization: Bearer ...` 请求头，或 None。
    """
    config = os.environ.get("PAPERCLIP_CURL_CONFIG")
    if config:
        try:
            for line in Path(config).read_text().splitlines():
                text = line.strip()
                if text.startswith("header") and "=" in text:
                    value = text.split("=", 1)[1].strip().strip('"').strip("'")
                    if ":" in value:
                        name, token = value.split(":", 1)
                        if name.strip().lower() == "authorization" and token.strip():
                            return f"{name.strip()}: {token.strip()}"
        except OSError:
            pass
    key = os.environ.get("PAPERCLIP_API_KEY", "").strip()
    if key:
        return f"Authorization: Bearer {key}"
    return None


def normalize_api_url(api_url: str) -> str:
    """规范化 Paperclip API 根路径，确保以 /api 结尾。

    Paperclip 运行时注入的 PAPERCLIP_API_URL 通常为 http://127.0.0.1:3100（不含 /api），
    缺少 /api 会导致回调 POST /issues/<id>/comments 返回 HTTP 404。

    Args:
        api_url: 原始 API 地址或基地址。

    Returns:
        规范化后以 /api 结尾的 URL（不带尾部斜杠）。
    """
    cleaned = api_url.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_API_URL
    if not cleaned.endswith("/api"):
        cleaned = f"{cleaned}/api"
    return cleaned


def post_paperclip_comment(
    api_url: str,
    issue_id: str,
    body: str,
    *,
    reopen: bool = True,
    timeout: float = 20.0,
) -> Tuple[int, str]:
    """向本地 Paperclip API 发表工单评论，强制绕过环境代理。

    Args:
        api_url: Paperclip API 根地址（支持 http://127.0.0.1:3100 或 .../api）。
        issue_id: 目标 Paperclip 工单 UUID 或编号（如 YUA-9）。
        body: 评论 Markdown 正文。
        reopen: 当工单处于 blocked 等状态时是否同时请求重新打开以唤醒负责人。
        timeout: 单次 HTTP 请求超时时间，单位为秒。

    Returns:
        (HTTP 状态码, 响应文本摘要)。
    """
    url = f"{normalize_api_url(api_url)}/issues/{issue_id}/comments"
    payload: Dict[str, Any] = {"body": body}
    if reopen:
        payload["reopen"] = True
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    auth = authorization_header()
    if auth:
        headers["Authorization"] = auth
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST",
    )
    # 本地回环地址严禁走 http_proxy/https_proxy，避免受代理节点波动影响。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")[:500]


def deliver(
    args: argparse.Namespace,
    state: Path,
    output: Path,
    data: Dict[str, Any],
) -> Dict[str, Any]:
    """一次性将终态回执投递到 Paperclip 工单并写入 delivery.json。

    Args:
        args: 解析后的命令行参数。
        state: 作业输出目录下的 monitor 状态目录。
        output: 作业输出目录。
        data: 终态观测字典。

    Returns:
        记录投递结果与耗时的字典。
    """
    body = format_callback_comment(args.id, data, output)
    if args.dry_run:
        print("dry-run target:", f"{normalize_api_url(args.api_url)}/issues/{args.issue}/comments")
        print(body)
        return {"accepted": True, "dry_run": True}

    with (state / "callback.claim").open("x") as claim:
        json.dump(
            {
                "time": stamp(),
                "status": data["status"],
                "target": "paperclip",
                "issue": args.issue,
            },
            claim,
        )

    started = time.monotonic()
    delivery: Dict[str, Any] = {"accepted": False, "issue": args.issue}
    with (state / "callback.log").open("ab") as log:
        for attempt in range(1, 4):
            try:
                status_code, resp_text = post_paperclip_comment(
                    args.api_url,
                    args.issue,
                    body,
                    reopen=not args.no_reopen,
                    timeout=args.delivery_timeout,
                )
                log.write(
                    f"[attempt {attempt}] HTTP {status_code}: {resp_text}\n".encode("utf-8")
                )
                log.flush()
                if 200 <= status_code < 300:
                    delivery = {
                        "accepted": True,
                        "http_status": status_code,
                        "issue": args.issue,
                    }
                    break
                delivery = {
                    "accepted": False,
                    "http_status": status_code,
                    "issue": args.issue,
                }
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                log.write(
                    f"[attempt {attempt}] HTTPError {exc.code}: {err_body}\n".encode("utf-8")
                )
                log.flush()
                delivery = {
                    "accepted": False,
                    "http_status": exc.code,
                    "error": err_body,
                    "issue": args.issue,
                }
                if 400 <= exc.code < 500:
                    break
            except (OSError, urllib.error.URLError) as exc:
                log.write(f"[attempt {attempt}] Error: {exc}\n".encode("utf-8"))
                log.flush()
                delivery = {
                    "accepted": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "issue": args.issue,
                }
            if attempt < 3:
                time.sleep(3)

    delivery["seconds"] = round(time.monotonic() - started, 2)
    save(state / "delivery.json", {"time": stamp(), **delivery})
    return delivery


def monitor(db_path: Path, args: argparse.Namespace) -> None:
    """运行单作业只读监控循环，直到终态并完成一次性回调。

    Args:
        db_path: pjob SQLite 队列数据库路径。
        args: 解析后的命令行参数。
    """
    for value, lower in ((args.interval, 5), (args.max_minutes, 1)):
        if not math.isfinite(value) or value < lower:
            raise SystemExit("invalid monitor interval or deadline")
    if not args.record_only and not args.issue:
        raise SystemExit("provide --issue <PAPERCLIP_ISSUE_ID> or use --record-only")
    if args.completion_marker:
        marker_rel = Path(args.completion_marker)
        if marker_rel.is_absolute() or ".." in marker_rel.parts or marker_rel == Path("."):
            raise SystemExit("completion marker must be relative to the job output")

    os.umask(0o077)
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as db:
        row = db.execute("SELECT output FROM jobs WHERE id=?", (args.id,)).fetchone()
        if row is None:
            raise SystemExit("unknown job ID")
        output = Path(row[0])
        state = output / "monitor"
        state.mkdir(exist_ok=True)
        if args.dry_run:
            data = observe(db, args.id, output)
            data.update(
                {
                    "job_status": data["status"],
                    "status": data["status"],
                    "time": stamp(),
                    "job_id": args.id,
                }
            )
            deliver(args, state, output, data)
            return
        with (state / "monitor.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("job already monitored")
            if (state / "callback.claim").exists():
                raise SystemExit("callback already attempted")
            save(
                state / "process.json",
                {
                    "pid": os.getpid(),
                    "start": stamp(),
                    "monitor": "paperclip",
                    "issue": args.issue,
                },
            )
            marker = output / args.completion_marker if args.completion_marker else None
            misses = unknowns = 0
            deadline = time.monotonic() + 60 * args.max_minutes
            previous = None
            while True:
                try:
                    record = observe(db, args.id, output)
                    status, misses, unknowns = policy(record, marker, misses, unknowns)
                except (OSError, sqlite3.Error, ValueError):
                    record = {"status": "unknown"}
                    status, misses, unknowns = policy(record, marker, misses, unknowns)
                if status not in TERMINAL and time.monotonic() >= deadline:
                    status = "monitor_deadline"
                data = {
                    **record,
                    "job_status": record["status"],
                    "status": status,
                    "time": stamp(),
                    "job_id": args.id,
                }
                if status != previous:
                    save(state / "latest.json", data)
                    previous = status
                if status in TERMINAL:
                    if not args.record_only and not (
                        status == "finished" and args.quiet_success
                    ):
                        deliver(args, state, output, data)
                    return
                time.sleep(min(args.interval, max(0, deadline - time.monotonic())))


def main(argv: Optional[Sequence[str]] = None) -> None:
    """命令行入口。"""
    parser = argparse.ArgumentParser(
        description="Paperclip issue wakeup monitor for a pjob job"
    )
    parser.add_argument("id", help="pjob 作业 ID")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--issue",
        default=os.environ.get("PAPERCLIP_TASK_ID"),
        help="目标 Paperclip 工单 ID 或编号（默认读取 $PAPERCLIP_TASK_ID）",
    )
    mode.add_argument("--record-only", action="store_true")
    parser.add_argument(
        "--api-url",
        default=os.environ.get("PAPERCLIP_API_URL", DEFAULT_API_URL),
        help="Paperclip API 地址（默认 http://127.0.0.1:3100/api）",
    )
    parser.add_argument("--quiet-success", action="store_true")
    parser.add_argument("--no-reopen", action="store_true")
    parser.add_argument("--completion-marker", help="相对于作业输出目录的完成标记文件")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--max-minutes", type=float, default=1440.0)
    parser.add_argument("--delivery-timeout", type=float, default=20.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    db_path = Path(os.environ.get("PJOB_DB", DEFAULT_DB_PATH))
    monitor(db_path, args)


if __name__ == "__main__":
    main()
