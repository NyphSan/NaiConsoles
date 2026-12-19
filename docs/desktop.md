# 奈主控台桌面版 1.0.0 · 内测候选

## Windows 内置运行环境版

完整解压后先阅读「使用说明.txt」。首次安装运行 Install.cmd，使用已有工作库时请选择原安装目录。内置版无需另装 Python。安装目录中的 NaiConsoles.cmd 打开本机管理，OpenBoard.cmd 打开只读概览。仅在可信本机使用。

可选的 Codex 接入需要本机 Codex CLI。已有协作插件时，请在解压目录中运行 ConnectSidebar.cmd，选择安装目录。它只连接「奈主控台」侧栏，保留现有的工作流工具。若同时需要注册桌面版只读查询，且没有同名服务，可改用 Connect.cmd。连接后重新启动客户端。升级、回退或卸载前请先备份，已连接的用户再运行 Disconnect.cmd 并退出客户端。独立使用可跳过连接步骤。

## 插件与本机美术审核

在本机管理窗口点击「插件」，勾选「启用本机美术审核插件」并保存。在奈主控台侧栏或独立看板进入「插件」，选择「查看集合」。首次读取需要等待本机审核台扫描。默认关闭，工作台和任务页面不会请求审核台。

插件读取本机 4317 端口上原审核台的集合摘要。统计包含历史版本，仅可用条目的 ACCEPT 和最终 Pass 计入各自列，两列可能重叠。请在原审核台查看作品、版本、来源和意见，并按原权限作出决定。若宿主未打开链接，可复制插件页底部的集合地址在本机浏览器打开。

插件本身不包含美术素材或审核服务，不启动生图，不提交评语或通过决定。未连接时，请检查原审核台是否已运行，再刷新插件页。启用选择保存在本机，不随备份迁移。

## 选择操作入口

在本机管理窗口按 F1 或点击「使用手册」，即可离线查看本手册。选择章节可直接跳转，按 Ctrl+F 输入关键词，再按回车逐处查找。按 Esc 关闭手册。章节末尾的「第三方声明」可离线阅读 Python 与 Windows 运行库、jKanban、Dragula 与依赖的随包原文。搜索 Additional Conditions 可定位 Windows 构建附加条件。

从安装目录打开 NaiConsoles.cmd，可新建任务、查看详情、验收和备份。网页和侧栏只用于查看。需要单独打开网页时，运行 OpenBoard.cmd，保留服务窗口，使用结束后关闭该窗口。同一 Windows 登录会话内再次运行同一安装的 OpenBoard.cmd，会在浏览器重新打开原看板，不增加监听端口。关闭原服务窗口后，已打开的网页保留上次读取的内容，点击刷新才会检测断线。再次运行即可启动新服务。

侧栏刷新读取工作流库任务（默认每页 25 条，支持 ID、负责人搜索与状态筛选）与岗位报告计数。浏览器首页的协作看板链接显示已同步的岗位报告，不将任务直接视为岗位报告。无任务时显示空列表。没有写入工作流、自动派发或恢复执行。未连接时保留上次结果并提示刷新。

## Windows 本机备份

工作库、配置、报告和证据需要独立文件。若提示存在硬链接，请先关闭相关程序并核对文件来源。不要将凭据复制进证据目录，也不要直接删除工作库文件。

在安装目录打开 NaiConsoles.cmd，按需要选择以下操作。备份与隔离恢复不会启动任务。

1. 点击「创建备份」，等到「备份已校验」提示出现，记下完整路径。
2. 点击「校验与预览」，选择包含 manifest 的备份目录。核对来源、任务数、报告数及证据数量。
3. 正常恢复时选择「备份后隔离恢复」，再选一次备份目录和用于保存明文的私有目录。核对解密目标后确认。程序会先备份当前工作库，失败即停止。
4. 原工作库损坏、无法先备份时才使用「仅解包到新目录」。此操作跳过当前库备份，请保留原目录。

两种恢复方式都会创建新的 Nai-Recovered- 开头的子目录，不会切换正在使用的工作库。要从备份建立可运行的新安装，请参阅下方「迁移到新安装」。

备份时先在内存中复制工作库并清除副本中的认领凭据，再写入临时文件。大型工作库需要额外内存，若备份失败请保留原库，释放内存后重试。

