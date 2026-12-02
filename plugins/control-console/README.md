# Control Console 主控协作台

本目录包含本机 MCP 适配器，以及 SQLite 工作包状态机的受控接线。启动时必须明确指定项目根目录和状态文件。`actor` 是调用者声明，不构成身份认证，因此服务只适合受信任的本机环境。

在发布根执行 `python scripts/configure_local.py --root <发布根>`，初始化本机配置。脚本只在 `var/` 下创建缺失文件；已有配置不会覆盖。初始看板和派发白名单为空，执行预算为 0，也不会创建执行授权指针。

初始化后，将生成的 `var/config/control-console.mcp.json` 作为本机 MCP 服务配置注册，并先核对里面的 Python 与发布根路径。只复制插件源码并不会自动安装或配置可运行的 MCP 服务。

看板发布入口为 `web-board/submit_progress.py`。看板角色白名单和可变状态分别位于 `var/config/board-bindings.json` 与 `var/board/`。`NAICONSOLES_BOARD_URL` 仅接受本机回环 HTTP 地址，默认发布地址为 `http://127.0.0.1:8768/api/progress`。

线程派发需要非空的明确白名单，以及用户显式配置的线程数据库和 Codex 可执行文件。受控执行需要单独配置 `.codex/workflow-execution.json`、精确任务绑定、服务配置和 hook policy。未配置时派发返回 `unconfigured`，执行服务不会启动。

反馈采集器依赖单独的本机服务，没有随本包提供；对应工具返回 `unconfigured`。本包不含业务工程源码、真实任务/账号/会话数据、凭据、claim 回执或运行日志。原生执行需要本机另行配置 Codex app-server；本候选没有验证该外部运行时。
