"""运行中或状态未确认沙箱的有界先入先出（FIFO）全局并发容量准入控制。"""

import asyncio
from collections import deque


class SandboxBusyError(RuntimeError):
    """当前请求无法在配置的队列容量或等待超时限制内获取运行槽位。"""


class RuntimeCapacity:
    def __init__(self, limit=3, max_queue=10, wait_timeout=15, occupied=()):
        self.limit = limit
        self.max_queue = max_queue
        self.wait_timeout = wait_timeout
        self.occupied = set(occupied)
        self._condition = asyncio.Condition()
        self._waiters = deque()

    @property
    def waiting(self):
        return len(self._waiters)

    async def acquire(self, session_id):
        """在创建或重连前预留槽位；云端暂停、托管待机会话转为空闲、销毁或取消激活后释放。"""
        async with self._condition:
            if session_id in self.occupied:
                return
            if not self._waiters and len(self.occupied) < self.limit:
                self.occupied.add(session_id)
                return
            if len(self._waiters) >= self.max_queue:
                raise SandboxBusyError("沙箱并发和排队名额均已满，请稍后重试。(Sandbox queue is full.)")

            ticket = object()
            self._waiters.append(ticket)
            try:
                await asyncio.wait_for(
                    self._condition.wait_for(
                        lambda: self._waiters[0] is ticket
                        and len(self.occupied) < self.limit
                    ),
                    timeout=self.wait_timeout,
                )
                self.occupied.add(session_id)
            except asyncio.TimeoutError as exc:
                raise SandboxBusyError(
                    "沙箱排队超时，请稍后重试。(Sandbox queue wait timed out.)"
                ) from exc
            finally:
                self._waiters.remove(ticket)
                self._condition.notify_all()

    async def release(self, session_id):
        async with self._condition:
            self.occupied.discard(session_id)
            self._condition.notify_all()

    async def configure(self, limit, max_queue, wait_timeout):
        async with self._condition:
            self.limit = limit
            self.max_queue = max_queue
            self.wait_timeout = wait_timeout
            self._condition.notify_all()
