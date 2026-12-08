FROM python:3.10-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# 注意：必须保持单 worker —— GPU 串行闸门与批量任务运行标志是进程内状态，
# 多 worker 会导致闸门失效（并发打爆显存）与重复启动批处理。
# --timeout-graceful-shutdown：长任务经 BackgroundTasks 挂在请求生命周期内，
# 重启时最多等 15s 即强制退出；被中断的任务由启动时的 reap_orphan_jobs 标记为 error。
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "15"]
