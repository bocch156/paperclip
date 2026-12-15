#!/usr/bin/env python3
"""Idempotently initialize the 3-tier multi-agent team on a local Paperclip instance."""

import argparse
import json
import os
from pathlib import Path
import shutil
import urllib.error
import urllib.request


def api_request(base_url, method, path, payload=None, timeout=20):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {err}") from exc


def main():
    home = Path.home()
    default_roles = Path(__file__).resolve().parent.parent / "roles"

    parser = argparse.ArgumentParser(description="Initialize 3-tier Agent Team in Paperclip")
    parser.add_argument("--api-url", default="http://127.0.0.1:3100/api")
    parser.add_argument("--company-name", default="Research Lab")
    parser.add_argument("--workspace-cwd", default=str(home / "codes"))
    parser.add_argument("--roles-dir", default=str(default_roles))
    parser.add_argument("--agy-bin", default=shutil.which("agy") or str(home / ".local/bin/agy"))
    parser.add_argument("--codex-bin", default=shutil.which("codex") or "codex")
    parser.add_argument("--dsh-bin", default=shutil.which("dsh") or "dsh")
    args = parser.parse_args()

    roles_dir = Path(args.roles_dir).resolve()

    _, companies = api_request(args.api_url, "GET", "/companies")
    company = next((c for c in companies if c.get("name") == args.company_name), None)
    if not company:
        _, company = api_request(args.api_url, "POST", "/companies", {
            "name": args.company_name,
            "description": "面向科研任务的多 Agent 协作团队（AGY 科研领导者 -> Codex 执行主管与核心研发 -> DSH 实验管理工程师）",
        })
    cid = company["id"]
    print(f"Company: {cid} ({company['name']})")

    _, existing_agents = api_request(args.api_url, "GET", f"/companies/{cid}/agents")
    by_name = {a["name"]: a for a in existing_agents}

    def ensure_agent(name, payload):
        if name in by_name:
            print(f"Agent exists: {name} ({by_name[name]['id']})")
            return by_name[name]
        _, created = api_request(args.api_url, "POST", f"/companies/{cid}/agents", payload)
        print(f"Agent created: {name} ({created['id']}, {created.get('adapterType')})")
        return created

    leader = ensure_agent("Antigravity-Leader", {
        "name": "Antigravity-Leader",
        "role": "ceo",
        "title": "Research Lead (AGY)",
        "capabilities": "科研方向规划、任务拆解、可靠进展审阅与向上汇报；遇超出能力边界及时沟通决策",
        "adapterType": "agy_local",
        "adapterConfig": {
            "command": args.agy_bin,
            "cwd": args.workspace_cwd,
            "dangerouslySkipPermissions": True,
            "instructionsFilePath": str(roles_dir / "leader-agy.md"),
            "timeoutSec": 900,
        },
        "runtimeConfig": {
            "heartbeat": {"enabled": False, "intervalSec": 3600, "wakeOnDemand": True}
        },
    })

    manager = ensure_agent("Codex-Manager", {
        "name": "Codex-Manager",
        "role": "cto",
        "title": "Execution Manager & Core Dev (Codex)",
        "reportsTo": leader["id"],
        "capabilities": "主导核心算法与主干代码编程、实验方案设计与迭代；统筹 DSH 跑实验，获可靠进展后向 AGY 汇报",
        "adapterType": "codex_local",
        "adapterConfig": {
            "engine": "cli",
            "command": args.codex_bin,
            "cwd": args.workspace_cwd,
            "dangerouslyBypassApprovalsAndSandbox": True,
            "instructionsFilePath": str(roles_dir / "manager-codex.md"),
            "timeoutSec": 900,
        },
        "runtimeConfig": {
            "heartbeat": {"enabled": False, "intervalSec": 3600, "wakeOnDemand": True}
        },
    })

    ensure_agent("DSH-Engineer", {
        "name": "DSH-Engineer",
        "role": "engineer",
        "title": "Experiment Manager (DSH)",
        "reportsTo": manager["id"],
        "capabilities": "科研实验管理（pjob 提交监控、日志回执核对、指标整理与 EXPERIMENTS.md 记录），向 Codex 汇报反馈；遇超能力问题及时上报",
        "adapterType": "dsh_local",
        "adapterConfig": {
            "command": args.dsh_bin,
            "profile": "headless",
            "approvalPolicy": "never",
            "permissionMode": "danger-full-access",
            "cwd": args.workspace_cwd,
            "instructionsFilePath": str(roles_dir / "engineer-dsh.md"),
            "timeoutSec": 900,
        },
        "runtimeConfig": {
            "heartbeat": {"enabled": False, "intervalSec": 3600, "wakeOnDemand": True}
        },
    })


if __name__ == "__main__":
    main()
