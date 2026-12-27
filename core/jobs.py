# -*- coding: utf-8 -*-
"""任务队列：抓取/下载/登录都跑在后台线程，前端轮询进度。"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from . import browser, store

# 单个任务最多保留多少条明细。超过后只回收「已经结束」的行，
# 正在排队/下载的行不会被丢，避免界面出现空白格子。
MAX_ITEMS_PER_JOB = 400
TERMINAL_STATES = frozenset({"done", "failed", "skipped", "canceled"})


class TransferControl(threading.Event):
    """仅在传输边界等待，状态查询和取消始终可用。"""
    def __init__(self):
        super().__init__()
        self.ready = threading.Event()
        self.ready.set()

    def set(self):
        super().set()
        self.ready.set()

    def pause(self, value):
        if value:
            self.ready.clear()
            if self.is_set():
                self.ready.set()
        else:
            self.ready.set()


class Job:
    def __init__(self, kind: str, title: str):
        self.id = uuid.uuid4().hex[:10]
        self.kind = kind
        self.title = title
        self.state = "queued"       # queued / running / done / error / canceled
        self.total = 0
        self.done = 0
        self.ok = 0
        self.skipped = 0
        self.failed = 0
        self.message = "排队中…"
        self.note = ""
        self.error = ""
        # 用 {稳定序号: 条目} 存放：条目被回收后序号不会平移，
        # 下载线程手里的 index 始终有效。
        self.items: dict[int, dict] = {}
        self._sources: dict[int, str] = {}
        self.options: dict = {}
        self.persistent = False
        self.dropped = 0
        self._seq = 0
        self.created_at = time.time()
        self.updated_at = time.time()
        self.cancel = TransferControl()
        self._lock = threading.RLock()

    def checkpoint(self) -> None:
        # 不写入浏览器状态、临时播放地址和解析凭证。重启时重新解析源链接。
        with self._lock:
            if not self.persistent:
                return
            rows = []
            for i, source in self._sources.items():
                it = self.items[i]
                if it["state"] in ("done", "skipped"):
                    continue
                rows.append({"source": source, "title": it.get("title", ""),
                             "platform": it.get("platform", ""), "author": it.get("author", "")})
            data = None
            if rows and not self.cancel.is_set():
                data = dict(id=self.id, kind=self.kind, title=self.title, created_at=self.created_at,
                            options=self.options, rows=rows)
            store.checkpoint(self.id, data)

    # ---- 更新 ----
    def touch(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self, key, value)
            self.updated_at = time.time()

    def bump(self, **deltas) -> None:
        with self._lock:
            for key, value in deltas.items():
                setattr(self, key, getattr(self, key, 0) + value)
            self.updated_at = time.time()

    def add_item(self, *, source: str = "", **fields) -> int:
        with self._lock:
            index = self._seq
            self._seq += 1
            self.items[index] = {"state": "pending", "progress": 0, **fields}
            if source:
                self._sources[index] = source
            self.updated_at = time.time()
            self._trim()
            return index

    def prepare_retry(self, index: int | None = None) -> dict[int, str]:
        """只重置选中的失败或取消明细，已成功的文件和统计原样保留。"""
        with self._lock:
            if self.state in ("queued", "running"):
                raise ValueError("请等当前任务结束")
            sources = {i: url for i, url in self._sources.items()
                       if (index is None or i == index)
                       and self.items[i]["state"] in ("failed", "canceled")}
            if not sources:
                raise ValueError("没有可重试的条目")
            for i in sources:
                self.items[i].update(state="pending", progress=0, error="", size=0)
            self.failed = sum(it["state"] == "failed" for it in self.items.values())
            self.done = self.ok + self.skipped + self.failed
            self.cancel.clear()
            self.touch(state="queued", error="", message="正在重试…")
            return sources

    def finish_cancel(self) -> None:
        with self._lock:
            for item in self.items.values():
                if item["state"] not in TERMINAL_STATES:
                    item.update(state="canceled", progress=0)
            self.touch(state="canceled", message="已取消")

    def update_item(self, index: int, **fields) -> None:
        with self._lock:
            item = self.items.get(index)
            if item is not None:
                item.update(fields)
                if fields.get("state") in TERMINAL_STATES:
                    self._trim()
                    self.checkpoint()
            self.updated_at = time.time()

    def _trim(self) -> None:
        """超出上限时，按序号从小到大回收已结束的条目（调用方持锁）。"""
        excess = len(self.items) - MAX_ITEMS_PER_JOB
        if excess <= 0:
            return
        for index in sorted(self.items):
            if excess <= 0:
                break
            if self.items[index].get("state") in TERMINAL_STATES:
                del self.items[index]
                self._sources.pop(index, None)
                self.dropped += 1
                excess -= 1

    def snapshot(self) -> dict:
        with self._lock:
            items = [dict(self.items[i], index=i, retryable=i in self._sources) for i in sorted(self.items)]
            return {
                "id": self.id,
                "kind": self.kind,
                "title": self.title,
                "state": self.state,
                "total": self.total,
                "done": self.done,
                "ok": self.ok,
                "skipped": self.skipped,
                "failed": self.failed,
                "dropped": self.dropped,
                "message": self.message,
                "note": self.note,
                "exporting": self.options.get("action") in ("audio", "clip"),
                "paused": not self.cancel.ready.is_set(),
                "canceling": self.cancel.is_set() and self.state in ("queued", "running"),
                "error": self.error,
                "items": items,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }


class JobManager:
    def __init__(self) -> None:
        self._jobs: "OrderedDict[str, Job]" = OrderedDict()
        self._lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="job")

    def restore(self) -> None:
        with self._lock:
            for data in sorted(store.pending_jobs(), key=lambda d: d["created_at"]):
                job = Job(data["kind"], data["title"])
                job.id, job.created_at = data["id"], data["created_at"]
                job.options = data.get("options", {})
                for row in data["rows"]:
                    job.add_item(**row, state="canceled")
                job.touch(total=len(job.items), state="interrupted", message="等待继续")
                job.persistent = True
                self._jobs[job.id] = job

    def create(self, kind: str, title: str) -> Job:
        job = Job(kind, title)
        job.persistent = kind != "login"
        with self._lock:
            self._jobs[job.id] = job
            completed = [k for k, j in self._jobs.items() if j.state in ("done", "canceled", "error") and not j.failed]
            for key in completed[:-40]:
                self._jobs.pop(key)
        return job

    def dismiss(self, job_id: str):
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.state not in ("queued", "running"):
                with job._lock:
                    job.persistent = False
                    self._jobs.pop(job_id)
                    store.checkpoint(job_id, None)

    def shutdown(self):
        with self._lock:
            for job in self._jobs.values():
                if job.state in ("queued", "running"):
                    with job._lock:
                        job.checkpoint()
                        job.persistent = False
                        job.cancel.set()

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> list[dict]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [job.snapshot() for job in reversed(jobs)]

    def submit(self, job: Job, fn, *args) -> Job:
        self.pool.submit(self._wrap, job, fn, *args)
        return job

    def _wrap(self, job: Job, fn, *args) -> None:
        if job.state == "queued":
            job.touch(state="running")
        try:
            fn(job, *args)
        except Exception as exc:  # noqa: BLE001
            message = str(exc) or type(exc).__name__
            if job.cancel.is_set():
                job.finish_cancel()
            else:
                job.touch(state="error", error=message, message=message)
        else:
            if job.cancel.is_set():
                # 取消是正常收尾，不是「完成」；否则界面上会出现「完成 + 正在取消…」
                job.finish_cancel()
            elif job.state == "running":
                job.touch(state="done", message=job.message or "已完成")
        finally:
            job.touch(updated_at=time.time())
            job.checkpoint()
            self._reap_browser()

    def _busy(self) -> bool:
        with self._lock:
            return any(j.state in ("queued", "running") for j in self._jobs.values())

    def _reap_browser(self) -> None:
        """所有任务都结束后关掉后台浏览器，避免常驻占用内存。

        中间留 1.5 秒二次确认：新任务可能刚好在这个空档里打开了浏览器，
        直接关会把它的上下文打掉（表现为 Target closed）。
        """
        if self._busy():
            return
        time.sleep(1.5)
        if self._busy():
            return
        try:
            browser.worker.run(lambda worker: worker.close_context(), timeout=30)
        except Exception:
            pass


manager = JobManager()
