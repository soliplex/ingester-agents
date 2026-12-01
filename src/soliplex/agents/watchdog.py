"""Notice when the server has stopped doing its job, and say so.

``/health`` answers from the event loop, so it shows only that the loop can
still serve one request. It cannot see a loop blocked in a synchronous call
(the health check just times out, and Docker restarts nothing under
``on-failure``), a process out of file descriptors, a thread pool full of
stuck calls, or a manifest run that never finishes while the loop sits idle.
Most manifests run from the in-process cron, with nobody waiting on a
response, so that last one is otherwise silent.

:class:`Watchdog` is a daemon thread, started by the server's lifespan, that
checks each of these every ``WATCHDOG_PROBE_SECONDS``:

* **The loop.** It posts a callback with ``call_soon_threadsafe`` and waits
  for it to run. Blocked for ``WATCHDOG_STALL_SECONDS``:

  - in user space (a lock, a synchronous call, a busy loop):
    :func:`fatal_exit`, because a restart fixes that;
  - in an uninterruptible kernel wait (thread state ``D``, e.g. a stalled
    NFS mount): an alert and nothing more. The exit could not complete while
    the thread is stuck, and a new container would block on the same mount,
    spending the restart budget on an outage it cannot fix. The user-space
    rule applies only once the thread has been out of ``D`` for a further
    full stall period, so a loop slowly working through a sluggish mount --
    in and out of ``D`` -- is never mistaken for a hang.

  On Linux, if the watchdog cannot read its own thread's state when it starts
  (a restrictive security policy, say), it cannot tell the two apart, so a
  blocked loop only alerts (``loop_stalled``) and never exits.

* **The default thread pool.** A no-op submitted with ``run_in_executor``
  that doesn't run within the stall time: an alert. ``asyncio.to_thread``,
  ``aiofiles`` and DNS lookups (``loop.getaddrinfo``) all share that pool,
  so when it is full of stuck calls every outbound request stalls too.
* **File descriptors.** Open descriptors against the soft
  ``RLIMIT_NOFILE``: an alert at 80%, :func:`fatal_exit` at 95%. Past that
  point the loop may stop accepting connections while still looking idle.
* **Progress.** A heartbeat (the manifest reconciler) that stops arriving,
  and a queue job (a manifest run, a haiku load) running past
  ``WATCHDOG_RUN_ALERT_SECONDS``: an alert each. See :class:`Progress`.

Every condition alerts once, on the ``soliplex.agents.alerts`` logger (see
:func:`soliplex.agents.alerts.service_alert`), and again only after it has
cleared. Only a blocked loop and descriptor exhaustion exit: the deployment
restarts the container, under ``restart: on-failure:N``, a limited number of
times, so nothing else spends one.

:class:`WorkerSupervisor` restarts a queue worker task that ends while the
server runs, in-process.

``SIGUSR1`` dumps every thread's stack to stderr, without a restart. Send it
as the server's own uid (``docker exec -u <uid> ... kill -USR1 <pid>``):
with ``CAP_KILL`` dropped, not even root in the container can signal another
uid's process.
"""

import asyncio
import faulthandler
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from soliplex.agents import alerts
from soliplex.agents.config import settings

logger = logging.getLogger(__name__)

# The exit code of a deliberate exit: non-zero, so `restart: on-failure`
# restarts the container. 70 is EX_SOFTWARE.
EXIT_CODE = 70
# Seconds an alert may take before the caller stops waiting for it: a
# blocked loop thread may hold a logging handler's lock.
ALERT_TIMEOUT = 10.0
# Seconds to wait after the final alert, so a queue-based handler's listener
# thread can send it before the process ends.
FATAL_DRAIN_SECONDS = 1.0
FDS_WARN = 0.80
FDS_FATAL = 0.95
# The window for a worker dying twice when WATCHDOG_RUN_ALERT_SECONDS is 0.
DEFAULT_CRASH_WINDOW = 3600.0

