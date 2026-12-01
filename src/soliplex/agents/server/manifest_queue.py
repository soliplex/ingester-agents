"""Global FIFO queue that serializes manifest runs.

Only one manifest may run at a time. The scheduler enqueues due manifests
here and a single background worker drains the queue in order, so mutual
exclusion is *structural* -- the worker does one thing at a time -- rather
than enforced by a lock that callers have to remember to take. A manifest
whose turn comes up while another is running therefore waits behind it
instead of being dropped, and no scheduled occurrence is silently lost.

A manifest already queued or running is coalesced rather than queued a
second time: the pending run will pick up the same work from disk anyway.
That also bounds the queue at the number of manifests on disk, so a cron
faster than its own runs cannot grow a backlog.

Coalescing also means a run that never finishes silently absorbs every later
run of its manifest, and holds up every other manifest. The worker therefore
reports each run to :data:`soliplex.agents.watchdog.progress`, which alerts
on one running past ``WATCHDOG_RUN_ALERT_SECONDS``, and a
:class:`~soliplex.agents.watchdog.WorkerSupervisor` restarts the worker if it
ever ends while the server runs.
"""

import asyncio
import enum
import logging
import time

from opentelemetry import trace

from soliplex.agents import alerts
from soliplex.agents import telemetry
from soliplex.agents import watchdog
from soliplex.agents.config import settings
from soliplex.agents.manifest.callables import describe_error

from .haiku_queue import enqueue_load

logger = logging.getLogger(__name__)

WORKER_NAME = "manifest_run_worker"

_queue: asyncio.Queue | None = None
_worker_task: asyncio.Task | None = None
# Ids queued but not yet finished, including the one currently running, so a
# manifest is never represented in the queue twice.
_pending: set[str] = set()
# The id the worker has taken off the queue and not yet finished with, so a
# restart after the worker died mid-item can finish the bookkeeping for it.
_running: str | None = None


class EnqueueResult(enum.StrEnum):
    """What :func:`enqueue_manifest` did with a run request."""

    QUEUED = "queued"
    COALESCED = "coalesced"
    NOT_STARTED = "not_started"


async def enqueue_manifest(manifest_id: str, path: str) -> EnqueueResult:
    """Queue *manifest_id* to run, unless it is already queued or running.

    No-op (with a warning) if the worker has not been started, so a
    reconcile pass never fails just because the queue is not running.

    Args:
        manifest_id: The manifest's id, used for coalescing and logging.
        path: Path to the manifest YAML, reloaded fresh when it runs.

    Returns:
        ``QUEUED`` if the run was queued, ``COALESCED`` if the manifest was
        already queued or running, ``NOT_STARTED`` if the worker is not
        running and the request was dropped.
    """
    if _queue is None:
        logger.warning(
            "manifest run queue not started; dropping run for '%s'",
            manifest_id,
        )
        return EnqueueResult.NOT_STARTED
    if manifest_id in _pending:
        logger.info(
            "Manifest '%s' already queued or running; coalescing this run",
            manifest_id,
        )
        return EnqueueResult.COALESCED
    _pending.add(manifest_id)
    await _queue.put((manifest_id, path, time.monotonic()))
    logger.info(
        "Queued manifest '%s' (queue size=%d)",
        manifest_id,
        _queue.qsize(),
    )
    return EnqueueResult.QUEUED


def pending_manifests() -> frozenset[str]:
    """Ids currently queued or running (snapshot, for tests and diagnostics)."""
    return frozenset(_pending)