备份目录位于 var/backups。只复制通过校验的单份备份目录，保留其中所有文件。旧版本异常退出时可能留下含明文的临时目录，请勿整批复制 var/backups。使用 Windows 当前用户 DPAPI 加密，依赖原用户配置文件，不能作为跨电脑迁移包。校验及恢复过程会在本机临时解密数据，请仅在受信任的本机私有目录操作。异常退出后，工作库内的 .nai-backup- 临时目录、系统临时目录或恢复目标旁的 .nai-restore- 临时目录可能保留明文。请勿分享这些目录。恢复出的文件为明文，不能公开。不要运行恢复出的旧配置或直接覆盖运行中的数据库。

范围为 SQLite 在线快照（含库内敏感字段）、岗位与报告索引及报告、最多六项本机 JSON 配置和 var/evidence 下的普通证据文件。收件箱、外部工程、库外凭据目录、执行授权指针、旧插件与应用文件不随包恢复。出现写入变动或缺少已索引报告会停止创建。建议在任务空闲时备份。本机创建的任务还会核对原始任务包、负责人、交付目录、验收标准和当前补交版本的修订依据。若提示任务包与工作库不一致，请保留原库与备份，核对提示的任务编号，选择记录一致的备份。校验包含分块解密、全文件 SHA-256、SQLite 完整性、任务及事件计数和报告引用检查。尚未实现正式库切换。

## 项目关联

任务列表可按项目、状态和关键字组合筛选。项目计数统计全库，岗位报告另列，不参与工作流任务总数。仅精确匹配任务 ID、范围版本和执行包代次。变更范围或重新发包后，需核实新版本再登记。未关联的任务仍可检索。

在本机管理中选中一条任务，点击「调整项目」。输入新项目名称，或留空解除关联，再核对任务编号和目标项目。改绑后，任务可能不再出现在原项目中。切换到目标项目或「全部项目」即可查找。

关联保存在 var/config/task-projects.json，已纳入新建本机备份。登记不创建岗位绑定，不改变执行状态或批准权限。

## 新建任务（本机独立窗口）

在安装目录双击 NewTask.cmd。填写项目、目标、负责人、约束、验收标准及下一步，依赖使用已有任务 ID，每行一项。提交前逐项预览，返回修改不会提交。保存草稿会在 var 下写入当前用户的一份明文草稿，未纳入备份，请勿录入凭据。提交后草稿保留供核对。新任务请使用新 ID。

关闭有未保存修改的新建任务窗口时，可选择保存草稿、放弃修改或取消关闭。保存失败时窗口保留，损坏的草稿不会替换当前表单。程序异常退出无法触发关闭提示，请及时手动保存。重复提交相同任务不会重新关联项目。若任务已入库但项目关联失败，请在本机管理中选中该任务并使用「调整项目」。

创建者取自当前进程的 Windows 用户 SID，作为本次任务验收人，不能在表单中冒填他人。此机制只适用于可信本机，不提供独立的身份认证或防止同一账户下其他程序写入的保证，不适用于共享账号。现有工作流其他入口的 actor 仍是调用者声明。旧任务的验收人不变。

确认后生成本地 v1 工作包，交付范围限定为该包的 deliverables 目录。任务进入工作流并按现有规则生成待交接记录。窗口不会触发派发、领取或执行，不创建执行授权。项目关联是独立步骤。如已入库但关联失败，核对后用原表单和原用户重复提交可补齐缺失关联，不会覆盖其他项目。若结果未知先按任务 ID 查看实际状态。网页与侧栏刷新后可查看。此入口尚未包含结果验收。

## 从创建到交付一份文本

在可信设备的同一个 Windows 登录环境内，由不同人员分别承担负责人和验收人。负责人角色名是本机声明，系统不核实实际操作者。需要独立身份认证时，请保持本机角色提交关闭。