RECONCILER = "manifest reconciler"

_PROC = Path("/proc")

# Indirection so tests can stop fatal_exit short of exiting.
_exit = os._exit


def _call_quietly(fn: Callable[[], object]) -> None:
    try:
        fn()
    except Exception:
        # Nothing to report it to: this runs where logging itself may fail.
        pass


def emit_bounded(fn: Callable[[], object], timeout: float | None = None) -> bool:
    """Run *fn* on a throwaway daemon thread, waiting at most *timeout*.

    For alerts from a thread that must not block: if the loop thread is stuck
    holding a logging handler's lock, the alert waits on it, not the caller.
    *timeout* defaults to :data:`ALERT_TIMEOUT`.

    Returns:
        Whether *fn* finished in time.
    """
    thread = threading.Thread(target=_call_quietly, args=(fn,), name="watchdog-alert", daemon=True)
    thread.start()
    thread.join(ALERT_TIMEOUT if timeout is None else timeout)
    return not thread.is_alive()


def _flush_handlers() -> None:
    for log in (alerts.logger, logging.getLogger()):
        for handler in log.handlers:
            _call_quietly(handler.flush)


def fatal_exit(reason: str, **fields) -> None:
    """Exit the server on purpose, so the deployment restarts it.

    1. Dump every thread's stack to stderr: no locks, no event loop, and it
       lands in ``docker logs``.
    2. Alert (:attr:`~soliplex.agents.alerts.ServiceAlert.FATAL_EXIT`) from a
       throwaway thread, waiting at most :data:`ALERT_TIMEOUT`.
    3. ``os._exit(EXIT_CODE)``: a normal exit would wait on the blocked
       thread. In a container the server is PID 1's only child, so its exit
       ends the container and the kernel kills every process left in it.

    Does not return (except under tests, which replace the exit).
    """
    _call_quietly(lambda: faulthandler.dump_traceback(all_threads=True))

    def _alert() -> None:
        alerts.service_alert(
            alerts.ServiceAlert.FATAL_EXIT,
            f"soliplex-agents is exiting (code {EXIT_CODE}) to be restarted: {reason}",
            reason=reason,
            **fields,
        )
        _flush_handlers()

    if emit_bounded(_alert):
        time.sleep(FATAL_DRAIN_SECONDS)
    _exit(EXIT_CODE)


def _read_proc(*parts: str) -> str | None:
    try:
        return _PROC.joinpath(*parts).read_text(encoding="ascii", errors="replace")
    except OSError:
        return None


def thread_state(tid: int) -> str | None:
    """The state letter of this process's thread *tid* (``R``, ``S``, ``D``...).

    ``None`` where ``/proc`` can't be read (not Linux).
    """
    stat = _read_proc("self", "task", str(tid), "stat")
    if stat is None:
        return None
    # "pid (comm) S ...": comm may contain spaces and parentheses.
    fields = stat.rpartition(")")[2].split()
    return fields[0] if fields else None


def _wchan(*parts: str) -> str | None:
    value = _read_proc(*parts)
    if value is None:
        return None
    return value.strip() or None


def thread_wchan(tid: int) -> str | None:
    """The kernel function this process's thread *tid* is waiting in, if known."""
    return _wchan("self", "task", str(tid), "wchan")


def process_wchan(pid: int) -> str | None:
    """The kernel function process *pid*'s main thread is waiting in, if known."""
    return _wchan(str(pid), "wchan")


def _nofile_limit() -> int | None:
    try:
        import resource
    except ImportError:
        return None
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY or soft <= 0:
        return None
    return soft


def fd_usage() -> tuple[int, int] | None:
    """Open file descriptors and the soft limit; ``None`` where unknown."""
    try:
        count = len(os.listdir(_PROC / "self" / "fd"))
    except OSError:
        return None
    limit = _nofile_limit()
    return None if limit is None else (count, limit)


