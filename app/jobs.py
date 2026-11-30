"""Background jobs: one processing lane, one download lane."""

from __future__ import annotations

import atexit
import itertools
import json
import queue
import shutil
import subprocess
import sys
import threading
import time

from app import store


class Jobs:
    def __init__(self):
        self._jobs: dict[int, dict] = {}
        self._procs: dict[int, subprocess.Popen] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._closing = False
        self._lanes = {"process": queue.Queue(), "download": queue.Queue()}
        for lane in self._lanes.values():
            threading.Thread(target=self._run_lane, args=(lane,), daemon=True).start()
        atexit.register(self.stop_all)

    def add(self, kind: str, title: str, spec: dict) -> dict:
        with self._lock:
            job = {"id": next(self._ids), "kind": kind, "title": title, "state": "waiting",
                   "dataset": spec.get("dataset"), "progress": 0, "message": "Waiting",
                   "error": None, "result": None, "started": None}
            self._jobs[job["id"]] = job
        self._lanes["download" if kind == "download" else "process"].put((job["id"], spec))
        return dict(job)

    def list(self) -> list[dict]:
        with self._lock:
            return [dict(j) for j in self._jobs.values()]

    def cancel(self, job_id: int) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["state"] not in ("waiting", "running"):
                return
            job["state"], job["message"] = "cancelled", "Cancelled"
            proc = self._procs.get(job_id)
        if proc:
            proc.kill()

    def dismiss(self, job_id: int) -> None:
        with self._lock:
            if self._jobs.get(job_id, {}).get("state") not in ("waiting", "running"):
                self._jobs.pop(job_id, None)

    def building(self, dataset: str) -> bool:
        with self._lock:
            return any(j["dataset"] == dataset and j["kind"] == "build"
                       and j["state"] in ("waiting", "running") for j in self._jobs.values())

    def stop_all(self) -> None:
        self._closing = True
        with self._lock:
            procs = list(self._procs.values())
        for p in procs:
            p.kill()

    def _run_lane(self, lane: queue.Queue) -> None:
        while True:
            job_id, spec = lane.get()
            with self._lock:
                job = self._jobs.get(job_id)
                if self._closing or not job or job["state"] != "waiting":
                    continue
                job.update(state="running", message="Starting", started=time.time())
                # started under the lock, so a cancel can't slip in between
                log = open(self._log_path(), "ab")
                try:
                    proc = subprocess.Popen(
                        [sys.executable, "-W", "ignore", "-m", "app.worker", job["kind"]],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                        cwd=str(store.Path(__file__).resolve().parent.parent),
                        text=True, encoding="utf-8")
                except OSError as e:
                    job.update(state="failed", error=f"Couldn't start the job: {e}", message="")
                    log.close()
                    continue
                self._procs[job_id] = proc
            try:
                self._follow(job, proc, spec)
            finally:
                log.close()
                with self._lock:
                    self._procs.pop(job_id, None)

    @staticmethod
    def _log_path():
        store.BUILDS.mkdir(parents=True, exist_ok=True)
        return store.BUILDS / "app.log"

    def _follow(self, job: dict, proc: subprocess.Popen, spec: dict) -> None:
        try:
            proc.stdin.write(json.dumps(spec))
            proc.stdin.close()
        except OSError:
            pass  # killed straight away; the exit code below covers it
        result = error = None
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            result = msg.get("result", result)
            error = msg.get("error", error)
            if "progress" in msg:
                with self._lock:
                    if job["state"] == "running":
                        job.update(progress=msg["progress"], message=msg["message"])
        code = proc.wait()
        if job["kind"] == "build":  # nothing is left here after a successful build
            shutil.rmtree(store.unfinished_dir(spec["dataset"], spec["detail"]), ignore_errors=True)
        with self._lock:
            if job["state"] == "cancelled":
                return
            if result is not None and code == 0:
                job.update(state="done", progress=1, message="Done", result=result)
            else:
                job.update(state="failed", message="", error=error or
                           f"The job stopped unexpectedly (code {code}). Details are in output/app/app.log.")
