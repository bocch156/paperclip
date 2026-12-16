#!/usr/bin/env python3
"""统一的只读 pjob 终态回调监控器（支持 paperclip / codex / dsh / agy）。

集中维护作业状态观测、终态判定、一次性回调防重（callback.claim）与按目标会话
粒度的并发串行锁（fcntl.flock），消除多作业同时结束时的单会话写锁冲突，并在
Paperclip 正常回调送达后自动解除工单上的一次性超时兜底 monitor。

典型用法：
    pjob-monitor <job-id> --target paperclip --issue <issue-id>
    pjob-monitor <job-id> --target agy --session <conversation-uuid>
    pjob-monitor <job-id> --target dsh --session session-<uuid>
    pjob-monitor <job-id> --target codex --session <thread-uuid>
    pjob-monitor <job-id> --record-only
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request
from uuid import UUID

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

TARGETS = ("paperclip", "codex", "dsh", "agy")

DEFAULT_API_URL = "http://127.0.0.1:3100/api"
DEFAULT_DB_PATH = "/var/tmp/$USER-pjob/queue.db"
DEFAULT_LOCK_DIR = "/var/tmp/$USER-pjob/callback-locks"
DEFAULT_SSH_CONNECTION = "127.0.0.1 0 127.0.0.1 22"
TRANSIENT_AGY_RE = re.compile(
    r"Eligibility check failed|unexpected EOF|\bEOF\b|ECONNRESET|TLS|handshake|connection reset"
    r"|expected pending tool step|CORTEX_STEP_STATUS_RUNNING|database is locked|SQLITE_BUSY",
    re.IGNORECASE,
)


def stamp() -> str:
    """返回当前 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def save(path: Path, record: Dict[str, Any]) -> None:
    """以临时文件原子替换的方式写入 JSON 记录。

    Args:
        path: 目标 JSON 文件路径。
        record: 待序列化的字典对象。
    """
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(record, ensure_ascii=False) + "\n")
    temp.replace(path)


def observe(db: sqlite3.Connection, ident: str, output: Path) -> Dict[str, Any]:
    """只读观测单条 pjob 作业的队列状态与共享目录回执。

    Args:
        db: 以只读模式打开的 pjob SQLite 数据库连接。
        ident: pjob 短作业 ID。
        output: 作业绝对输出目录。

    Returns:
        包含 status、node、exit_code 的状态字典。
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
    """根据连续观测结果判定终态或暂态重试次数。

    Args:
        record: observe() 返回的原始状态记录。
        marker: 可选的完成标记文件绝对路径。
        misses: 连续缺少成功回执或完成标记的次数。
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


def callback_lock_path(
    target: str,
    target_key: str,
    lock_dir: Optional[Path] = None,
) -> Path:
    """计算指定回调目标与会话键对应的串行锁文件路径（team 与 standalone 分域隔离）。

    Args:
        target: 回调目标类型（paperclip / codex / dsh / agy）。
        target_key: 目标会话 ID 或工单 ID。
        lock_dir: 可选的锁文件目录，默认读取 PJOB_CALLBACK_LOCK_DIR。

    Returns:
        对应的锁文件绝对路径。
    """
    base = lock_dir or Path(os.environ.get("PJOB_CALLBACK_LOCK_DIR", DEFAULT_LOCK_DIR))
    namespace = "team" if target == "paperclip" else "standalone"
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", target_key.strip()) or "default"
    return base / namespace / f"{target}-{safe_key}.lock"