1. 验收人在「新建任务」里填写负责人角色名，勾选「允许本机角色提交文本」，核对预览后提交。此选项默认关闭，旧任务不变。草稿会保存该选择，读取后请再核对。
2. 在本机管理中双击任务。前置任务已验收、当前任务处于已提交且允许领取时，负责人点击「提交文本」，填入指定的角色名和正文。每版一份 UTF-8 纯文本，上限 512 KiB。请勿填写凭据。
3. 确认后，工作库在一次写事务中记录领取、开始、原件和提交。原件保存到本版交付目录中的 submission.txt，不能覆盖。只生成待验收记录，不会自动接受。提交窗口关闭前没有保存草稿的功能。遇到错误请先刷新详情，核对文件与历史后再决定下一步。
4. 验收人核实来源，点击「核对交付」。若有多条标准，请对每条填写原件编号 1。退回后按下文安排补交并恢复领取，再由负责人在新版本中提交。旧版本原件会保留。

只有创建时勾选的任务才有此入口。未勾选时，交付仍需通过已接入的工作流。浏览器和侧栏不能代替负责人提交。

## 本机文本验收

双击 ReviewTask.cmd。当前版本限 NewTask.cmd 创建、当前 Windows 用户作为验收人、首版或由本机「安排补交」生成的待验收任务。原有 master 字符串身份不会映射到 Windows 用户。界面直接显示交付目录内的 UTF-8 文本、摘要、验收标准和交付事件。不会调用外部程序打开文件。全部原件合计上限 512 KiB，不支持二进制和空文件。缺失、过大、摘要不匹配、链接或不支持的原件禁止接受。

核对原件后填写具体结论、勾选核验并确认接受。退回需填写缺口、依据和下一步，结果状态为受阻。接受或退回会通过既有工作流产生相关事件及可能的交接记录，不自动派发。确认时在工作流写事务中重新核验提交者身份、目标、交付事件和文件内容，再回读结论。异常时先查看任务历史，勿重复提交。文件系统没有随数据库事务加锁，验收期间不要并发修改文件。

在本机管理中选定项目后，暂停领取、恢复领取、撤销任务和安排补交会核对项目归属。确认期间任务移到其他项目时，原项目的操作会被拒绝。请刷新列表，在新项目重新核对。选择「全部项目」时，暂停、恢复与撤销按任务和验收人核对，不限制项目。

需要补交时，验收人在本机管理中选中已退回任务，点击「安排补交」。核对缺口、依据、下一步与新目录后确认。任务编号、原目标、约束和标准不变，版本递增。v2 仅允许写入 deliverables/revision-2，后续按版本递增。请保留前一版文件。项目关联会尝试沿用，岗位关联需重新核对。新版本初始暂停领取，确认准备就绪后手动恢复领取。此操作不会启动执行器或自动派发。普通受阻任务没有退回记录，不能使用此入口。

仅适用于可信本机。Windows 身份限制作用于本机窗口，没有改变其他入口基于调用者声明的权限模型。

## 工作台和本机管理

桌面插件与浏览器共用工作台、任务、岗位、系统四页。项目筛选影响工作台与任务列表，岗位为全局报告。任务页的「清除」会清空搜索、负责人和状态，回到当前项目第一页。要查看所有项目，请在顶部项目选择器中选择「全部项目」。焦点区优先展示待验收、受阻及最近更新的最多四条任务，统计覆盖当前项目全量任务。昼夜主题在当前页面内切换。系统页展示工作库、项目配置与岗位读取结果。浏览器和嵌入页面不直接启动程序。

从安装目录双击 NaiConsoles.cmd 打开本机管理。可新建、验收、修改选中任务的项目，或创建、校验和隔离恢复备份。先在预览中核对时间与数量。隔离恢复只写入新目录，不能替换当前工作库。未提供一键线上切换。

## 桌面后台生命周期

安装器会对照启用的 MCP 目录逐个核对插件文件。相同版本和内容再次安装时不重写缓存。相同版本但内容不同时先停止并要求提高版本号，避免覆盖正在使用的缓存。注册与核对成功后写入 var/desktop-release.json。发布标记仅通知受管看板重新加载本地程序，不用于执行任意命令。

从 0.4.2 起，桌面插件使用私有管道托管看板子进程。有效发布标记变化后重新启动看板，完成中的请求可先结束。异常退出在一分钟内最多重启三次，达到上限需重开宿主。多个会话下只有一个监听，其他进程等待端口。最后一个会话退出后释放端口。手动启动的独立服务和 0.4.2 之前的进程不支持此交接机制。首次迁移请完全退出后重新打开 ChatGPT。插件工具定义或桌面缓存的更新仍可能需要重开宿主。

