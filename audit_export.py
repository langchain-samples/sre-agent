"""Best-effort, bounded JSONL audit webhook delivery (never on the write path)."""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)


class AuditExporter:
    def __init__(self):
        self._queue = queue.Queue(maxsize=256)
        self._lock = threading.Lock()
        self._failed = 0
        self._worker = None
        self._stop = threading.Event()
        self._url = ""

    @property
    def failed(self):
        with self._lock:
            return self._failed

    def _failure(self):
        with self._lock:
            self._failed += 1
        log.warning("Audit webhook delivery failed or was dropped")

    def start(self):
        self._url = os.getenv("AUDIT_WEBHOOK_URL", "")
        if self._url:
            parsed = urlparse(self._url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("AUDIT_WEBHOOK_URL must be an HTTPS URL without embedded credentials")
            self._stop.clear()
            self._worker = threading.Thread(target=self._run, name="sre-audit-export", daemon=True)
            self._worker.start()

    def send(self, event):
        if self._url:
            try:
                self._queue.put_nowait(json.dumps(event, separators=(",", ":")) + "\n")
            except (queue.Full, TypeError, ValueError):
                self._failure()

    def _run(self):
        with httpx.Client(timeout=4, follow_redirects=False) as client:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    line = self._queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                try:
                    response = client.post(self._url, content=line, headers={"Content-Type": "application/x-ndjson"})
                    response.raise_for_status()
                except Exception:
                    self._failure()
                finally:
                    self._queue.task_done()

    def stop(self):
        self._stop.set()