@contextmanager
def acquire_callback_lock(
    target: str,
    target_key: str,
    lock_dir: Optional[Path] = None,
) -> Iterator[Tuple[Path, float]]:
    """按目标会话粒度获取阻塞式排他文件锁，串行化并发回调投递。

    当多个 pjob 作业几乎同时结束并指向同一个独立 Agent 会话（如 DSH、Codex、AGY）
    或同一 Paperclip 工单时，通过 flock 排他锁保证同一时刻只有一个回调进程写入
    目标会话，避免会话写锁碰撞导致回调丢单。

    Args:
        target: 回调目标类型。
        target_key: 会话 ID 或工单 ID。
        lock_dir: 可选的锁目录，主要用于测试隔离。

    Yields:
        (锁文件路径, 等锁耗时秒数)。
    """
    path = callback_lock_path(target, target_key, lock_dir=lock_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    waited_start = time.monotonic()
    with path.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        waited = round(time.monotonic() - waited_start, 3)
        try:
            yield path, waited
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def normalize_api_url(api_url: str) -> str:
    """规范化 Paperclip API 根路径，确保以 /api 结尾。

    Paperclip 运行时注入的 PAPERCLIP_API_URL 通常不含 /api 后缀，缺少 /api
    会导致 POST /issues/<id>/comments 返回 HTTP 404。

    Args:
        api_url: 原始 Paperclip API 地址。

    Returns:
        规范化后以 /api 结尾且无尾部斜杠的 URL。
    """
    cleaned = api_url.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_API_URL
    if not cleaned.endswith("/api"):
        cleaned = f"{cleaned}/api"
    return cleaned


def authorization_header() -> Optional[str]:
    """读取本地 Paperclip API 的鉴权请求头。

    优先解析 PAPERCLIP_CURL_CONFIG 中的 Authorization header，其次回退到
    PAPERCLIP_API_KEY；若均未设置则返回 None（本地 board 模式仍可访问）。

    Returns:
        Authorization 请求头的值（形如 `Bearer ...`），或 None。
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
                            return token.strip()
        except OSError:
            pass
    key = os.environ.get("PAPERCLIP_API_KEY", "").strip()
    if key:
        return f"Bearer {key}"
    return None


def _paperclip_request(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 20.0,
) -> Tuple[int, str]:
    """向本地 Paperclip API 发起 HTTP 请求并强制绕过代理环境变量。

    Args:
        method: HTTP 方法（GET / POST / PATCH）。
        url: 完整请求 URL。
        payload: 可选 JSON 请求体字典。
        timeout: 请求超时秒数。

    Returns:
        (HTTP 状态码, 响应正文文本)。
    """
    headers: Dict[str, str] = {}
    data: Optional[bytes] = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    auth = authorization_header()
    if auth:
        headers["Authorization"] = auth
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # 回环地址强制绕过 http_proxy / https_proxy，防止代理波动导致本地回调失败。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def post_paperclip_comment(
    api_url: str,
    issue_id: str,
    body: str,
    *,
    reopen: bool = True,
    timeout: float = 20.0,
) -> Tuple[int, str]:
    """向 Paperclip 工单发表终态回调评论。

    Args:
        api_url: Paperclip API 根地址。
        issue_id: 工单 UUID 或编号（如 YUA-15）。
        body: 评论 Markdown 正文。
        reopen: 是否同时请求 reopen 以唤醒挂起中的工单负责人。
        timeout: 请求超时秒数。

    Returns:
        (HTTP 状态码, 响应文本前 500 字符)。
    """
    url = f"{normalize_api_url(api_url)}/issues/{issue_id}/comments"
    payload: Dict[str, Any] = {"body": body}
    if reopen:
        payload["reopen"] = True
    status_code, text = _paperclip_request("POST", url, payload, timeout=timeout)
    return status_code, text[:500]


REOPEN_CAPABLE_STATUSES = {"blocked", "done"}


def get_paperclip_issue(
    api_url: str,
    issue_id: str,
    *,
    timeout: float = 20.0,
) -> Optional[Dict[str, Any]]:
    """读取 Paperclip 工单当前状态与 executionPolicy。

    Args:
        api_url: Paperclip API 根地址。
        issue_id: 工单 UUID 或编号。
        timeout: 请求超时秒数。

    Returns:
        工单 JSON 字典，读取失败时返回 None。
    """
    issue_url = f"{normalize_api_url(api_url)}/issues/{issue_id}"
    try:
        _, raw = _paperclip_request("GET", issue_url, timeout=timeout)
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def clear_paperclip_fallback_monitor(
    api_url: str,
    issue_id: str,
    *,
    resume_in_review: bool = True,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    """正常回调送达后自动解除 Paperclip 工单上的一次性超时兜底 monitor。

    先读取工单当前状态与 executionPolicy（保留既有 mode / stages / commentRequired），
    仅当检测到 monitorNextCheckAt 或 executionPolicy.monitor 非空时，才发送
    PATCH 将 executionPolicy.monitor 置为 None，避免正常回调后残留延迟误唤醒。
    若工单仍停放在 in_review 且允许恢复，则在同一次 PATCH 中同步切回 in_progress，
    以满足服务端对 in_review 工单必须保有审阅路径的校验。

    Args:
        api_url: Paperclip API 根地址。
        issue_id: 工单 UUID 或编号。
        resume_in_review: 工单为 in_review 时是否同步切回 in_progress 以便清除兜底 monitor。
        timeout: 单次 HTTP 请求超时秒数。

    Returns:
        记录清理状态的字典（was_set、cleared、http_status 或 error）。
    """
    base = normalize_api_url(api_url)
    issue_url = f"{base}/issues/{issue_id}"
    try:
        _, raw = _paperclip_request("GET", issue_url, timeout=timeout)
        issue = json.loads(raw)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return {
            "was_set": None,
            "cleared": False,
            "error": f"GET failed: {type(exc).__name__}: {exc}",
        }

    policy_obj = issue.get("executionPolicy")
    has_monitor = bool(issue.get("monitorNextCheckAt")) or bool(
        isinstance(policy_obj, dict) and policy_obj.get("monitor")
    )
    if not has_monitor:
        return {"was_set": False, "cleared": False}

    # 保留原 executionPolicy 的其余字段，满足服务端对 stages 不可误删的校验。
    updated_policy: Dict[str, Any] = dict(policy_obj) if isinstance(policy_obj, dict) else {}
    updated_policy["monitor"] = None
    patch_body: Dict[str, Any] = {"executionPolicy": updated_policy}
    if resume_in_review and issue.get("status") == "in_review":
        patch_body["status"] = "in_progress"
    try:
        status_code, resp_text = _paperclip_request(
            "PATCH",
            issue_url,
            patch_body,
            timeout=timeout,
        )
        ok = 200 <= status_code < 300
        return {
            "was_set": True,
            "cleared": ok,
            "status_transition": "in_review->in_progress" if "status" in patch_body else None,
            "http_status": status_code,
            "response": resp_text[:300],
        }
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        return {
            "was_set": True,
            "cleared": False,
            "http_status": exc.code,
            "error": err_body,
        }
    except (OSError, urllib.error.URLError) as exc:
        return {
            "was_set": True,
            "cleared": False,
            "error": f"PATCH failed: {type(exc).__name__}: {exc}",
        }


def format_paperclip_comment(
    job_id: str,
    data: Dict[str, Any],
    output: Path,
) -> str:
    """构造投递给 Paperclip 工单的结构化中文终态回调评论。

    Args:
        job_id: pjob 作业 ID。
        data: 终态观测字典。
        output: 作业输出目录。

    Returns:
        Markdown 评论正文。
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


def format_agent_message(
    target: str,
    job_id: str,
    data: Dict[str, Any],
    output: Path,
) -> str:
    """构造发送给独立 Agent 会话（Codex / DSH / AGY）的中文终态回调指令。

    Args:
        target: 目标 Agent 名称。
        job_id: pjob 作业 ID。
        data: 终态观测字典。
        output: 作业输出目录。

    Returns:
        单段纯文本回调提示。
    """
    label = {"codex": "Codex", "dsh": "DSH", "agy": "AGY"}.get(target, target.upper())
    return (
        f"个人队列 pjob 监控回调（{label}）。作业 {job_id}，状态 {data['status']}，"
        f"节点 {data.get('node')}，退出码 {data.get('exit_code')}。"
        f"作业目录 {output}。请按 $HOME/AGENTS.md 先只读核对日志、回执和产物，并简洁汇报。"
        "核对后，若本对话有与此作业相关、仍在进行且已获授权的未完成任务，请从已验证结果继续下一步。"
        "前置作业失败或状态不明时，先对账和诊断，再决定能否继续。"
        "若目标已暂停、用户要求只读、授权不明或前置条件未通过，停在汇报。"
        "请勿递归唤醒或重复派发。后续获授权的新作业按规定挂载监控与回调。"
    )


def _decode_dsh_workspace(name: str) -> Optional[Path]:
    """从 DSH 会话目录名 `--a-b-c--` 反推对应工作区路径。"""
    tokens = name.strip("-").split("-")
    if not tokens or not tokens[0]:
        return None
    if len(tokens) > 20:
        return None
    for mask in range(1 << max(0, len(tokens) - 1)):
        parts = [tokens[0]]
        for idx, token in enumerate(tokens[1:]):
            sep = "-" if (mask >> idx) & 1 else "/"
            parts.append(sep)
            parts.append(token)
        candidate = Path("/" + "".join(parts))
        if candidate.is_dir():
            return candidate
    return None


def resolve_dsh_cwd(session: str, explicit_cwd: Optional[str]) -> Path:
    """解析 DSH 无头续跑所需的工作目录。"""
    if explicit_cwd:
        return Path(explicit_cwd).expanduser()
    base = Path.home() / ".dsh" / "sessions"
    try:
        matches = list(base.glob("*/" + session))
    except OSError:
        matches = []
    for match in matches:
        guess = _decode_dsh_workspace(match.parent.name)
        if guess:
            return guess
    return Path.home()


def resolve_dsh_api_key(args: argparse.Namespace) -> str:
    """获取 DSH 无头模式所需的 DEEPSEEK_API_KEY。"""
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        return key
    if args.no_credentials_file or not args.credentials_file:
        return ""
    path = Path(args.credentials_file).expanduser()
    try:
        for line in path.read_text().splitlines():
            text = line.strip()
            if text.startswith("DEEPSEEK_API_KEY:"):
                return text.split(":", 1)[1].strip()
    except OSError:
        return ""
    return ""


def resolve_agy_cwd(output: Path, explicit_cwd: Optional[str]) -> Path:
    """解析 AGY 回调恢复会话时的工作目录，优先显式参数，其次 job.json 的 project_dir。"""
    if explicit_cwd:
        return Path(explicit_cwd).expanduser()
    try:
        job_meta = json.loads((output / "job.json").read_text())
        project_dir = job_meta.get("project_dir")
        if project_dir and Path(project_dir).is_dir():
            return Path(project_dir)
    except (OSError, ValueError):
        pass
    return Path.home()


def _strip_paperclip_env(env: Dict[str, str]) -> Dict[str, str]:
    """清理 PAPERCLIP_* 环境变量，确保独立 Agent 回调与 Paperclip 团队严格隔离。"""
    for key in [k for k in env if k.startswith("PAPERCLIP_")]:
        env.pop(key, None)
    return env


def _wait_agy_session_idle(
    session_id: str,
    log_file: Any,
    *,
    quiet_seconds: float = 10.0,
    max_wait_seconds: float = 120.0,
) -> float:
    """检测目标 AGY 会话 SQLite WAL 是否正在被活跃写入，若是则退避等待其空闲。

    Args:
        session_id: 目标 Antigravity 会话 UUID。
        log_file: 回调日志句柄。
        quiet_seconds: 判定 WAL 已静默所需的秒数。
        max_wait_seconds: 最长退避等待秒数。

    Returns:
        实际退避等待的秒数。
    """
    wal_path = Path.home() / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.db-wal"
    started = time.monotonic()
    while True:
        try:
            stat = wal_path.stat()
            age = time.time() - stat.st_mtime
            is_active = stat.st_size > 0 and age < quiet_seconds
        except OSError:
            is_active = False
        elapsed = time.monotonic() - started
        if not is_active or elapsed >= max_wait_seconds:
            return round(elapsed, 2)
        log_file.write(
            f"[agy] target session WAL active (age={age:.1f}s), backing off 10s before resume...\n".encode(
                "utf-8"
            )
        )
        log_file.flush()
        time.sleep(min(10.0, max(1.0, max_wait_seconds - elapsed)))


def build_agy_env(proxy: Optional[str] = None) -> Dict[str, str]:
    """构造无头 AGY 回调子进程环境变量（与 Paperclip 团队环境变量完全隔离）。

    清理可能失效的父级 ANTIGRAVITY_* 与 PAPERCLIP_* 变量，注入无头 Linux 所需的
    SSH_CONNECTION 兜底值以便使用文件 OAuth 凭据，并按需补齐本地代理变量。

    Args:
        proxy: 可选的显式代理地址（如 http://127.0.0.1:7890）。

    Returns:
        适用于 subprocess.run 的环境变量字典。
    """
    env = _strip_paperclip_env(dict(os.environ))
    for stale_key in (
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_PROJECT_ID",
    ):
        env.pop(stale_key, None)
    # 无头 Linux（如 nohup/systemd 后台）缺少 SSH_CONNECTION 时，agy 会尝试解锁桌面 keyring 而失败。
    if not env.get("SSH_CONNECTION") and not env.get("SSH_CLIENT"):
        env["SSH_CONNECTION"] = DEFAULT_SSH_CONNECTION
    if proxy:
        env.setdefault("http_proxy", proxy)
        env.setdefault("https_proxy", proxy)
        env.setdefault("HTTP_PROXY", proxy)
        env.setdefault("HTTPS_PROXY", proxy)
    return env


def _is_transient_agy_bootstrap_error(returncode: int, output_text: str) -> bool:
    """判定 AGY 回调失败是否属于启动阶段瞬态代理/资格检查 EOF 错误。"""
    if returncode == 0:
        return False
    # 若流式 JSON 已记录完整多轮执行，则不再自动重放，避免重复副作用。
    if '"type":"result"' in output_text and '"num_turns":0' not in output_text:
        return False
    return bool(TRANSIENT_AGY_RE.search(output_text))


def _target_key(args: argparse.Namespace) -> str:
    """提取当前目标的唯一锁键（Paperclip 用 issue，其他目标用 session）。"""
    if args.target == "paperclip":
        return str(args.issue)
    return str(args.session)


def _deliver_paperclip(
    args: argparse.Namespace,
    state: Path,
    output: Path,
    data: Dict[str, Any],
    log_file: Any,
) -> Dict[str, Any]:
    """执行 Paperclip 评论投递，并在成功后自动解除工单超时兜底 monitor。"""
    body = format_paperclip_comment(args.id, data, output)
    issue_snapshot = get_paperclip_issue(args.api_url, args.issue, timeout=args.delivery_timeout)
    issue_status = issue_snapshot.get("status") if issue_snapshot else None
    # Paperclip 仅对 blocked / done 工单接受 comment reopen=true；
    # 对 in_review 等状态带 reopen=true 会返回 HTTP 409。
    use_reopen = (not args.no_reopen) and (issue_status in REOPEN_CAPABLE_STATUSES)
    log_file.write(
        f"[paperclip precheck] status={issue_status!r} use_reopen={use_reopen}\n".encode("utf-8")
    )
    log_file.flush()

    delivery: Dict[str, Any] = {
        "accepted": False,
        "target": "paperclip",
        "issue": args.issue,
        "issue_status_before": issue_status,
    }
    for attempt in range(1, 4):
        try:
            status_code, resp_text = post_paperclip_comment(
                args.api_url,
                args.issue,
                body,
                reopen=use_reopen,
                timeout=args.delivery_timeout,
            )
            log_file.write(
                f"[paperclip attempt {attempt} reopen={use_reopen}] HTTP {status_code}: {resp_text}\n".encode(
                    "utf-8"
                )
            )
            log_file.flush()
            if 200 <= status_code < 300:
                delivery = {
                    "accepted": True,
                    "target": "paperclip",
                    "http_status": status_code,
                    "issue": args.issue,
                    "issue_status_before": issue_status,
                    "reopen_sent": use_reopen,
                }
                break
            delivery = {
                "accepted": False,
                "target": "paperclip",
                "http_status": status_code,
                "issue": args.issue,
            }
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            log_file.write(
                f"[paperclip attempt {attempt} reopen={use_reopen}] HTTPError {exc.code}: {err_body}\n".encode(
                    "utf-8"
                )
            )
            log_file.flush()
            # 竞态下若状态刚变为 in_review 导致 reopen=true 被拒 409，自动退回不带 reopen 重试一次。
            if exc.code == 409 and use_reopen:
                use_reopen = False
                continue
            delivery = {
                "accepted": False,
                "target": "paperclip",
                "http_status": exc.code,
                "error": err_body,
                "issue": args.issue,
            }
            if 400 <= exc.code < 500:
                break
        except (OSError, urllib.error.URLError) as exc:
            log_file.write(f"[paperclip attempt {attempt}] Error: {exc}\n".encode("utf-8"))
            log_file.flush()
            delivery = {
                "accepted": False,
                "target": "paperclip",
                "error": f"{type(exc).__name__}: {exc}",
                "issue": args.issue,
            }
        if attempt < 3:
            time.sleep(3)

    if delivery.get("accepted") and not args.keep_fallback_monitor:
        clear_info = clear_paperclip_fallback_monitor(
            args.api_url,
            args.issue,
            resume_in_review=not args.no_reopen,
            timeout=args.delivery_timeout,
        )
        delivery["fallback_monitor_was_set"] = clear_info.get("was_set")
        delivery["fallback_monitor_cleared"] = clear_info.get("cleared")
        if clear_info.get("status_transition"):
            delivery["status_transition"] = clear_info["status_transition"]
        if clear_info.get("error"):
            delivery["fallback_monitor_clear_error"] = clear_info["error"]
        log_file.write(
            f"[paperclip fallback_monitor] {json.dumps(clear_info, ensure_ascii=False)}\n".encode("utf-8")
        )
        log_file.flush()
    return delivery


def _deliver_codex(
    args: argparse.Namespace,
    output: Path,
    data: Dict[str, Any],
    log_file: Any,
) -> Dict[str, Any]:
    """执行 Codex 线程队列回调投递（剥离 PAPERCLIP_* 变量，与团队隔离）。"""
    message = format_agent_message("codex", args.id, data, output)
    command: List[str] = [args.codex, "queue", "--thread", args.session, "--message", message]
    if args.resume:
        command.append("--resume")
    env = _strip_paperclip_env(dict(os.environ))
    log_file.write(f"$ {command[0]} queue --thread {args.session} ...\n".encode("utf-8"))
    log_file.flush()
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            timeout=args.delivery_timeout,
            cwd=Path.home(),
            env=env,
        )
        return {
            "accepted": result.returncode == 0,
            "target": "codex",
            "session": args.session,
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"accepted": False, "target": "codex", "session": args.session, "error": "timeout"}
    except OSError as exc:
        return {
            "accepted": False,
            "target": "codex",
            "session": args.session,
            "error": type(exc).__name__,
        }