async def run_manifest_now(manifest_id: str, path: str) -> None:
    """Load *path* fresh and execute it, then queue its haiku load.

    The load is queued only when the run had no errors (see
    :func:`~soliplex.agents.manifest.runner.load_blockers`), unless
    ``settings.haiku_load_on_error`` says otherwise.

    Each run ends in an operator alert (see :mod:`soliplex.agents.alerts`):
    a failure as soon as it is known, a completion here when nothing more is
    to come -- a pre-run SKIP, or loading disabled -- and otherwise from
    :mod:`.haiku_queue` once the queued load has finished.

    Raises on failure, having alerted; the worker owns the logging and recovery. Runs inside
    the worker's manifest span, which it describes once the file has loaded
    and finishes with the run's outcome counts. The haiku load is queued from
    inside that span, so the load's spans join the same trace.

    Args:
        manifest_id: The manifest's id (for logging).
        path: Path to the manifest YAML file.
    """
    from soliplex.agents.manifest import runner as manifest_runner

    span = trace.get_current_span()
    try:
        loaded = manifest_runner.load_manifest(path)
    except Exception as e:
        # The file broke after the scan that queued it.
        alerts.manifest_failed(
            manifest_id=manifest_id,
            path=path,
            stage=alerts.Stage.MANIFEST_FILE,
            reasons=[f"invalid manifest: {describe_error(e)}"],
        )
        raise
    telemetry.describe_manifest(span, loaded)
    try:
        result = await manifest_runner.run_manifest(loaded)
    except Exception as e:
        alerts.manifest_failed(
            manifest_id=manifest_id,
            path=path,
            stage=alerts.Stage.RUN,
            reasons=[describe_error(e)],
            source=loaded.source,
        )
        raise
    telemetry.record_summary(span, result["summary"])
    if result.get("skipped"):
        # A pre-run step called the run off: nothing ran, so nothing to load.
        logger.info("Manifest '%s' skipped by pre-run; no haiku load queued", manifest_id)
        manifest_runner.report_outcome(loaded, result)
        return
    logger.info(
        "Manifest '%s' completed: %d components",
        manifest_id,
        len(result.get("results", [])),
    )
    _, run_reasons = manifest_runner.run_failures(result)
    if run_reasons or not settings.haiku_load_enabled:
        # A failure, or a completion with no load to wait for.
        manifest_runner.report_outcome(loaded, result)
    if settings.haiku_load_enabled:
        blockers = manifest_runner.load_blockers(result)
        if blockers and not settings.haiku_load_on_error:
            # The download location may be incomplete, and a load would
            # delete whatever is missing from it.
            logger.error(
                "Manifest '%s' had errors (%s); haiku load not queued",
                manifest_id,
                manifest_runner.describe_blockers(blockers),
            )
            telemetry.mark_load_skipped(span, blockers)
            return
        await enqueue_load(loaded, run_result=result)


def _queued_behind(manifest_id: str) -> str:
    """For the long-run alert: what is waiting behind *manifest_id*."""
    waiting = sorted(set(_pending) - {manifest_id})
    return f"queued behind it: {', '.join(waiting)}" if waiting else "nothing queued behind it"


async def _worker() -> None:
    """Drain the queue, running one manifest at a time."""
    global _running
    assert _queue is not None
    while True:
        manifest_id, path, enqueued_at = await _queue.get()
        _running = manifest_id
        watchdog.progress.job_started(
            WORKER_NAME, f"Manifest '{manifest_id}' run", detail=lambda mid=manifest_id: _queued_behind(mid)
        )
        try:
            attributes = {telemetry.MANIFEST_PATH: path, telemetry.QUEUE_WAIT: time.monotonic() - enqueued_at}
            with telemetry.manifest_span(manifest_id, attributes) as span:
                try:
                    await run_manifest_now(manifest_id, path)
                except Exception as e:
                    # Caught to keep draining, so the span must be failed by
                    # hand: the exception never leaves it.
                    logger.exception("Error running manifest '%s'", manifest_id)
                    telemetry.fail(span, f"manifest run failed: {type(e).__name__}", e)
        finally:
            watchdog.progress.job_finished(WORKER_NAME)
            # Clear the id before task_done so a manifest that is due again
            # can be re-queued as soon as this run is off the queue.
            _pending.discard(manifest_id)
            _queue.task_done()
            _running = None


def _spawn() -> None:
    global _worker_task
    _worker_task = asyncio.create_task(_worker(), name=WORKER_NAME)
    _supervisor.watch(_worker_task)


def _restart() -> None:
    """Replace a worker that ended while the server runs (see the supervisor)."""
    global _running
    if _running is not None and _queue is not None:
        # It died before its own cleanup: release the id so the manifest can
        # be queued again, and account for the item it took.
        _pending.discard(_running)
        _queue.task_done()
        _running = None
    _spawn()


_supervisor = watchdog.WorkerSupervisor(WORKER_NAME, _restart)


def start_worker() -> None:
    """Create the queue and start the single manifest-run worker task."""
    global _queue, _running
    if _worker_task is not None:
        return
    _queue = asyncio.Queue()
    _pending.clear()
    _running = None
    _supervisor.reset()
    _spawn()
    logger.info("Started manifest run worker")


async def stop_worker() -> None:
    """Cancel the worker task and reset queue state.

    Cancelling interrupts the in-flight manifest rather than waiting for it,
    so shutdown stays bounded; queued manifests are dropped and will be
    picked up again by the reconciler on the next start. The worker is
    awaited after cancellation, so the run is torn down deterministically
    instead of being orphaned.
    """
    global _queue, _worker_task, _running
    if _worker_task is None:
        return
    _supervisor.stop()
    _worker_task.cancel()
    try:
        await _worker_task
    except asyncio.CancelledError:
        pass
    _worker_task = None
    _queue = None
    _pending.clear()
    _running = None
    logger.info("Stopped manifest run worker")
