# DEMO-001 合成执行包

此包只演示本地状态机，不对应真人、聊天、生产任务或模型调用。
目标：在可丢弃目录中写一份合成文本，并由示例接受者实际读回后接受。
执行者：demo-worker；接受者：demo-owner；版本：v1。
写界：临时artifact_root/deliverables；依赖：无。
完成标准：文本内容及SHA可读回；结果状态与接受状态分开记录。
运行入口：python scripts/demo_workflow.py；临时SQLite与演示文件结束后自动回收。