def _deliver_dsh(
    args: argparse.Namespace,
    output: Path,
    data: Dict[str, Any],
    log_file: Any,
) -> Dict[str, Any]:
    """执行 DSH 无头会话回调投递（受目标会话锁保护，剥离 PAPERCLIP_* 变量）。"""
    message = format_agent_message("dsh", args.id, data, output)
    command = [args.dsh, "--profile", args.profile, "--session-id", args.session, message]
    env = _strip_paperclip_env(dict(os.environ))
    key = resolve_dsh_api_key(args)
    if key:
        env["DEEPSEEK_API_KEY"] = key
    cwd = resolve_dsh_cwd(args.session, args.cwd)
    log_file.write(f"$ {args.dsh} --profile {args.profile} --session-id {args.session} ...\n".encode("utf-8"))
    log_file.write(f"cwd: {cwd}\n".encode("utf-8"))
    log_file.flush()
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            timeout=args.delivery_timeout,
            cwd=cwd,
            env=env,
        )
        return {
            "accepted": result.returncode == 0,
            "target": "dsh",
            "session": args.session,
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"accepted": False, "target": "dsh", "session": args.session, "error": "timeout"}
    except OSError as exc:
        return {
            "accepted": False,
            "target": "dsh",
            "session": args.session,
            "error": type(exc).__name__,
        }


