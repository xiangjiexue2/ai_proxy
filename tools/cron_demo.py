"""定时任务演示脚本：供「定时任务」页面验证调度与输出捕获。

被 ai_proxy 定时任务触发执行时，print 的内容会出现在
「定时任务 → 执行历史」的行展开详情里（stdout + stderr）。
"""
import sys
import time
from datetime import datetime

print(f"[cron_demo] 开始执行 @ {datetime.now().isoformat(timespec='seconds')}")
print(f"[cron_demo] 解释器: {sys.executable}")
print(f"[cron_demo] 工作目录: {__import__('os').getcwd()}")
time.sleep(2)  # 模拟耗时任务
print("[cron_demo] 执行完成 ✔")
