# 奈主控台 1.0.0

## 已有工作区的单插件接入

若已在使用协作插件，沿用它的市场名和插件名，在原插件的宿主配置中同时声明协作服务和全局入口。客户端的原始 .mcp.json 继续用于回执绑定。宿主另用生成的 host.mcp.json，避免把脚本路径里的占位符原样交给 Python。

在源码根执行下列 PowerShell 命令。将变量指向原插件目录、原工作区内含 roles.json 与 progress/current.json 的看板目录。原服务的工作目录应是项目根，--state 应指向已有的 SQLite 文件。命令会拒绝覆盖目标文件。

```powershell
python -B scripts/workspace_config.py --client-config "$plugin/.mcp.json" --board "$board" --output "$plugin/host.mcp.json"
```

核对两个服务使用同一工作库，保留原协作服务的读写标志和白名单。在原插件的 .codex-plugin/plugin.json 中设置 `"mcpServers": "./host.mcp.json"`，版本为 1.0.0。先在临时配置中核对工具与入口，再更新原同名插件。已注册独立侧栏时先用对应安装的 Disconnect.cmd 断开，避免两个全局入口。不要把生成的私有配置、任务或本机路径提交到仓库。

工作区侧栏通过只读连接查询原任务库，按岗位及线程匹配岗位报告。未提供项目映射时显示「未关联」。网页仅显示摘要与历史，操作回到原任务。可在源码根的 var/config/art-review.json 写入 `{"enabled":true}` 以启用本机审核集合。未启用时不会访问审核台。独立打开相同页面时，使用生成的 nai_sidebar_preview 命令并在参数末尾追加 --browser。

### 随桌面宿主加载固定本机地址

Windows 上可以让现有主控插件同时提供一个只读本机地址，例如 `http://127.0.0.1:12816/`。首次配置时，给上面的生成命令加上 `--background-port 12816 --windows-task`。已有配置时先生成到未占用的路径，对照两个服务的工作目录和原库绑定后再切换。省略两项参数时沿用单独的侧栏，不自动启动网页。

在安装插件前，使用生成的配置为当前 Windows 用户登记一次按需任务。下面的 `$configFile` 指向已核对的宿主配置。需要同一 Python 环境下的 pythonw.exe。

```powershell
$view = (Get-Content -LiteralPath $configFile -Raw -Encoding utf8 | ConvertFrom-Json).mcpServers.nai_sidebar_preview
$viewArgs = @($view.args)
Push-Location -LiteralPath $view.cwd
try {
    & $view.command @viewArgs --register-listener
} finally {
    Pop-Location
}
```

登记不会打开网页。桌面宿主加载插件时请求运行任务，后台进程跟随首次启动它的宿主，关闭某个对话不会结束网页。它用当前用户的普通权限运行，没有开机、登录或定时触发器。仅监听 127.0.0.1，适用于受信任的个人电脑。本机进程可以访问只读任务摘要。已有其他服务占用端口时，不改端口、不接管对方，侧栏继续通过原协议读取。

验收时在相同宿主中打开侧栏、访问固定网址，核对任务、岗位与审核集合。只退出一个对话后网页应仍可用。宿主完全退出时监听释放，下次加载插件重新启动。若同时打开多个独立宿主，首个宿主退出后，其余宿主可能需要重新加载插件。停用时在原路径执行同样的命令，将 --register-listener 换成 --unregister-listener，再撤下两项启动参数并更新同名插件。请在移动安装目录或换端口之前完成这一步。

## 新工作区初始化

本目录包含本机 MCP 适配器，以及 SQLite 工作包状态机的受控接线。启动时必须明确指定项目根目录和状态文件。`actor` 是调用者声明，不构成身份认证，因此服务只适合受信任的本机环境。

在发布根执行 `python scripts/configure_local.py --root <发布根>`，初始化本机配置。脚本只在 `var/` 下创建缺失文件；已有配置不会覆盖。初始看板和派发白名单为空，执行预算为 0，也不会创建执行授权指针。

初始化后，将生成的 `var/config/control-console.mcp.json` 作为本机 MCP 服务配置注册，并先核对里面的 Python 与发布根路径。只复制插件源码并不会自动安装或配置可运行的 MCP 服务。

看板发布入口为 `web-board/submit_progress.py`。看板角色白名单和可变状态分别位于 `var/config/board-bindings.json` 与 `var/board/`。`NAICONSOLES_BOARD_URL` 仅接受本机回环 HTTP 地址，默认发布地址为 `http://127.0.0.1:8768/api/progress`。

线程派发需要非空的明确白名单，以及用户显式配置的线程数据库和 Codex 可执行文件。受控执行需要单独配置 `.codex/workflow-execution.json`、精确任务绑定、服务配置和 hook policy。未配置时派发返回 `unconfigured`，执行服务不会启动。

反馈采集器依赖单独的本机服务，没有随本包提供；对应工具返回 `unconfigured`。本包不含业务工程源码、真实任务/账号/会话数据、凭据、claim 回执或运行日志。原生执行需要本机另行配置 Codex app-server；本候选没有验证该外部运行时。

## 同步结果与未绑定诊断

工作流变更返回的 `board_sync.state="processed"` 只表示同步检查已处理；它不证明看板已收到更新。应检查 `board_sync.results[]` 中每个结果的 `state`。例如 `board_binding_missing` 表示变更任务不在显式绑定白名单中。可用时结果会附上当前任务的 scope、worker、acceptor，供原负责人核对；诊断不会自动绑定、发布或重写既有绑定。