def _deliver_agy(
    args: argparse.Namespace,
    output: Path,
    data: Dict[str, Any],
    log_file: Any,
) -> Dict[str, Any]:
    """执行 Antigravity (agy) 会话回调投递，含无头鉴权兼容与瞬态代理重试。"""
    message = format_agent_message("agy", args.id, data, output)
    command: List[str] = [
        args.agy,
        "--resume",
        args.session,
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
    ]
    if args.model:
        command.extend(["--model", args.model])
    command.extend(["--print", message])
    env = build_agy_env(proxy=args.proxy)
    cwd = resolve_agy_cwd(output, args.cwd)
    wal_waited = _wait_agy_session_idle(args.session, log_file)
    delivery: Dict[str, Any] = {
        "accepted": False,
        "target": "agy",
        "session": args.session,
        "session_idle_wait_seconds": wal_waited,
    }
    for attempt in range(1, 4):
        log_file.write(
            f"[agy attempt {attempt}] cwd={cwd} cmd={args.agy} --resume {args.session} ...\n".encode("utf-8")
        )
        log_file.flush()
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=args.delivery_timeout,
                cwd=cwd,
                env=env,
            )
            raw_out = result.stdout or b""
            log_file.write(raw_out)
            if raw_out and not raw_out.endswith(b"\n"):
                log_file.write(b"\n")
            log_file.flush()
            text_out = raw_out.decode("utf-8", errors="replace")
            if result.returncode == 0:
                return {
                    "accepted": True,
                    "target": "agy",
                    "session": args.session,
                    "returncode": 0,
                    "attempts": attempt,
                    "session_idle_wait_seconds": wal_waited,
                }
            delivery = {
                "accepted": False,
                "target": "agy",
                "session": args.session,
                "returncode": result.returncode,
                "attempts": attempt,
                "session_idle_wait_seconds": wal_waited,
            }
            if attempt < 3 and _is_transient_agy_bootstrap_error(result.returncode, text_out):
                log_file.write(b"[agy] transient bootstrap/busy error detected; retrying in 8s...\n")
                log_file.flush()
                time.sleep(8)
                continue
            break
        except subprocess.TimeoutExpired:
            log_file.write(b"[agy] delivery timeout\n")
            log_file.flush()
            return {
                "accepted": False,
                "target": "agy",
                "session": args.session,
                "error": "timeout",
                "attempts": attempt,
            }
        except OSError as exc:
            log_file.write(f"[agy] OSError: {exc}\n".encode("utf-8"))
            log_file.flush()
            return {
                "accepted": False,
                "target": "agy",
                "session": args.session,
                "error": type(exc).__name__,
                "attempts": attempt,
            }
    return delivery