def _register_dump_signal() -> bool:
    """Dump all stacks on ``SIGUSR1``, where the platform has both."""
    register = getattr(faulthandler, "register", None)
    signum = getattr(signal, "SIGUSR1", None)
    if register is None or signum is None:
        return False
    register(signum, all_threads=True)
    return True


def _unregister_dump_signal() -> None:
    unregister = getattr(faulthandler, "unregister", None)
    signum = getattr(signal, "SIGUSR1", None)
    if unregister is not None and signum is not None:
        unregister(signum)


@dataclass(frozen=True)
class Job:
    """What a queue worker is doing, for the long-run check."""

    label: str
    started: float
    # Extra context for the alert, computed when it fires (e.g. what is queued
    # behind the job). Called from the watchdog thread; failures are ignored.
    detail: Callable[[], str] | None = None


class Progress:
    """Heartbeats and running jobs, recorded by the loop, read by the watchdog.

    The queue workers report each job's start and end, and the reconciler
    beats after each completed pass. Recording never blocks for long: one
    lock, held for a dict operation.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._expected: dict[str, float] = {}
        self._beats: dict[str, float] = {}
        self._jobs: dict[str, Job] = {}

    def expect(self, name: str, alert_after: float) -> None:
        """Alert when *name* hasn't beaten for *alert_after* seconds (0 = never).

        The clock starts now, as if it had just beaten.
        """
        with self._lock:
            self._expected[name] = alert_after
            self._beats[name] = self._clock()

    def forget(self, name: str) -> None:
        with self._lock:
            self._expected.pop(name, None)
            self._beats.pop(name, None)

    def beat(self, name: str) -> None:
        with self._lock:
            self._beats[name] = self._clock()

    def job_started(self, worker: str, label: str, detail: Callable[[], str] | None = None) -> None:
        with self._lock:
            self._jobs[worker] = Job(label, self._clock(), detail)

    def job_finished(self, worker: str) -> None:
        with self._lock:
            self._jobs.pop(worker, None)

    def snapshot(self) -> tuple[dict[str, float], dict[str, float], dict[str, Job]]:
        """Copies of (expected heartbeats, last beats, running jobs)."""
        with self._lock:
            return dict(self._expected), dict(self._beats), dict(self._jobs)

    def reset(self) -> None:
        with self._lock:
            self._expected.clear()
            self._beats.clear()
            self._jobs.clear()


progress = Progress()


class WorkerSupervisor:
    """Restart a queue worker task that ends while the server is running.

    The queue workers catch every ``Exception`` from a job, so one ends only
    on something else: a ``CancelledError`` leaking out of a step, or a bug in
    the worker itself. Either way nothing drains its queue any more, and
    nothing else notices. The restart is in-process, so it spends none of the
    deployment's restarts. A worker that ends again within
    ``WATCHDOG_RUN_ALERT_SECONDS`` of its last restart is left down, with a
    CRITICAL alert: a crash loop needs a person, and an exit would not fix it.

    Call :meth:`watch` with each new task, and :meth:`stop` before cancelling
    it on purpose.
    """

    def __init__(self, name: str, restart: Callable[[], None]) -> None:
        self.name = name
        self._restart = restart
        self._task: asyncio.Task | None = None
        self._last_restart: float | None = None
        self._stopping = False

    def reset(self) -> None:
        """Forget earlier restarts: a fresh start of the queue, not a restart."""
        self._last_restart = None

    def watch(self, task: asyncio.Task) -> None:
        self._stopping = False
        self._task = task
        task.add_done_callback(self._done)

    def stop(self) -> None:
        self._stopping = True

    def _done(self, task: asyncio.Task) -> None:
        if self._stopping or task is not self._task:
            return
        self._task = None
        progress.job_finished(self.name)
        error = None if task.cancelled() else task.exception()
        if task.cancelled():
            cause = "cancelled"
        elif error is not None:
            cause = f"{type(error).__name__}: {error}"
            logger.error("Queue worker '%s' ended with an exception", self.name, exc_info=error)
        else:
            cause = "returned"
        now = time.monotonic()
        window = settings.watchdog_run_alert_seconds or DEFAULT_CRASH_WINDOW
        if self._last_restart is not None and now - self._last_restart < window:
            alerts.service_alert(
                alerts.ServiceAlert.WORKER_DOWN,
                f"Queue worker '{self.name}' ended again ({cause}) within {window:.0f}s of its last restart; "
                "leaving it down -- restart the service once the cause is fixed",
                worker=self.name,
                cause=cause,
            )
            return
        self._last_restart = now
        alerts.service_alert(
            alerts.ServiceAlert.WORKER_RESTARTED,
            f"Queue worker '{self.name}' ended unexpectedly ({cause}); restarted it",
            level=logging.ERROR,
            worker=self.name,
            cause=cause,
        )
        self._restart()


class _ExecutorProbe:
    def __init__(self) -> None:
        self.done = threading.Event()
        # Set on the loop thread when the no-op is submitted, so time the loop
        # itself spent blocked isn't blamed on the pool.
        self.submitted_at: float | None = None


class Watchdog:
    """The checks in the module docstring, one tick every *probe_seconds*.

    Every collaborator is a parameter so :meth:`tick` can be driven directly,
    with a fake clock, in tests.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        probe_seconds: float,
        stall_seconds: float,
        run_alert_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        tracker: Progress | None = None,
        state_of: Callable[[int], str | None] = thread_state,
        wchan_of: Callable[[int], str | None] = thread_wchan,
        fds: Callable[[], tuple[int, int] | None] = fd_usage,
        alert: Callable[..., None] | None = None,
        exit: Callable[..., None] | None = None,
        has_procfs: bool | None = None,
    ) -> None:
        self._loop = loop
        self._probe_seconds = probe_seconds
        self._stall = stall_seconds
        self._run_alert = run_alert_seconds
        self._clock = clock
        self._progress = progress if tracker is None else tracker
        self._state_of = state_of
        self._wchan_of = wchan_of
        self._fds = fds
        self._alert = self._emit if alert is None else alert
        self._exit = fatal_exit if exit is None else exit
        self._has_procfs = sys.platform.startswith("linux") if has_procfs is None else has_procfs
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tid: int | None = None
        # Loop probe. A user-space stall exits only while the thread state can
        # be read where it should be: see start().
        self._exit_on_stall = True
        self._loop_probe: threading.Event | None = None
        self._loop_probe_at = 0.0
        self._last_kernel: float | None = None
        self._loop_alerted: alerts.ServiceAlert | None = None
        # Executor probe.
        self._exec_probe: _ExecutorProbe | None = None
        self._exec_alerted = False
        # Descriptors and progress.
        self._fds_alerted = False
        self._late: set[str] = set()
        self._long_runs: set[tuple[str, float]] = set()

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Start the thread. Call on the loop's own thread: it is the one watched."""
        self._tid = threading.get_native_id()
        self._self_check()
        _register_dump_signal()
        self._thread = threading.Thread(target=self._run, name="watchdog", daemon=True)
        self._thread.start()
        logger.info(
            "Watchdog started: probe every %ss, exit after a %ss stall, long-run alert after %ss",
            self._probe_seconds,
            self._stall,
            self._run_alert or "never",
        )

    def _self_check(self) -> None:
        """Keep loop stalls to alerts where the thread state can't be read.

        Telling a kernel wait from a user-space block needs ``/proc``. Where
        it should exist but can't be read (a restrictive security policy, an
        unusual mount), a loop stuck on a hung mount would look like a
        user-space block, and exiting would only spend restarts on a mount
        that hangs the next process too.
        """
        if not self._has_procfs or self._state_of(self._tid) is not None:
            return
        self._exit_on_stall = False
        logger.warning(
            "Watchdog cannot read /proc/self/task/%s/stat, so it cannot tell a kernel wait from a "
            "user-space block: event loop stalls will alert (loop_stalled) but never exit",
            self._tid,
        )

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(self._probe_seconds + 1)
        _unregister_dump_signal()
        logger.info("Watchdog stopped")

    def _run(self) -> None:
        while not self._stop.wait(self._probe_seconds):
            try:
                self.tick()
            except Exception:
                logger.exception("Watchdog tick failed")

    # -- the checks ------------------------------------------------------

    def tick(self) -> None:
        now = self._clock()
        self._check_loop(now)
        self._check_executor(now)
        self._check_fds()
        self._check_progress(now)

    def _post(self, callback: Callable[[], object]) -> None:
        try:
            self._loop.call_soon_threadsafe(callback)
        except RuntimeError:
            # The loop has closed: the server is shutting down.
            self._stop.set()

    def _check_loop(self, now: float) -> None:
        probe = self._loop_probe
        if probe is not None and not probe.is_set():
            self._judge_loop(now)
            return
        if self._loop_alerted is not None:
            self._alert(
                alerts.ServiceAlert.RECOVERED,
                f"Event loop responsive again after about {now - self._loop_probe_at:.0f}s",
                level=logging.WARNING,
                recovered=str(self._loop_alerted),
            )
        self._loop_alerted = None
        self._last_kernel = None
        probe = threading.Event()
        self._loop_probe = probe
        self._loop_probe_at = now
        self._post(probe.set)

    def _judge_loop(self, now: float) -> None:
        blocked = now - self._loop_probe_at
        state = self._state_of(self._tid) if self._tid is not None else None
        if state == "D":
            self._last_kernel = now
            if blocked >= self._stall and self._loop_alerted is None:
                self._loop_alerted = alerts.ServiceAlert.LOOP_BLOCKED_IN_KERNEL
                wchan = self._wchan_of(self._tid)
                self._alert(
                    alerts.ServiceAlert.LOOP_BLOCKED_IN_KERNEL,
                    f"Event loop blocked for {blocked:.0f}s in an uninterruptible kernel wait (wchan={wchan}); "
                    "not exiting, since a restart cannot clear it -- check the storage it is waiting on",
                    wchan=wchan,
                    blocked_seconds=round(blocked),
                )
            return
        since = self._loop_probe_at if self._last_kernel is None else max(self._loop_probe_at, self._last_kernel)
        if now - since < self._stall:
            return
        if self._exit_on_stall:
            self._exit(f"event loop blocked for {blocked:.0f}s (thread state {state or 'unknown'})")
        elif self._loop_alerted is None:
            self._loop_alerted = alerts.ServiceAlert.LOOP_STALLED
            self._alert(
                alerts.ServiceAlert.LOOP_STALLED,
                f"Event loop blocked for {blocked:.0f}s; its thread state can't be read, so it may be a "
                "kernel wait (e.g. hung storage) -- not exiting. Send SIGUSR1 for a stack dump",
                blocked_seconds=round(blocked),
            )

    def _submit(self, probe: _ExecutorProbe) -> None:
        """Runs on the loop thread."""
        probe.submitted_at = self._clock()
        try:
            self._loop.run_in_executor(None, probe.done.set)
        except RuntimeError:
            # The executor has shut down: the server is shutting down.
            probe.done.set()

    def _check_executor(self, now: float) -> None:
        probe = self._exec_probe
        if probe is not None and not probe.done.is_set():
            submitted = probe.submitted_at
            if submitted is not None and now - submitted >= self._stall and not self._exec_alerted:
                self._exec_alerted = True
                self._alert(
                    alerts.ServiceAlert.EXECUTOR_STALLED,
                    f"The default thread pool has run nothing for {now - submitted:.0f}s: every worker is busy "
                    "or stuck, so asyncio.to_thread, aiofiles and DNS lookups (all outbound HTTP) are stalled",
                    stalled_seconds=round(now - submitted),
                )
            return
        if self._exec_alerted:
            self._alert(
                alerts.ServiceAlert.RECOVERED,
                "The default thread pool is running work again",
                level=logging.WARNING,
                recovered=str(alerts.ServiceAlert.EXECUTOR_STALLED),
            )
        self._exec_alerted = False
        probe = _ExecutorProbe()
        self._exec_probe = probe
        self._post(lambda: self._submit(probe))

    def _check_fds(self) -> None:
        usage = self._fds()
        if usage is None:
            return
        count, limit = usage
        ratio = count / limit
        if ratio >= FDS_FATAL:
            self._exit(f"{count} of {limit} file descriptors open", open_fds=count, fd_limit=limit)
            return
        if ratio >= FDS_WARN:
            if not self._fds_alerted:
                self._fds_alerted = True
                self._alert(
                    alerts.ServiceAlert.FDS_HIGH,
                    f"{count} of {limit} file descriptors open ({ratio:.0%}); the server exits at {FDS_FATAL:.0%}",
                    level=logging.ERROR,
                    open_fds=count,
                    fd_limit=limit,
                )
        elif self._fds_alerted:
            self._fds_alerted = False
            self._alert(
                alerts.ServiceAlert.RECOVERED,
                f"Open file descriptors back to {count} of {limit}",
                level=logging.INFO,
                recovered=str(alerts.ServiceAlert.FDS_HIGH),
            )

    def _check_progress(self, now: float) -> None:
        expected, beats, jobs = self._progress.snapshot()
        for name, alert_after in expected.items():
            late = now - beats.get(name, now)
            if alert_after > 0 and late >= alert_after:
                if name not in self._late:
                    self._late.add(name)
                    self._alert(
                        alerts.ServiceAlert.HEARTBEAT_STALLED,
                        f"The {name} has not completed for {late:.0f}s; nothing new is being scheduled",
                        level=logging.ERROR,
                        heartbeat=name,
                        late_seconds=round(late),
                    )
            elif name in self._late:
                self._late.discard(name)
                self._alert(
                    alerts.ServiceAlert.RECOVERED,
                    f"The {name} is completing again",
                    level=logging.INFO,
                    recovered=str(alerts.ServiceAlert.HEARTBEAT_STALLED),
                    heartbeat=name,
                )
        self._late &= set(expected)

        current = {(worker, job.started) for worker, job in jobs.items()}
        self._long_runs &= current
        if self._run_alert <= 0:
            return
        for worker, job in jobs.items():
            elapsed = now - job.started
            if elapsed < self._run_alert or (worker, job.started) in self._long_runs:
                continue
            self._long_runs.add((worker, job.started))
            detail = self._detail(job)
            self._alert(
                alerts.ServiceAlert.RUN_TOO_LONG,
                f"{job.label} has been running for {elapsed:.0f}s on {worker}"
                + (f"; {detail}" if detail else "")
                + "; everything queued behind it waits",
                level=logging.ERROR,
                worker=worker,
                job=job.label,
                elapsed_seconds=round(elapsed),
            )

    @staticmethod
    def _detail(job: Job) -> str | None:
        if job.detail is None:
            return None
        try:
            return job.detail()
        except Exception:
            # Computed from loop-owned state on another thread; best effort.
            return None

    @staticmethod
    def _emit(kind: alerts.ServiceAlert, message: str, **fields) -> None:
        emit_bounded(lambda: alerts.service_alert(kind, message, **fields))


def start(loop: asyncio.AbstractEventLoop | None = None) -> Watchdog | None:
    """Start the watchdog from settings, on the running loop; ``None`` if disabled."""
    if settings.watchdog_stall_seconds <= 0:
        logger.info("Watchdog disabled (WATCHDOG_STALL_SECONDS=0)")
        return None
    watchdog = Watchdog(
        loop or asyncio.get_running_loop(),
        probe_seconds=settings.watchdog_probe_seconds,
        stall_seconds=settings.watchdog_stall_seconds,
        run_alert_seconds=settings.watchdog_run_alert_seconds,
    )
    watchdog.start()
    return watchdog