安装成功与运行成功分开验证。/api/console 返回的 host_version 表示实际服务代码版本，instance 用于区分不同运行实例。旧版端口没有这两个字段。没有自动终止持有端口的程序。

## 本机写入权限

主控台网页和侧栏用于查看。本机管理请打开安装目录里的 NaiConsoles.cmd。调整项目时，当前 Windows 用户必须是任务指定的验收人。报告导入请走「绑定岗位」和「导入岗位报告」。桌面服务拒绝 HTTP 写入，旧脚本向桌面端口提交报告或同步收件箱会收到 403。旧协作看板在本机网页中仅供查看。

独立开发看板与桌面服务的权限不同。发布适配器要求目标明确声明支持报告提交，缺少该声明的旧看板不能作为自动发布目标。此声明只用于兼容性识别，不能证明对方身份。不要把本机服务暴露给其他设备或不受信任用户。

## 桌面安装版 MCP 权限

通过 Connect.cmd 接入的 control_console 只提供 workflow_list 和 workflow_status。前者按项目、状态、负责人或关键词分页查询，后者读取指定任务及历史。旧工具中的提交、领取、验收、恢复、派发、执行控制等操作不能通过桌面安装版 MCP 发起。安装目录中带有 nai-release.json 时，旧连接参数同样使用只读入口。升级前请断开并退出客户端，升级后重新连接。

此约束适用于桌面安装版及显式启用 --desktop-read-only 的进程。直接从源代码启动的独立开发适配器保留原有接口。请勿把开发适配器作为只读入口使用。

## 迁移到新安装

在本机管理中创建加密备份。用原 Windows 用户完整解压离线包，运行 Migrate.cmd，选择包含 manifest 的备份文件夹，再选择新安装的上级目录。核对预览及目标路径后确认。目标已存在时请选择其他上级目录。迁移完成后打开新目录的 NaiConsoles.cmd 核对任务、报告和证据。迁移以备份时间为准，不会持续同步两份工作库。

保留原安装与已有连接。新安装仅沿用配置目录中的任务项目关联。岗位与历史报告保留，旧岗位发布绑定不迁移。新安装重建本机 MCP 配置，重置执行服务、派发和控制器设置。隔离解包仍保留原配置明文供核对，请勿将解包目录直接当作新安装使用。切换时先在原安装断开连接，退出客户端，再运行 Connect.cmd 选择新安装目录并重开客户端。升级、卸载和回退时同样核对目标目录。此功能不支持跨 Windows 用户解密，也不会合并两份数据库。

### 多轮补交的备份核对

保留每轮交付的原件，包括已退回的文件。创建、校验和恢复备份时，本机任务按交付事件逐版核对文件大小和 SHA-256。预览的证据总数包含历史原件，按交付记录计数。发现历史文件缺失或内容变化时，本次备份或恢复会停止。请根据提示的任务和版本核对原件，保留之前的可用备份。恢复到其他目录后只核对备份内的副本，不依赖原安装路径。

### 任务详情与操作历史

打开任务详情，点击「复制 ID」。如果桌面端限制剪贴板写入，请按提示用 Ctrl+C 复制选中的编号。核对补交记录时，请对照当前版本与各次操作的版本。暂停、恢复和撤销分别显示。翻页时如果提示「操作历史已变化」，请重新读取最新记录，再从第一页核对。

### 从任务详情定位待验收交付

在任务详情点击「复制 ID」，打开本机验收窗口，点击「按 ID 定位」并粘贴编号。只匹配当前 Windows 用户名下待验收的任务。未找到时不会自动选中其他任务，请核对编号或从下拉框重新选择。点击「刷新」可以重读待验收列表与交付原件。切换或重读前若已有意见或已勾选核验，选择「否」可保留当前内容。刷新与定位均不会提交验收决定。

### 从本机管理进入验收

单选任务后点击「验收交付」会定位该任务。若任务不在你的待验收列表中，窗口保持空白，刷新继续查找原编号。可从下拉列表主动改选。多选时请先改为单选。未选择任务时，打开列表第一项。关闭验收窗口前如有未提交的意见或核验勾选，默认保留窗口，确认放弃才会关闭。意见不会自动保存到磁盘。

### 本机管理筛选

单选任务时，列表下方显示完整任务 ID，长编号优先显示末尾。在列表中按 Ctrl+I 全选编号，再按 Ctrl+C 复制。多选时只显示数量。