def deliver(
    args: argparse.Namespace,
    state: Path,
    output: Path,
    data: Dict[str, Any],
) -> Dict[str, Any]:
    """在会话排他锁保护下执行一次性终态回调，并写入 delivery.json。

    Args:
        args: 解析后的命令行参数。
        state: 作业输出目录下的 monitor 状态目录。
        output: 作业输出目录。
        data: 终态观测字典。

    Returns:
        包含投递状态、等锁耗时与总耗时的字典。
    """
    target_key = _target_key(args)
    if args.dry_run:
        lock_file = callback_lock_path(args.target, target_key)
        if args.target == "paperclip":
            print(
                "dry-run target:",
                f"{normalize_api_url(args.api_url)}/issues/{args.issue}/comments",
                f"(auto_clear_fallback={not args.keep_fallback_monitor}, lock={lock_file})",
            )
            print(format_paperclip_comment(args.id, data, output))
        else:
            print(
                "dry-run target:",
                args.target,
                "session:",
                args.session,
                "lock:",
                lock_file,
            )
            print(format_agent_message(args.target, args.id, data, output))
        return {"accepted": True, "dry_run": True, "target": args.target}

    with (state / "callback.claim").open("x") as claim:
        json.dump(
            {
                "time": stamp(),
                "status": data["status"],
                "target": args.target,
                "target_key": target_key,
            },
            claim,
        )

    started = time.monotonic()
    with acquire_callback_lock(args.target, target_key) as (lock_path, waited_seconds):
        with (state / "callback.log").open("ab") as log_file:
            log_file.write(
                f"[{stamp()}] acquired callback lock {lock_path} (waited {waited_seconds}s)\n".encode(
                    "utf-8"
                )
            )
            log_file.flush()
            if args.target == "paperclip":
                delivery = _deliver_paperclip(args, state, output, data, log_file)
            elif args.target == "codex":
                delivery = _deliver_codex(args, output, data, log_file)
            elif args.target == "dsh":
                delivery = _deliver_dsh(args, output, data, log_file)
            elif args.target == "agy":
                delivery = _deliver_agy(args, output, data, log_file)
            else:
                raise SystemExit(f"unsupported target: {args.target}")

    delivery["lock_wait_seconds"] = waited_seconds
    delivery["seconds"] = round(time.monotonic() - started, 2)
    save(state / "delivery.json", {"time": stamp(), **delivery})
    return delivery


