# Personal Multi-Agent Workbench (Headless Linux / Cluster)

基于本 Fork 仓库定制的无 Docker、无 sudo、无图形界面科研多 Agent 团队工作台，将本地三个 CLI Agent 串联为分层科研与实验闭环：

```
Human (WebUI via SSH tunnel)
  └─ Antigravity-Leader (CEO / Research Lead, agy_local)         — 科研方向规划、审阅可靠进展、向用户汇报
       └─ Codex-Manager (CTO / Core Dev & Manager, codex_local)  — 主导核心代码编程、设计并迭代实验方案
            └─ DSH-Engineer (Experiment Manager, dsh_local)      — 管理实验执行与监控、采集反馈并汇报
```

## 目录结构

- `adapters/agy-local/`：Google Antigravity CLI (`agy`) 外置适配器插件（含 `stream-json` 解析、会话续接、headless keyring 兼容与 WebUI 日志解析器）
- `adapters/dsh-local/`：DeepSeek Harness (`dsh --profile headless --json`) 外置适配器插件（含 stdin 传参、凭据自动加载、token 统计、会话续接与 WebUI 日志解析器）
- `roles/`：三层团队角色说明模板（`leader-agy.md`、`manager-codex.md`、`engineer-dsh.md`）
- `systemd/paperclip.service.example`：用户态 `systemd --user` 常驻服务模板（监听 `127.0.0.1:3100`）
- `scripts/paperclip-restart`：服务重启与健康检查脚本
- `scripts/init-team.py`：幂等初始化三层组织架构脚本

## 快速复用与二次开发

1. **注册外置适配器**：在 `~/.paperclip/adapter-plugins.json` 中指向 `adapters/agy-local` 与 `adapters/dsh-local` 的绝对路径。
2. **启动常驻服务**：参考 `systemd/paperclip.service.example` 配置 `~/.config/systemd/user/paperclip.service` 并启用。
3. **打开 WebUI（SSH 隧道）**：
   ```bash
   ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:3100:127.0.0.1:3100 <USER>@<MANAGE_HOST>
   ```
   浏览器打开 `http://127.0.0.1:3100/`。
4. **初始化团队**：
   ```bash
   python3 workbench/scripts/init-team.py
   ```

## 同步上游更新

```bash
git fetch upstream
git merge upstream/master
```

所有工作台定制文件集中在 `workbench/` 目录，与上游源码保持隔离，后续自定义 WebUI/服务端或拉取上游更新都很方便。