输入任务 ID 或负责人关键词后按回车或点击「查询」，可叠加项目和状态筛选。选择「待验收」后，单选目标再打开「验收交付」。验收窗口沿用打开时的项目，列表和按 ID 定位只显示该项目中由你验收的待验收任务。确认接受或退回时重新核对所属项目。改绑后请关闭窗口，切换到新项目重新核对。独立启动 ReviewTask.cmd 时按当前用户查看全部项目。每页 25 条，滚动条查看当页。编辑关键词时清空旧列表和选中项。翻页期间匹配顺序发生变化时自动回到第一页。「清除」保留项目，清空关键词和状态并返回第一页。项目配置损坏时，选定项目下不显示任务。主动切换到「全部项目」可查看全部任务，项目显示为「项目未知」。

### 工作台待恢复入口

刷新时，已领取或进行中且领取期限已过的任务也显示为待恢复。查询不会改写原记录。若确认期间领取期限有变化，请刷新重新核对。

当前项目有待恢复任务时，工作台单列数量。点击进入待恢复列表，保留项目并清除关键词和负责人筛选。请先核对上次执行记录与已有产物。入口只查询，不会重新执行任务。

在本机管理中选中待恢复任务，指定验收人确认原工作库已停止执行、核对已有产物后，点击「收回并暂停」，填写原因并确认。任务回到已提交，保留版本与文件，暂停领取。此操作只改变当前工作库，无法终止其他副本中的进程。确需重新领取时，另行点击「恢复领取」。

首页焦点优先展示待验收、受阻、待恢复任务，其余按最近更新时间排列。

### 最近交付与验收

工作台按当前项目展示最近五条交付提交、退回和验收通过记录。点击记录打开任务详情。安排补交后，上一版记录仍可在操作历史中查看。这里只显示系统事件，不核验文件当前内容。请在本机验收窗口核对原件。

### 查看前置任务

详情里显示直接前置任务的已验收数和总数。点击编号可查看对应任务，再点击「返回」逐层回到原任务。返回时重新读取该任务的最新一页历史。未找到的编号和当前路径中的循环依赖不可点击。版本变化时请关闭详情后刷新。前置任务全部验收也不会自动启动执行。

### 桌面协作看板的可见内容

浏览器中的岗位卡片会显示标题、目标、进度、依赖、阻塞、下一步、报告与验收摘要、证据标签等信息。请勿把口令、密钥或不宜展示的路径写入这些字段。页面不会自动识别或遮盖正文中的敏感内容。

只读查询在验收人、实际接受者和历史操作人字段中隐藏 Windows 账户编号。角色标签仅供查看，授权和审计仍使用原始身份。请勿在任务编号或自由文本中填写敏感信息。

桌面看板不传出独立的线程 ID 字段、证据路径和未列入展示范围的自定义字段。查看完整证据请核对原始报告。验收复核在生成页面摘要之前使用完整记录比对。旧版按线程保存的卡片排序不会沿用，首次使用新版后可重新排序。已有浏览器缓存不会自动清除。

### 岗位报告恢复校验

从 0.4.11 起，创建备份、预览和恢复都会将岗位任务与本机保存的报告原件比对。若提示岗位任务或索引不一致，请保留当前工作库和备份，选取其他可验证的备份到新目录核对。旧包中缺少必要索引字段也可能被拒绝。不要直接修改原报告。校验范围包括验收字段和证据引用，外部工程文件仍需独立保管。

### 提交后定位任务

从本机管理打开「新建任务」并确认提交后，先阅读回读结果。选择「是」关闭表单并清除原筛选，按任务 ID 查询并选中对应行。选择「否」留在表单。单独启动新建窗口时仅显示回读结果。关键字完全匹配任务 ID（含大小写）时，该行优先显示，其余结果仍按更新时间排列。若定位失败，请刷新并核查原任务，避免重复提交。

### 本机详情与验收

提交后选择返回管理列表，会同时打开详情。已有任务可选中一行按回车、双击或点击「任务详情」。详情按打开时的任务编号读取，切换列表选择不会改变已打开的窗口。点击「刷新详情」读取当前版本，「更早记录」每次追加最多 25 条历史。任务包校验通过后，指定验收人可查看目标、约束、验收标准、写入范围和下一步。待验收时点击「核对交付」进入原件核验窗口，仍须独立核对并确认。状态或版本变化时请先刷新。按 Esc 关闭详情。