def _validate_args(args: argparse.Namespace) -> None:
    """校验参数合法性并补齐各目标默认参数与可执行文件路径。"""
    for value, lower in ((args.interval, 5), (args.max_minutes, 1)):
        if not math.isfinite(value) or value < lower:
            raise SystemExit("invalid monitor interval or deadline")
    if args.completion_marker:
        marker_rel = Path(args.completion_marker)
        if marker_rel.is_absolute() or ".." in marker_rel.parts or marker_rel == Path("."):
            raise SystemExit("completion marker must be relative to the job output")

    if args.record_only:
        return

    if args.target == "paperclip":
        args.issue = args.issue or os.environ.get("PAPERCLIP_TASK_ID")
        if not args.issue:
            raise SystemExit("provide --issue <PAPERCLIP_ISSUE_ID> or use --record-only")
        if args.delivery_timeout is None:
            args.delivery_timeout = 20.0
    elif args.target == "codex":
        args.session = args.session or os.environ.get("CODEX_THREAD_ID")
        if not args.session:
            raise SystemExit("provide --session <codex-thread-uuid> or use --record-only")
        try:
            args.session = str(UUID(args.session))
        except ValueError:
            raise SystemExit("session must be a Codex thread UUID")
        resolved = shutil.which(args.codex)
        if not resolved:
            raise SystemExit("Codex executable not found")
        args.codex = resolved
        if args.delivery_timeout is None:
            args.delivery_timeout = 60.0
    elif args.target == "dsh":
        args.session = args.session or os.environ.get("DSH_SESSION_ID")
        if not args.session:
            raise SystemExit("provide --session session-<uuid>, or use --record-only")
        if not args.session.startswith("session-"):
            raise SystemExit("--session expects a DSH session id like session-<uuid>")
        resolved = shutil.which(args.dsh) or args.dsh
        if not Path(resolved).exists() and not shutil.which(resolved):
            raise SystemExit("dsh executable not found")
        args.dsh = resolved
        if args.delivery_timeout is None:
            args.delivery_timeout = 900.0
    elif args.target == "agy":
        args.session = args.session or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        if not args.session:
            raise SystemExit("provide --session <agy-conversation-uuid> or use --record-only")
        try:
            args.session = str(UUID(args.session))
        except ValueError:
            raise SystemExit("session must be an Antigravity conversation UUID")
        resolved = shutil.which(args.agy) or args.agy
        if not Path(resolved).exists() and not shutil.which(resolved):
            raise SystemExit("agy executable not found")
        args.agy = resolved
        if args.delivery_timeout is None:
            args.delivery_timeout = 900.0


