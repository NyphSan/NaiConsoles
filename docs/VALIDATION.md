# 验证覆盖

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

便携契约7项、状态机/闭环/dispatcher41项、看板13项，共61项Python测试通过；另完成26个Python源的语法解析、10个JSON解析和5个JavaScript语法检查。配置测试覆盖已有文件保持、空白名单、零预算不构造执行器、MCP stdio工具列举及未配外部能力。

跨组件实际验证使用临时loopback服务和全合成绑定：状态机提交与接受分别经BoardSync→CLI→HTTP看板发布，API实际读回对应卡片及验收字段。测试进程实际结束，未接触正在运行的看板。首次联测发现默认运行目录不一致，修正后再发现新地址探测分支漏导入；修复并增加真实分支测试后，同一跨组件路径通过。单元通过不能代替这种接口验证，失败与修正未隐藏。测试在可丢弃状态目录进行；Python/JSON解析和JavaScript语法检查只说明语法覆盖，不等于真实外部能力可用。

未覆盖：真实Codex app-server/线程派发、模型后端与凭据、私有反馈采集、真实业务运行、浏览器视觉接受，以及非本次环境的跨平台安装。未启用后台服务/心跳，不发布公网网站。

## 定向恢复队列回归

后续增加了精确task_ids的队列恢复选择器。可从仓库根运行 `python -X utf8 -B tests/test_portable_contract.py`；当前11项覆盖便携配置/保护及精确白名单、同接收方无关和旧快照前置、最新匹配选择、默认兼容、schema/handler参数接线。原源目录的BoardSync/Server回归另覆盖非法和混合范围、非pending不重发。

本次未改业务运行时或看板状态机，不因发布重跑模型或业务服务。真实面板恢复、原API/页面交接与无关任务事实保持另在所属私有工作记录验证，真实任务数据、截图、绑定和日志不随包公开。

本批独立复验：公开候选workflow-runtime定向回归44项通过，portable合同11项通过。源BoardSync/BoardReadback/Server共Ran 35，34通过、1项既有跳过。新增反例确保成功但不完整的tasks投影不覆盖旧pending，三套ID集合须完整相同；状态健康复用同次单快照且只给安全错误分类。断网/异常输入验证使用可丢弃夹具，未故意停止生产服务。

## 任务计数、只读历史与接续复核

本批公开看板Python合成回归20项通过，另对原源目录7项合成用例独立复验。Node覆盖原七类、库存口径、同范围原接受、显式后续交接和泳道折叠文案；应用脚本语法通过。用例包括旧身份与当前任务键重叠、复核纠正原自报验收值、复核链、乱序多复核、验收四字段变化失效、自报伪proof、当前复核与岗位覆盖来源分开。关联任务采用当前已加载状态与已核交接，不把旧通用等待当当前动作。

真实采用另在所属私有记录完成：原API/页面的总量与筛选、历史只读详情、已完成/停止折叠、无数据、旧阶段到新阶段交接，以及一次真实工作流接受后的自动同步仍保留原范围复核与交接。加载新模块时使用原存储锁核数据字节不变；不通过清理任务底库或批量伪造接受来改变数量。真实任务、角色、截图和报告不随公开源码发布。