系统页展开「分享脱敏诊断」可预览并复制连接状态、版本和各项读取结果。浏览器拒绝自动复制时按 Ctrl+C 手动复制已选文字。

### 详情里的验收意见与历史

任务退回后，本机指定验收人可以查看当前交付对应的原因、依据和补交要求。验收通过后显示与验收事件一致的意见。记录不一致时请先核查。点击「更早记录」会滚动到新加载的一段。翻页期间若任务发生变化，窗口将清空旧内容，请选择「刷新详情」。

### 逐项关联验收原件

在验收窗口先阅读编号原件。如果只有一条标准和一份原件，接受时自动关联。其他情况在每条标准下填写对应编号，例如 2 或 1，2。编号从 1 开始，同一标准不能重复填写同一个编号。全部标准均通过且核对过全部原件后，再勾选确认，填写结论并接受。有任何不通过项请退回，写明缺口、依据和下一步，无需填写编号。

本机详情可查看每条通过标准对应的相对文件名。旧记录没有关联时不会推测。验收记录反映确认当时的判断，核对当前磁盘文件的完整性请使用备份校验。

### 旧备份缺少发版任务文档
若提示缺少发版任务文档，请保留原备份，选择另一个包含文档的备份。若原工作库及对应文档仍在，可在新版本机管理中另建并校验当前备份。新备份记录的是当前状态，不能还原缺失文档的历史版本。不要把同名文档塞入旧备份或改写清单。

## 第三方声明 · expat 2.7.3

Copyright (c) 1998-2000 Thai Open Source Software Center Ltd and Clark Cooper
Copyright (c) 2001-2022 Expat maintainers

Permission is hereby granted, free of charge, to any person obtaining
a copy of this software and associated documentation files (the
"Software"), to deal in the Software without restriction, including
without limitation the rights to use, copy, modify, merge, publish,
distribute, sublicense, and/or sell copies of the Software, and to
permit persons to whom the Software is furnished to do so, subject to
the following conditions:

The above copyright notice and this permission notice shall be included
in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,
TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

## 第三方声明 · mpdecimal 4.0.0

Copyright (c) 2008-2024 Stefan Krah. All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions
are met:

1. Redistributions of source code must retain the above copyright
   notice, this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright
   notice, this list of conditions and the following disclaimer in the
   documentation and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE AUTHOR AND CONTRIBUTORS ``AS IS'' AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
ARE DISCLAIMED.  IN NO EVENT SHALL THE AUTHOR OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS
OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION)
HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY
OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF
SUCH DAMAGE.

## 第三方声明 · zlib-ng 2.2.4

(C) 1995-2024 Jean-loup Gailly and Mark Adler

This software is provided 'as-is', without any express or implied
warranty. In no event will the authors be held liable for any damages
arising from the use of this software.

Permission is granted to anyone to use this software for any purpose,
including commercial applications, and to alter it and redistribute it
freely, subject to the following restrictions:

1. The origin of this software must not be misrepresented; you must not
   claim that you wrote the original software. If you use this software
   in a product, an acknowledgment in the product documentation would be
   appreciated but is not required.

2. Altered source versions must be plainly marked as such, and must not be
   misrepresented as being the original software.

3. This notice may not be removed or altered from any source distribution.

## 第三方声明 · zlib 1.3.1

Copyright notice:

 (C) 1995-2022 Jean-loup Gailly and Mark Adler

  This software is provided 'as-is', without any express or implied
  warranty.  In no event will the authors be held liable for any damages
  arising from the use of this software.

  Permission is granted to anyone to use this software for any purpose,
  including commercial applications, and to alter it and redistribute it
  freely, subject to the following restrictions:

  1. The origin of this software must not be misrepresented; you must not
     claim that you wrote the original software. If you use this software
     in a product, an acknowledgment in the product documentation would be
     appreciated but is not required.
  2. Altered source versions must be plainly marked as such, and must not be
     misrepresented as being the original software.
  3. This notice may not be removed or altered from any source distribution.

  Jean-loup Gailly        Mark Adler
  jloup@gzip.org          madler@alumni.caltech.edu
