"""会话内的后台任务按用途隔离容量，退出时统一回收。"""
import asyncio
import logging


class BackgroundJobs:
    LIMITS = {"observer": 32, "team": 2, "idle": 1}

    def __init__(self):
        self.running = {group: set() for group in self.LIMITS}
        self.closed = False
        self.skipped = 0

    def start(self, group, function, *args):
        tasks = self.running[group]
        if self.closed or len(tasks) >= self.LIMITS[group]:
            self.skipped += 1
            logging.warning("后台任务未启动：%s", group)
            return None
        task = asyncio.create_task(function(*args), name=f"coforge:{group}")
        tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task):
        for tasks in self.running.values():
            tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logging.warning("后台任务 %s 异常：%s", task.get_name(), type(error).__name__)

    async def cancel(self, group):
        tasks = list(self.running[group])
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self, grace):
        self.closed = True
        await self.cancel("idle")
        await self.cancel("team")
        observers = list(self.running["observer"])
        if observers:
            try:
                await asyncio.wait(observers, timeout=grace)
            finally:
                await self.cancel("observer")
