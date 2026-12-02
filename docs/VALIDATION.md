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