def monitor(db_path: Path, args: argparse.Namespace) -> None:
    """运行单作业只读监控循环，直到终态并完成一次性回调。

    Args:
        db_path: pjob SQLite 队列数据库路径。
        args: 解析后的命令行参数。
    """
    _validate_args(args)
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
            proc_info: Dict[str, Any] = {
                "pid": os.getpid(),
                "start": stamp(),
                "monitor": args.target,
            }
            if not args.record_only:
                if args.target == "paperclip":
                    proc_info["issue"] = args.issue
                else:
                    proc_info["session"] = args.session
            save(state / "process.json", proc_info)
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


def build_parser(default_target: Optional[str] = None) -> argparse.ArgumentParser:
    """构建统一命令行解析器，并兼容各旧版专用监控器的参数。

    Args:
        default_target: 专用包装器传入的默认目标（如 paperclip / dsh / agy / codex）。

    Returns:
        配置完成的 ArgumentParser 实例。
    """
    parser = argparse.ArgumentParser(
        description="Unified read-only pjob terminal callback monitor (paperclip / codex / dsh / agy)"
    )
    parser.add_argument("id", help="pjob 作业 ID")
    parser.add_argument(
        "--target",
        choices=TARGETS,
        default=default_target or "paperclip",
        help="回调目标类型（默认 paperclip；包装器自动设定对应目标）",
    )
    parser.add_argument("--record-only", action="store_true", help="仅记录终态状态，不发起回调")
    parser.add_argument("--session", help="Codex 线程 UUID / DSH session-<uuid> / AGY 会话 UUID")
    parser.add_argument("--issue", help="Paperclip 工单 ID 或编号（默认读取 $PAPERCLIP_TASK_ID）")
    parser.add_argument(
        "--api-url",
        default=os.environ.get("PAPERCLIP_API_URL", DEFAULT_API_URL),
        help="Paperclip API 地址（默认 http://127.0.0.1:3100/api）",
    )
    parser.add_argument("--quiet-success", action="store_true", help="成功终态时静默不回调")
    parser.add_argument("--no-reopen", action="store_true", help="Paperclip 回调时不请求 reopen")
    parser.add_argument(
        "--keep-fallback-monitor",
        action="store_true",
        help="Paperclip 回调送达后保留工单上原有的超时兜底 monitor（默认自动解除）",
    )
    parser.add_argument("--completion-marker", help="相对于作业输出目录的完成标记文件")
    parser.add_argument("--interval", type=float, default=30.0, help="轮询队列间隔秒数（默认 30）")
    parser.add_argument("--max-minutes", type=float, default=1440.0, help="监控最大存活分钟数")
    parser.add_argument("--delivery-timeout", type=float, default=None, help="单次回调投递超时秒数")
    parser.add_argument("--codex", default="codex", help="codex 可执行文件路径")
    parser.add_argument("--resume", action="store_true", help="Codex queue 追加 --resume")
    parser.add_argument("--dsh", default="dsh", help="dsh 可执行文件路径")
    parser.add_argument("--profile", default="headless", help="DSH 无头配置名")
    parser.add_argument("--agy", default="agy", help="agy 可执行文件路径")
    parser.add_argument("--model", help="AGY 回调使用的可选模型名")
    parser.add_argument(
        "--proxy",
        default=os.environ.get("PJOB_AGY_PROXY", "http://127.0.0.1:7890"),
        help="AGY 无头回调在环境缺少代理时的回退代理地址（设为空字符串可禁用）",
    )
    parser.add_argument("--cwd", help="DSH / AGY 回调使用的工作目录（默认自动推断）")
    parser.add_argument("--credentials-file", default="~/.dsh/.credentials.yaml")
    parser.add_argument("--no-credentials-file", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="仅打印将投递的回调而不写入状态")
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    default_target: Optional[str] = None,
) -> None:
    """命令行主入口。"""
    parser = build_parser(default_target=default_target)
    args = parser.parse_args(argv)
    db_path = Path(os.environ.get("PJOB_DB", DEFAULT_DB_PATH))
    monitor(db_path, args)


if __name__ == "__main__":
    main()
