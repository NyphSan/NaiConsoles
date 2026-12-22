# NaiConsoles · 本地主控协作台

NaiConsoles 把授权执行包、明确负责人、实际进展、结果验收和组织任务看板接到同一个本地工作流。仓库包含实际主控插件、SQLite 状态机、受控执行与同步依赖，以及原组织看板的便携源码。

## Windows 桌面版 1.0.0 · 内测候选

在可信的 Windows 电脑上，打开本机管理即可创建任务、提交一份文本、逐条核对标准，并在退回后继续补交。网页和 Codex 侧栏保持只读。内测包尚未公开分发。

首次尝试时，在「新建任务」里填写负责人角色名，勾选「允许本机角色提交文本」。确认创建后打开任务详情，负责人点击「提交文本」，填入角色名和正文。验收人核实来源后，在详情中点击「核对交付」。角色名由提交者自报，不能证明真实身份。已有任务与未勾选的任务沿用原工作流。

**从源码开始**。Windows 上准备 Python 3.11 或更高版本，需包含 Tk。首次体验建议在新的本地目录解压源码，运行下面两条命令完成初始化和检查。已有工作库请先阅读[备份和迁移说明](docs/desktop.md)，避免覆盖原配置。

~~~powershell
python -X utf8 -B scripts/configure_local.py --root .
python -X utf8 -B scripts/configure_local.py --root . --check
~~~

| 想做的事 | 从仓库根目录打开 |
| --- | --- |
| 管理项目、新建任务、提交文本、验收、备份 | [NaiConsoles.cmd](NaiConsoles.cmd) |
| 单独打开新建或验收窗口 | [NewTask.cmd](NewTask.cmd) 或 [ReviewTask.cmd](ReviewTask.cmd) |
| 查看任务、项目和岗位报告 | [OpenBoard.cmd](OpenBoard.cmd)，服务窗口需保持打开 |

桌面看板使用本机动态端口。重复打开同一目录的看板会复用原实例。网页和侧栏只读，任务操作在本机管理窗口完成。任务数和岗位报告数分别统计。内置运行环境版用户请按[桌面手册](docs/desktop.md)使用随包的 Install.cmd，源码树不含预装的 Python。

桌面安装版的 MCP 只开放 `workflow_list` 与 `workflow_status`。下文的完整插件、演示数据及固定端口用于开发和独立部署。旧登录任务若指向安装目录内的 `board_runner.py`，升级前请先核对路径。桌面安装版会移出该旧脚本，并且不会自动改写系统计划任务。

### 接入侧栏和美术审核插件

