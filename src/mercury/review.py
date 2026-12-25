"""Durable background runner for the sealed-archive historical review.

A history review feeds bounded archive units through Control Room's normal
Mycelium capture path, so it cannot run inside one chat inference: an ordinary
chat turn only *requests* the review (via ``mercury/proxy.py``'s
``request_history_review`` tool), and the host enqueues a durable job here. All
progress lives in ``ReviewStore`` (Mercury's state database), so a job resumes
after a restart and completed units are never reprocessed. The chat turn returns
as soon as the job is recorded; the review runs on its own daemon thread and is
observable through /status.
"""
from __future__ import annotations

import logging
import threading
import time

from .history import ArchiveReader, ReviewStore, format_jst, init_review, review_batch
from .local_tasks import load_config

logger = logging.getLogger(__name__)

FULL_ARCHIVE = -1  # recorded budget meaning the operator asked for the whole sealed archive


class BudgetUnknown(RuntimeError):
    """A job records no authorization, so recovery must not choose a budget for it."""


def validate_limit(limit):
    """The budget a new job may start with; a missing authorization is never unlimited."""
    if limit is None:
        raise ValueError("A historical review job needs an explicit limit "
                         "(or FULL_ARCHIVE to authorize the whole archive).")
    if int(limit) == FULL_ARCHIVE:
        return FULL_ARCHIVE
    if int(limit) < 1:
        raise ValueError("A historical review limit must be at least 1 unit, or FULL_ARCHIVE.")
    return int(limit)


def remaining_budget(job):
    """Units a job may still review: ``None`` only for a recorded whole-archive authorization."""
    limit = job.get("limit_total")
    if limit is None:
        raise BudgetUnknown(f"job {str(job.get('job_id') or '')[:8]} recorded no authorized review limit")
    if int(limit) == FULL_ARCHIVE:
        return None
    return max(0, int(limit) - int(job.get("processed") or 0))


