# 验证覆盖

## Windows 桌面 1.0.0 内测候选

### 本机交付

运行桌面单测后可用空工作库复验。创建任务时勾选「允许本机角色提交文本」，填入角色名和两条标准，在详情里提交第一份文本。验收人应看见身份自报提示与待验收状态。退回后安排补交，第二版在恢复领取前不应允许提交。恢复后再交一份文本，两条标准均关联原件 1，接受后检查详情与加密备份，第一版原件仍须保留。

旧任务、未勾选的任务、已领取或暂停中的任务不允许通过此入口提交。窗口开启后切换项目归属、暂停再恢复，旧确认都应失效。自动测试使用临时数据，未证明操作者身份。进程被强制终止时，原件有可能已经落盘而数据库尚未提交。请先核对任务历史和原件，程序不会覆盖同名文件。

### 从固定安装源构建

在 Windows x64 还原内测运行环境时，从 [Python 3.14.2 官方目录](https://www.python.org/ftp/python/3.14.2/amd64/) 取回 exe.msi、lib.msi、core.msi 和 tcltk.msi，按原文件名放在同一目录。脚本按 check_runtime_sources.py 中的固定 SHA-256 校验并只读提取，无需运行这些安装器。指定目录后，缺少或不匹配的文件会阻止构建。省略该变量时，沿用本机 CPython 3.14 x64 目录构建，发行检查仍会拦截清单与冻结版本不符的环境。

在源码根目录的 PowerShell 中，使用尚不存在的输出文件名。构建期间会使用临时安装、窗口与动态本机端口。检测到 Codex CLI 时还会在临时配置中检查注册、读取与断开。

~~~powershell
$env:NAICONSOLES_RUNTIME_MSI = (Resolve-Path ../python-msi).Path
python -X utf8 -B scripts/build_windows.py ../candidate.zip
python -X utf8 -B scripts/release_check.py ../candidate.zip
python -X utf8 -B scripts/check_runtime_sources.py ../candidate.zip $env:NAICONSOLES_RUNTIME_MSI --vc-signatures
~~~

可选的 VC 检查用 Windows 文件信任验证读取二进制内嵌签名，按同次验证的签名者和文件版本核对。信任查询仅用本机缓存，不能证明在线吊销状态。单个依赖的签名不能证明整个应用已签名。

### 安装、迁移和离线测试

先分别核对两个可信包。下面的旧包指带内置运行环境的 0.4.56。入口测试需要 pywin32，连接检查需要 Codex CLI，浏览器检查需要 Chrome 或 Edge。窗口测试期间请勿操作测试窗口。第一条命令在独立 Windows 桌面中运行真实的安装和迁移入口，覆盖旧解释器制作的加密备份。第二条检查升级、故障恢复、原生布局和浏览器。离线验收包仅供受控测试，普通使用请取应用包。

~~~powershell
python -X utf8 -B tests/windows_entry_smoke.py ../candidate.zip --previous ../old.zip --link
python -X utf8 -B tests/windows_upgrade_smoke.py ../old.zip ../candidate.zip --check-review --check-native --check-interrupt --check-browser
python -X utf8 -B tests/standalone_browser_smoke.py ../candidate.zip
python -X utf8 -B scripts/build_offline_qa.py ../old.zip ../candidate.zip ../offline-qa.zip
~~~

完整解压验收包，按 README.txt 运行 Check.cmd 和 CheckBrowser.cmd。用 scripts/check_qa_reports.py 传入同一对 ZIP 及本次报告，可核实报告之间的版本和步骤一致性。干净 Windows、双账户、登录态客户端、默认浏览器交接、混合 DPI 实机和对外分发条件需要各自的证据。

### 源码验证

在仓库根目录运行以下命令，分别检查桌面功能、安装与回滚、第三方文件清单及版本约束。测试使用系统 Python 和临时目录。内置 Python 的完整离线包另有运行库和许可验证。

~~~powershell
python -X utf8 -B -m unittest discover -s tests -v
python -X utf8 -B -m unittest discover -s plugins/control-console -p test_board_sync_diagnostics.py -v
~~~

源码清单 `SHA256SUMS` 按 Git 中的实际字节计算，包含除清单自身外的所有跟踪文件。在未转换换行符的源码归档根目录可用 `sha256sum -c SHA256SUMS` 核对。安装版的 `nai-release.json` 只覆盖安装所需的程序和运行环境，两个清单的范围不同。

在 Windows 本地生成源码归档时，Git 也可能根据 `core.autocrlf` 改写归档里的换行符。请在已提交的版本上使用以下命令。它只影响本次导出，保留本机 Git 设置。

~~~powershell
git -c core.autocrlf=false archive --format=zip --output=../NaiConsoles-source.zip HEAD
~~~

发布前应从新检出的源码复核第三方文件。`web-board/vendor/` 各文件按 `PROVENANCE.json` 锁定的原始字节保存。jKanban 的许可文件使用 CRLF，Dragula 的许可文件使用 LF。遇到不一致时先核对 Git 换行转换和实际文件，保留校验基准。

## 独立工作流与协作看板（早期测试记录）

本发布在 Windows / Python 3.14 / Node.js 环境进行本地合成验证；不访问生产任务库、现有组织看板、业务工程、QQ或模型服务。

```powershell
python -X utf8 -B scripts/demo_workflow.py
python -X utf8 -B -m unittest discover -s web-board/tests -v
node web-board/tests/test_board_state.js
```

演示脚本取得 submitted→running→result→accepted，接受前实际读取所写合成文本；临时状态自动回收。看板13项单测与七类JavaScript分类通过。临时loopback联测验证首页/API、合成提交与读回、运行态路径屏蔽和证据路径穿越保护，测试实例均结束。

核心验证命令：

```powershell
python -X utf8 -B -m unittest discover -s tests -v
python -X utf8 -B -m unittest discover -s tools/workflow-runtime -p "test_*.py" -v
```

## 同步诊断与旧 pending 快照合并

本轮便携回归使用全合成任务和临时 SQLite，不连接生产任务库、8768 看板或服务：

```powershell
python -X utf8 -B -m unittest discover -s plugins/control-console -p "test_board_sync_diagnostics.py" -v
python -X utf8 -B -m unittest discover -s tools/workflow-runtime -p "test_workflow_runtime.py" -v
```

变更响应的 `board_sync.state="processed"` 只说明同步检查已处理，仍须检查 `results[].state`；`board_binding_missing` 不代表看板已更新，也不会自动绑定或发布。状态机仅在替代快照结构完整、版本引用仍与当前任务一致且原发布结果确认为 `submitted` 时，才把兼容的旧 pending 子集标为 `superseded`。失败、未知、发送中、结构不完整、版本过期、范围冲突、更新快照不完整或任务集合有部分重叠时保留原状态。原任务行、旧 payload 与回执不被改写；幂等 `submitted` 重查只补做安全 coalescing，不重新发送或复制事件。 快照归并还要求新记录的recipient与payload.thread_id相同；缺少或不匹配时不会supersede旧pending。

Windows 本机计划任务恢复不由上述测试证明；本节仅覆盖同步诊断与状态机的合成逻辑。

便携契约7项、状态机/闭环/dispatcher41项、看板13项，共61项Python测试通过；另完成26个Python源的语法解析、10个JSON解析和5个JavaScript语法检查。配置测试覆盖已有文件保持、空白名单、零预算不构造执行器、MCP stdio工具列举及未配外部能力。

跨组件实际验证使用临时loopback服务和全合成绑定：状态机提交与接受分别经BoardSync→CLI→HTTP看板发布，API实际读回对应卡片及验收字段。测试进程实际结束，未接触正在运行的看板。首次联测发现默认运行目录不一致，修正后再发现新地址探测分支漏导入；修复并增加真实分支测试后，同一跨组件路径通过。单元通过不能代替这种接口验证，失败与修正未隐藏。测试在可丢弃状态目录进行；Python/JSON解析和JavaScript语法检查只说明语法覆盖，不等于真实外部能力可用。

未覆盖：真实Codex app-server/线程派发、模型后端与凭据、私有反馈采集、真实业务运行、浏览器视觉接受，以及非本次环境的跨平台安装。未启用后台服务/心跳，不发布公网网站。

## 定向恢复队列回归

后续增加了精确task_ids的队列恢复选择器。可从仓库根运行 `python -X utf8 -B tests/test_portable_contract.py`；当前11项覆盖便携配置/保护及精确白名单、同接收方无关和旧快照前置、最新匹配选择、默认兼容、schema/handler参数接线。原源目录的BoardSync/Server回归另覆盖非法和混合范围、非pending不重发。

本次未改业务运行时或看板状态机，不因发布重跑模型或业务服务。真实面板恢复、原API/页面交接与无关任务事实保持另在所属私有工作记录验证，真实任务数据、截图、绑定和日志不随包公开。

本批独立复验：公开候选workflow-runtime定向回归44项通过，portable合同11项通过。源BoardSync/BoardReadback/Server共Ran 35，34通过、1项既有跳过。新增反例确保不完整的当前任务投影不覆盖旧pending；新快照的身份绑定仍须完整，而旧pending可以是被新提交快照兼容覆盖的子集。状态健康复用同次单快照且只给安全错误分类。断网/异常输入验证使用可丢弃夹具，未故意停止生产服务。

## 任务计数、只读历史与接续复核

本批公开看板Python合成回归20项通过，另对原源目录7项合成用例独立复验。Node覆盖原七类、库存口径、同范围原接受、显式后续交接和泳道折叠文案；应用脚本语法通过。用例包括旧身份与当前任务键重叠、复核纠正原自报验收值、复核链、乱序多复核、验收四字段变化失效、自报伪proof、当前复核与岗位覆盖来源分开。关联任务采用当前已加载状态与已核交接，不把旧通用等待当当前动作。

真实采用另在所属私有记录完成：原API/页面的总量与筛选、历史只读详情、已完成/停止折叠、无数据、旧阶段到新阶段交接，以及一次真实工作流接受后的自动同步仍保留原范围复核与交接。加载新模块时使用原存储锁核数据字节不变；不通过清理任务底库或批量伪造接受来改变数量。真实任务、角色、截图和报告不随公开源码发布。


## 登录任务有限恢复器

本批补充的wrapper和任务状态工具使用随机loopback端口、临时目录及合成worker测试，不连接真实计划任务或服务：

```powershell
python -X utf8 -B -m unittest discover -s web-board/tests -p "test_board_*.py" -v
```

测试覆盖子进程非零退出后的有限重试、正常退出不重启、重试上限、重复wrapper锁、监听端口占用保护，以及显式任务名和Task XML契约。它不模拟或证明Windows计划任务自动重启；部署说明要求既有登录任务仍为唯一入口，包装器自身被终止时直到下一次该登录任务执行前不保证恢复。隔离测试通过不代表本机计划任务、端口或HTTP服务当前健康。