已有协作库时，推荐在原主控插件内提供全局侧栏。按[已有工作区的单插件接入](plugins/control-console/README.md#已有工作区的单插件接入)生成宿主配置，保留原服务和回执绑定。侧栏和本机网页按需读取同一任务库、岗位报告与美术审核集合。这个模式无需再次安装独立侧栏。

Windows 内置环境版可用 ConnectSidebar.cmd 仅注册「奈主控台」全局入口。已有完整工作流服务时建议选此方式，以免同名只读服务遮蔽原工具。连接使用当前安装的工作库，不自动导入其他协作库。断开仍用 Disconnect.cmd。

在本机管理的「插件」中启用美术审核，再点开侧栏或独立看板中的「插件」。[美术审核适配器](plugins/art-review/art_review.py) 仅在明确请求时访问固定回环服务，按集合显示含历史的可用数量、ACCEPT 和最终 Pass。原审核页处理看图和意见，原图、路径和评语不会进入插件响应。未配置时不会请求本机审核台。

## 开发与独立协作看板

仓库只附合成示例。`actor` 用于声明本地责任，身份认证由使用环境负责。

下载源码后，在**仓库根目录**执行。运行时只需 Python 标准库；本次验证环境为 Windows / Python 3.14。Node.js 用于可选的 JavaScript 检查，不需要 npm 安装或前端构建。

```powershell
python -X utf8 -B scripts/configure_local.py --root .
python -X utf8 -B scripts/configure_local.py --root . --check
python -X utf8 -B scripts/demo_workflow.py
python -X utf8 -B web-board/serve.py --port 8768
```

打开 <http://127.0.0.1:8768/>，按 Ctrl+C 停止。演示脚本只在可丢弃目录内运行“提交→领取→开始→受控写入→报告→读原件→接受”，不会启动模型、调用真实聊天或访问生产任务。看板包含七张明确合成卡，示例不是实际业务。

如果端口已被占用，不要结束未知服务。可改用一个空闲本机端口，例如 `--port 8769`，并在需要提交/读回看板的终端设置：

```powershell
$env:NAICONSOLES_BOARD_URL = "http://127.0.0.1:8769/api/progress"
```

首次配置只创建缺失的本机文件，保留已有配置。生成文件位于 `var/config/`、`var/board/` 与 `var/workflow.sqlite3`，均被 Git 忽略。默认角色与派发白名单为空，执行调用上限为零，也不会生成执行授权指针；初始化不等于允许实际执行。

## MCP 入口与本机接线

首次初始化生成只读桌面查询配置。已有配置会保留，请核对实际参数。将 **`var/config/control-console.mcp.json`** 作为你的本地 MCP 宿主配置入口；先检查其中 Python 可执行程序与安装根路径。需要指定 Python 时使用 `--python <本机可执行程序路径>`。配置文件只留本机，不提交到 Git。

开发完整插件时请保留仓库中的工具依赖。以下命令在源码目录直接启动 stdio 服务，权限与上面的只读桌面配置不同。

```powershell
python -X utf8 -B plugins/control-console/server.py --project-root . --state var/workflow.sqlite3 --board-bindings var/config/board-bindings.json
```

这条命令等待 MCP 输入，不会自行派业务。协议、CLI 与技能见 [插件说明](plugins/control-console/README.md) 和 [control-console 技能](plugins/control-console/skills/control-console/SKILL.md)。运行数据结构和具名验收见 [执行包约定](docs/ACCEPTANCE.md)。合成包见 [DEMO-001](docs/demo-package.md)。

真实角色与任务接线必须由本机所有者显式填写。看板演示提交见 [看板使用说明](web-board/README.md)；不要用合成 roles 覆盖已填好的本机 roles。

## 代码与数据目录

| 路径 | 内容 |
| --- | --- |
| `plugins/control-console/` | MCP、CLI、精确派发、看板同步与读回、执行控制、技能 |
| `tools/workflow-runtime/` | 状态机、事件/依赖、暂停与断点、受控执行与原生入口 |
| `tools/workflow-quality/` | 插件实际依赖的有限协调读取工具 |
| `web-board/` | 服务/提交/API、六类与待核派生规则、项目与负责人筛选、合成示例 |
| `config/*.example.json` | 明确合成模板，不是生产配置 |
| `var/` | 本机配置、SQLite、报告、收件箱、证据与锁；不进入发布 |

看板证据查看限制为其 `examples/evidence/`，不会把任意本机文件暴露给网页。真实证据查看与访问控制需按你的环境明确接线。

## 状态、验收与授权边界

看板提供未开始、进行中、受阻、待验收、已完成、已停止；缺证或冲突显示状态待核。执行状态、验收结论和授权停止分别保留，分类只是派生展示。领取、排队、报告结束或文件存在不单独证明实际推进或接受。工作流原接受者读原件后接受，工具不代替业务判断。

默认配置不会建立聊天、长期岗位、心跳或后台执行。派发需要显式任务白名单、当前线程数据库和本地 Codex 接口；原生执行还需要所有者配置 `.codex/workflow-execution.json`、匹配的非空任务绑定与可用的 Codex app-server。宿主/API兼容与授权要在本机验证。未配置时返回空闲或未配置，不自动放开保护。

独立私有反馈采集服务未随包提供，其入口明确返回未配置。模型服务、账号凭据、原生线程访问、第三方业务接口均不预配置。本机网页没有用户登录认证，只供可信本机 loopback 使用；本次没有公网部署或网站发布。

## 验证与限制

本次检查源码的 Python/JavaScript/JSON、配置初始化与保持、合成状态机闭环、看板单测和临时 loopback API 提交/读回。精确命令和覆盖见 [验证说明](docs/VALIDATION.md)。合成夹具只证明覆盖项，不代表真实模型调用、现有聊天唤醒、业务工程、跨平台或产品接受已经通过。

发布不包含原日志、SQLite、receipt、真实绑定、私聊群聊、长期记忆或原 Git 父历史；`var/` 和本机配置不能因被忽略就视为已经安全审查，发布仍须按显式文件清单检查。

尚未指定项目开源许可证；仓库可访问不等于额外许可授权。随包第三方组件的来源和许可文本保留在 `web-board/vendor/`，其独立许可不被此声明替代。

## 维护与Git交付

主控台每个有效更新批次，包括代码、看板、插件、可公开技能、说明及维护规则，完成必要验证和发布内容检查后，须正常提交并推送到 [NaiConsoles](https://github.com/NyphSan/NaiConsoles)，读回远端提交和实际文件，交付时附提交链接。仅本地修改或提交不算远端同步完成；临时编辑、状态观察无需空提交。

持续维护授权覆盖上述仓库同步，无需为同范围推送逐次重复确认；它不授权公开私有数据、修改业务目标或部署网站。遵守显式发布清单，真实聊天、身份绑定、凭据、任务状态库、私有日志、研究原始轨迹和业务作品不能发布，可复用方法和结论须先脱敏。

公开分支沿既有发布历史正常推进，不强推、不夹带私有仓库父历史；采用隔离发布index时也须保留原HEAD、index、origin及未提交修改。推送后核对远端commit、tree、文件清单和变更内容。同步失败须写明“更新已完成、Git待同步”，保留错误与恢复条件；传输结果未知先核远端，避免重复发送。

## 原看板恢复与任务接续

看板不可达时先核原监听、服务进程和启动入口；确认无实例后按快速开始中的原命令恢复，保留既有配置、数据和本机访问检查。按需运行不等于开机自启，不能从无监听推断此前崩溃原因。

恢复已有发布队列时，`workflow_board_flush`支持可选`task_ids`，要求精确等于一个既有配置绑定的完整任务集合。它核当前身份/白名单，筛选完整匹配的最新 pending，并按显式绑定批量派送到所有符合条件的岗位，避免只处理第一条任务而让其他职责停摆；省略选择器保持原行为。sending、submitted、unknown、failed不自动重发。当前运行时按岗位、接收方和相同的完整任务集合筛选，再取最新记录。状态查询涵盖各投递状态，数量仅代表所选样本。若本地配置已就绪但持久绑定缺失或不匹配，configured_pending 会显示 runtime_binding_missing 或 runtime_binding_mismatch。查询不补建绑定，不发送任务；`heartbeat_tick` 会在启用且有可执行任务时调用同一批量派送链。

生成新快照时，角色、执行者与验收者绑定仍须按显式配置完整匹配该快照的任务全集，且新记录recipient须与payload.thread_id相符。对旧pending则按兼容子集规则处理：只有更新快照确认为submitted，且旧项与当前任务事实在代数、范围、状态及任务引用上仍兼容时，才可在原事务内将被更新快照覆盖的旧子集标为superseded；旧payload与事件保留。该规则不要求旧pending也与新快照任务全集完全相同。失败、未知、发送中、结构不完整、版本过期、范围冲突、更新快照不完整、非子集或部分重叠均保留原状态。详见《验证说明》中的合成状态机覆盖。

`workflow_board_status`复用一次固定本机API快照，给出`api_health`、原接受者、队列安全摘要和`next_action`。计数是有界样本，不冒充全库总数；已被更新成功快照覆盖的历史失败单列，unknown/sending仍需原负责人核证。状态读取不启动服务、不派送、不重置业务进展钟，也不保证后台主动唤醒。

旧报告被API拒绝时保留失败，基于当前事实生成新的报告，不修改旧报告/ID或伪记成功。报告发布时刻与实际进展时间分开；仅刷新页面或恢复投递不算新业务动作。

用现有任务详情字段记录前代及接受范围、当前版本成果、未完动作、负责人、等待对象和恢复条件。同一任务沿稳定ID接续，原阶段接受与后续未完分别保留；独立接受者使用带`reviewed_report_id`的`board_review`核实具体范围，岗位自报不能替代接受。同步后须经HTTP及实际页面核对，不能以CLI成功冒称已展示。
