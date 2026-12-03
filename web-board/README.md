# 本地组织看板（源码快照）

这是 NaiConsoles 仓库的可复用看板组件候选。它展示六种派生状态：未开始、进行中、受阻、待验收、已完成、已停止；状态依据冲突或缺失时显示“状态待核”。项目和实际主责可筛选，执行状态、验收结果、授权停止分别保留。

## 本地运行

需要 Python 3.10 或更新版本；运行时仅用 Python 标准库，无需安装第三方 Python 包。浏览器脚本随仓库提供，不依赖 CDN。

```powershell
python -X utf8 -B web-board/serve.py --port 8768
```

打开 <http://127.0.0.1:8768/>。服务仅绑定 loopback，不会开公网或建立后台任务。Ctrl+C 停止。不要在生产机器上直接以真实 roles/inbox 数据覆盖本仓库示例。

以下命令均从仓库根目录执行。状态数据和角色映射在仓库根 `var/board/`：`roles.json`、`progress/current.json`、`progress/reports/`、`inbox/`。新检出时缺少 `roles.json` 会按零角色/空进度处理。需要演示提交时运行：

```powershell
New-Item -ItemType Directory -Force .\var\board
Copy-Item .\web-board\examples\roles.json .\var\board\roles.json
```

真实部署由仓库根 `configure_local.py` 准备根 `var/config/` 配置；看板自己的角色与进度数据仍位于根 `var/board/`。这份源码快照不提供身份认证或账号绑定。

提交示例：

```powershell
python -X utf8 -B web-board/submit_progress.py --file .\web-board\tests\fixtures\progress-report.json --url http://127.0.0.1:8768/api/progress
```

此文件只用于隔离演示。网页的“导入岗位 JSON”向本机同源 API 提交；“同步收件箱”仅在用户明确点击后读取 `var/board/inbox/`。CLI 支持显式 `--url`，也支持 loopback `NAICONSOLES_BOARD_URL` 环境变量（缺省为 `http://127.0.0.1:8768/api/progress`）。运行时 JSON 和锁文件均不通过静态网页路由公开。证据查看仅允许 `examples/evidence/` 中的相对路径文件。

## 状态与数据边界

六类是只读派生展示，不回写任务事实。已交付但缺少指定验收证据归“待验收”；自报完成不会自动成为已完成。明确暂停/取消/终止优先于 active/running，页面显示已停止，并保留停止类型、原因和进度。等待类必须包含具体阻塞或依赖；不够判定时归“状态待核”。最后实际进展只使用明确动作与动作时间字段，不使用接收、刷新等元数据。

`board-data.js` 是全新合成的七卡演示数据，不含原组织卡片。`tests/fixtures/` 也只含虚构角色和示例提交。发布清单不包括生产 roles、岗位进度、真实看板快照、inbox/outbox/events、工作日志、claim receipt、数据库或任务证据。此处是可审阅源码快照，不包含原任务证据，也不表示连接原 8768 服务或真实任务数据。

## 目录约定

- `serve.py`、`progress_store.py`、`submit_progress.py`：本地 Python 服务及按需进度提交。
- `app.js`、`board-state.js`、`index.html`、`styles.css`：筛选、分类、详情和看板 UI。
- `vendor/`：jKanban 固定版本文件及来源/许可证文本，见 `vendor/PROVENANCE.json`。
- `examples/roles.json`：合成身份映射；演示时复制到运行时路径。
- `var/board/`：运行时状态、报告和收件箱，不作为发布源码内容。

看板组件本身不提供自动后台同步、外网发布、用户认证或组织目录接线。主控台仓库根 `configure_local.py` 负责生成根 `var/config/` 配置，无需另建初始化框架；看板运行数据仍按上文约定留在根 `var/board/`。真实环境的访问控制由集成方配置。


## 总量、筛选与历史记录

岗位回报组数是已接线岗位的覆盖量，不是任务量。页面分别展示当前绑定岗位任务、组织卡、当前筛选结果及历史记录；已完成与已停止列折叠时保留数量，清除筛选可回到全范围。全量只指本机状态文件的已知记录，不代表从未遗漏过其它来源。

同一岗位与任务ID作为任务口径，旧线程身份下的重复记录单列为历史版本，不重复增加独有任务量。历史只读入口保留原身份、原状态与详情，可以搜索；展示旧身份不恢复岗位、授权或暂停业务。当前角色映射之外的记录仍保留，不通过清理底库实现界面整洁。

当前进度自报与原独立接受分开。只有服务从不可变复核报告核对同岗位、线程、任务及完全相同的验收内容后，才派生原接受依据；自报携带的同名字段不能自证。验收状态、范围、验收者或证据变化会使该派生依据失效。旧阶段接受不等于新阶段或产品整体通过，明确停止仍优先显示。

旧阶段可以由原负责人复核报告提供可选显式交接摘要与关联任务ID。页面按当前已加载卡显示关联任务的实际分类和下一步；旧包原next保留在详情，找不到关联则提示待核。这个只读关联不创建依赖、派单、授权或恢复停止事项。后续岗位自报只有在验收四字段与不可变复核完全匹配时才能继续显示原交接。