class ReviewService:
    def __init__(self, config=None, *, store=None, chat=None, reader_factory=ArchiveReader, archive=None):
        self.config = config or load_config()
        self.store = store or ReviewStore(self.config["state_db"])
        self._chat = chat
        self._reader_factory = reader_factory
        self.archive = archive
        self._threads = {}
        self._lock = threading.Lock()

    # -- chat request -----------------------------------------------------------
    def record_request(self, origin_question):
        return self.store.record_request(origin_question)

    def pending_request(self, question):
        return self.store.pending_request(question)

    def _reader(self):
        return self._reader_factory(self.archive)

    def start_requested_job(self, request, *, thread_key="", origin_chat_id="", limit):
        """Validate the archive, record the durable job, and start its worker.

        ``limit`` is the caller's explicit authorization: that many units, or
        ``FULL_ARCHIVE`` for the whole run. It is recorded on the job, so a job
        outliving its process resumes with only the budget it has left.
        """
        budget = validate_limit(limit)
        if self.store.active_job() is not None:
            raise RuntimeError("A historical review background job is already queued or running.")
        reader = self._reader()
        job_id = self.store.open_job(run_id=self.store.ensure_run(reader),
                                     origin_question=request["origin_question"],
                                     thread_key=thread_key, origin_chat_id=origin_chat_id,
                                     limit_total=budget)
        self.store.consume_request(request["id"], thread_key)
        self._spawn(job_id, budget)
        return {"job_id": job_id, "status": "running", "ack": self.acknowledgement(job_id)}

    def acknowledgement(self, job_id):
        return (f"Historical review queued as background job {job_id[:8]}. It reviews the sealed "
                "pre-cutover archive outside this conversation, so chat stays available; /status "
                "reports progress.")

    # -- background worker ------------------------------------------------------
    def _spawn(self, job_id, limit_total=None):
        thread = threading.Thread(  # health: allow HX012 -- reads only the explicit config this service was built with (state DB, archive, Control Room port), never a ContextVar
            target=self._run_job, args=(job_id, limit_total),
            name=f"mercury-review-{job_id[:8]}", daemon=True)
        with self._lock:
            self._threads[job_id] = thread
        thread.start()
        return thread

    def _run_job(self, job_id, limit_total=None):
        """Drain pending units until the job's recorded budget is spent.

        Counters are seeded from the job row, so a worker resumed after a crash
        cannot spend past the authorization the job was started with.
        """
        try:
            job = self.store.job(job_id) or {}
            reviewed = max(0, int(job.get("processed") or 0) - int(job.get("failed") or 0))
            failed = int(job.get("failed") or 0)
            budget = None if limit_total is None or int(limit_total) == FULL_ARCHIVE else int(limit_total)
            reader = self._reader()
            self.store.update_job(job_id, status="running", started_at=time.time())
            # Idempotent: inserts only units this run has not recorded yet, so a
            # resumed job keeps every completed unit and never reprocesses it.
            init_review(reader, self.store)
            chat = self._chat or self._default_chat()
            while budget is None or reviewed + failed < budget:
                result = review_batch(reader, self.store, limit=1, chat=chat)
                if result["processed"] == 0:
                    break
                for item in result["results"]:
                    if item["status"] == "failed":
                        failed += 1
                    else:
                        reviewed += 1
                self.store.update_job(job_id, processed=reviewed + failed, failed=failed)
            status = self.store.status()
            pending = int(status.get("status_counts", {}).get("pending", 0))
            attention = len(status.get("needs_attention") or [])
            self.store.finish_job(
                job_id, "completed",
                last_message=(f"{reviewed} reviewed, {failed} failed, "
                              f"{pending} pending, {attention} awaiting explicit retry"))
        except Exception as error:  # archive/Control Room unavailable: keep the job observable
            logger.exception("Mercury historical review job %s failed", job_id)
            self.store.finish_job(job_id, "failed", last_error=f"{type(error).__name__}: {error}")
        finally:
            with self._lock:
                self._threads.pop(job_id, None)

    def _default_chat(self):
        from .gateway import MercuryChat
        return MercuryChat()

    def recover(self):
        """Resume a queued/running job whose worker died (e.g. host restart).

        The job resumes with whatever is left of the limit it was started with.
        A job that records no limit is never read as unlimited: it is closed
        with the reason, so the archive is only reviewed under an explicit,
        re-requested authorization.
        """
        job = self.store.active_job()
        if job is None:
            return None
        with self._lock:
            thread = self._threads.get(job["job_id"])
        if thread is not None and thread.is_alive():
            return job
        try:
            budget = remaining_budget(job)
        except BudgetUnknown:
            self.store.finish_job(
                job["job_id"], "failed",
                last_error=("no authorized review limit is recorded for this job, so it is not "
                            "resumed automatically; refusing to review the archive without an "
                            "explicit budget. Request the review again to authorize one."))
            return job
        if budget == 0:
            self.store.finish_job(job["job_id"], "completed",
                                  last_message="0 units left in the authorized budget; nothing resumed")
            return job
        self.store.update_job(job["job_id"], status="running")
        self._spawn(job["job_id"], job["limit_total"])
        return job

    # -- observability ----------------------------------------------------------
    def status_text(self):
        job = self.store.latest_job()
        if job is None:
            return ""
        text = f"Historical review job {job['job_id'][:8]}: {job['status']}"
        limit = job.get("limit_total")
        if job["status"] == "running":
            if limit is None:
                text += f" ({job['processed']} unit(s) processed, no authorized limit recorded)"
            elif int(limit) == FULL_ARCHIVE:
                text += f" ({job['processed']} unit(s) processed, whole-archive authorization)"
            else:
                text += f" ({job['processed']}/{int(limit)} units of its authorized budget)"
        if job.get("last_message"):
            text += " — " + str(job["last_message"])
        if job.get("last_error"):
            text += " — error: " + str(job["last_error"])[:300]
        if job.get("finished_at"):
            text += " (finished " + format_jst(job["finished_at"]) + ")"
        return text

    def pending_notice(self):
        """One-shot completion/failure notice for the next chat turn."""
        job = self.store.unnotified_job()
        if job is None:
            return ""
        self.store.mark_job_notified(job["job_id"])
        notice = f"Historical review job {job['job_id'][:8]} {job['status']}"
        if job.get("last_message"):
            notice += f" ({job['last_message']})"
        if job.get("last_error"):
            notice += ": " + str(job["last_error"])[:300]
        return notice