`pending_binding`、`mixed_acceptors` 或 `invalid_role_thread` 也需要按结果项处理，不应把外层 `processed` 当作成功投递。`actor`、worker、acceptor 都是工作流中的显式声明字段，不是登录身份认证；程序不会根据显示名称或自我描述推断岗位或改动绑定。缺少明确授权时保持绑定不变，由任务所有者决定后续处理。

## 同时核对多个岗位

在源代码模式的 MCP 调用 `workflow_board_overview`，例如传入 `{"task_ids":["demo-parent","demo-design","demo-build"]}`。Windows 安装版保持原有两个只读查询。新接口可一次指定 1 至 100 个互异的 ID。它逐组校验已配置的角色、线程、执行者及验收人，按请求顺序用同一次本机 HTTP 快照比对状态、范围版本与任务代次。没有有效范围时不请求看板。只返回所选项的核对状态和必要的工作流字段，不包含正文、人员身份、回执和其他任务。

只有全部 `matched` 才返回 `ok`。出现 `partial` 时，按条目处理。缺少绑定或身份不符为 `unbound`，缺行是 `missing`，重复是 `ambiguous`，读取失败是 `unavailable`。匹配只说明这些字段一致，任务本身仍可能处于待执行或受阻状态。单岗位正文仍用 `workflow_board_readback`。

对已核实身份且能唯一定位的记录，`stale` 和 `unverified` 会附带 `differences`。例如同一岗位先汇报甲、乙，再单独更新乙，甲可能显示 `["not_in_latest_report"]`。这说明最新报告未覆盖甲，保留的三个字段仍一致。甲保持 `stale`，可先检查这次汇报的范围，无需据此重派任务。

- `workflow_status`、`scope_version`、`package_generation` 分别表示状态、范围版本、代次与工作流不符，可与未覆盖原因同时出现。输出只给字段名，无法凭差异判断哪一侧更新。
- `invalid_coverage` 表示已提供的未覆盖标志不是布尔值。旧报告可省略该标志。其他 `invalid_` 前缀标识缺失或格式不可核对的字段。存在这些问题时返回 `unverified`，已明确未覆盖的任务仍保留 `stale` 和全部原因。

若新执行线程原先汇报过其他验收人的任务，变更诊断会提示 reporting_thread_has_other_acceptor。执行者在其他组有不同验收人时提示 `worker_has_other_acceptor`。保留原登记，按独立授权范围处理发布。只读核对允许同一已配置角色下显式列明多个验收人，会标注 `mixed_acceptors`。合并写入仍被拒绝。请勿为了检查而把两套发布范围写进正在使用的自动发布绑定。
### 显式维护看板绑定

`board_sync.py` 不会根据新任务自动推断岗位绑定。任务创建后出现
`board_binding_missing` 时，先核对任务的 `role`、`thread_id`、`worker` 和
`acceptor`，再用 `maintain_bindings.py` 只向已有的精确岗位/线程绑定追加任务。
该命令拒绝缺失绑定、重复任务、身份错配和空任务，并以临时文件、`fsync`、
`os.replace` 原子更新。它不会删除旧任务、覆盖其他绑定或触发任务发布。

```powershell
python -X utf8 -B plugins/control-console/maintain_bindings.py `
  --bindings var/config/board-bindings.json `
  --role "主控" `
  --thread-id "<existing-thread-id>" `
  --tasks path/to/exact-tasks.json `
  --expected-worker "thread:<worker-id>" `
  --expected-acceptor "thread:<acceptor-id>"
```

`exact-tasks.json` 必须是明确的 `{task_id, worker, acceptor}` 数组。维护完成后，
再用 `workflow_board_status` 和原看板读回核对，不能把配置文件写成功当成任务已发布。

### 用户控制的持续推进心跳

持续推进心跳属于主控台策略，外部调度器只负责按时间唤醒，不拥有任务选择权。
默认策略是关闭，配置文件为 `var/config/heartbeat-policy.json`。通过 MCP
工具 `heartbeat_policy` 读取或修改启用状态和间隔：

```json
{"action":"set","enabled":true,"interval_seconds":600,"actor":"local-owner"}
```

间隔范围为 60 秒到 86400 秒，写入采用临时文件、`fsync` 和原子替换。停用时：

```json
{"action":"set","enabled":false,"actor":"local-owner"}
```

`heartbeat_tick` 读取当前策略和完整任务看板，返回全部可执行任务，并向显式绑定的岗位批量派送；
看板没有可执行任务时才返回 `optimization_review`。它不会创建新线程或越过白名单，
派送结果仍需按真实线程的 claim/start/progress 核验，`queued` 不是执行证明。真正的执行、
失败记录和验收仍沿现有 Workflow 状态机。
其中 `submitted`、`ready`、`running`、`blocked` 属于可继续处理的状态，`result` 表示结果已经提交、
只等待独立验收，不会阻塞心跳去推进其他可执行任务。只有看板没有这些可执行状态时，才会进入优化检查。
## 岗位主动提案

岗位在执行已有任务之外，可以通过 `workflow_propose_package` 提交功能需求、Bug、优化或跟进提案。提案会进入 `proposed`，显示在看板的“待主责确认”区域，但不会直接领取、写入或派送。

提案中指定的 `acceptor` 需要调用 `workflow_promote_proposal`。确认后，提案才会创建普通 `submitted` 工作包，由心跳和既有绑定规则派送。`workflow_reject_proposal` 会保留拒绝原因，不删除提案。

这条路径解决岗位只能执行、不能反馈新工作的问题，同时保留主责对新需求和 Bug 的确认权。
