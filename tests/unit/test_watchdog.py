"""Tests for the server watchdog -- 100% branch coverage."""

import asyncio
import logging
import sys
import threading
import types

import pytest

from soliplex.agents import alerts
from soliplex.agents import watchdog
from soliplex.agents.config import settings

Kind = alerts.ServiceAlert


class FakeLoop:
    """Records what the watchdog posts; the test decides when it runs."""

    def __init__(self):
        self.callbacks = []
        self.executor = []
        self.closed = False
        self.executor_down = False

    def call_soon_threadsafe(self, callback):
        if self.closed:
            raise RuntimeError("Event loop is closed")
        self.callbacks.append(callback)

    def run_in_executor(self, executor, fn):
        if self.executor_down:
            raise RuntimeError("cannot schedule new futures after shutdown")
        self.executor.append(fn)

    def run_callbacks(self):
        callbacks, self.callbacks = self.callbacks, []
        for callback in callbacks:
            callback()

    def run_executor(self):
        jobs, self.executor = self.executor, []
        for job in jobs:
            job()


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class Recorder:
    def __init__(self):
        self.alerts = []
        self.exits = []

    def alert(self, kind, message, **fields):
        self.alerts.append((kind, message, fields))

    def exit(self, reason, **fields):
        self.exits.append((reason, fields))

    def kinds(self):
        return [kind for kind, _, _ in self.alerts]


@pytest.fixture
def rig():
    """A watchdog over a fake loop, clock, thread state and fd count."""

    class Rig:
        def __init__(self):
            self.loop = FakeLoop()
            self.clock = Clock()
            self.rec = Recorder()
            self.state = "S"
            self.fds = None
            self.progress = watchdog.Progress(clock=self.clock)
            self.dog = watchdog.Watchdog(
                self.loop,
                probe_seconds=5,
                stall_seconds=120,
                run_alert_seconds=600,
                clock=self.clock,
                tracker=self.progress,
                state_of=lambda tid: self.state,
                wchan_of=lambda tid: "nfs_wait",
                fds=lambda: self.fds,
                alert=self.rec.alert,
                exit=self.rec.exit,
            )
            self.dog._tid = 42

        def tick(self, advance=0.0):
            self.clock.now += advance
            self.dog.tick()

    return Rig()


class TestLoopProbe:
    def test_a_responsive_loop_never_exits(self, rig):
        for _ in range(100):
            rig.tick(5)
            rig.loop.run_callbacks()
            rig.loop.run_executor()
        assert rig.rec.exits == []
        assert rig.rec.alerts == []

    def test_a_loop_blocked_in_user_space_exits_after_the_stall(self, rig):
        rig.tick()  # posts the probe, which never runs
        rig.tick(119)
        assert rig.rec.exits == []
        rig.tick(1)
        assert rig.rec.exits == [("event loop blocked for 120s (thread state S)", {})]

    def test_without_a_thread_id_the_state_is_unknown(self, rig):
        rig.dog._tid = None
        rig.tick()
        rig.tick(120)
        assert rig.rec.exits == [("event loop blocked for 120s (thread state unknown)", {})]

    def test_a_loop_blocked_in_the_kernel_alerts_once_and_does_not_exit(self, rig):
        rig.state = "D"
        rig.tick()
        rig.tick(60)
        assert rig.rec.alerts == []  # in D, but not yet for a full stall
        rig.tick(60)
        rig.tick(60)
        assert rig.rec.exits == []
        ((kind, message, fields),) = rig.rec.alerts
        assert kind is Kind.LOOP_BLOCKED_IN_KERNEL
        assert "blocked for 120s in an uninterruptible kernel wait (wchan=nfs_wait)" in message
        assert fields == {"wchan": "nfs_wait", "blocked_seconds": 120}

    def test_leaving_d_needs_a_further_full_stall_before_exiting(self, rig):
        rig.state = "D"
        rig.tick()
        rig.tick(200)  # alerted, last seen in D at t+200
        rig.state = "S"
        rig.tick(119)
        assert rig.rec.exits == []
        rig.tick(1)
        assert len(rig.rec.exits) == 1

    def test_a_loop_slowly_working_in_and_out_of_d_is_not_a_hang(self, rig):
        rig.tick()
        for step in range(40):
            rig.state = "D" if step % 2 else "R"
            rig.tick(10)
        assert rig.rec.exits == []

    def test_recovery_after_a_kernel_block_is_reported(self, rig):
        rig.state = "D"
        rig.tick()
        rig.tick(130)
        rig.loop.run_callbacks()
        rig.loop.run_executor()
        rig.tick(5)
        assert rig.rec.kinds() == [Kind.LOOP_BLOCKED_IN_KERNEL, Kind.RECOVERED]
        _, message, fields = rig.rec.alerts[-1]
        assert message == "Event loop responsive again after about 135s"
        assert fields == {"level": logging.WARNING, "recovered": "loop_blocked_in_kernel"}
        # And it can alert again for the next block.
        rig.tick(130)
        assert rig.rec.kinds()[-1] is Kind.LOOP_BLOCKED_IN_KERNEL

    def test_unreadable_state_alerts_once_and_never_exits(self, rig):
        rig.dog._exit_on_stall = False
        rig.state = None
        rig.tick()
        rig.tick(119)
        assert rig.rec.alerts == []
        rig.tick(1)
        rig.tick(300)
        assert rig.rec.exits == []
        ((kind, message, fields),) = rig.rec.alerts
        assert kind is Kind.LOOP_STALLED
        assert message.startswith("Event loop blocked for 120s; its thread state can't be read")
        assert fields == {"blocked_seconds": 120}
        rig.loop.run_callbacks()
        rig.loop.run_executor()
        rig.tick(5)
        assert rig.rec.kinds() == [Kind.LOOP_STALLED, Kind.RECOVERED]
        assert rig.rec.alerts[-1][2]["recovered"] == "loop_stalled"

    def test_a_closed_loop_stops_the_watchdog(self, rig):
        rig.loop.closed = True
        rig.tick()
        assert rig.dog._stop.is_set()


class TestExecutorProbe:
    def _responsive_loop_tick(self, rig, advance):
        rig.tick(advance)
        rig.loop.run_callbacks()

    def test_a_stuck_pool_alerts_once_measured_from_submission(self, rig):
        self._responsive_loop_tick(rig, 0)  # probe submitted at t=1000
        self._responsive_loop_tick(rig, 119)
        assert rig.rec.alerts == []
        self._responsive_loop_tick(rig, 1)
        self._responsive_loop_tick(rig, 50)
        ((kind, message, fields),) = rig.rec.alerts
        assert kind is Kind.EXECUTOR_STALLED
        assert "run nothing for 120s" in message
        assert fields == {"stalled_seconds": 120}
        rig.loop.run_executor()
        self._responsive_loop_tick(rig, 5)
        assert rig.rec.kinds() == [Kind.EXECUTOR_STALLED, Kind.RECOVERED]
        assert rig.rec.alerts[-1][2]["recovered"] == "executor_stalled"
        assert rig.rec.exits == []

    def test_time_the_loop_was_blocked_is_not_blamed_on_the_pool(self, rig):
        rig.state = "D"  # keeps the loop check from exiting
        rig.tick()
        rig.tick(500)  # the submit callback never ran
        assert Kind.EXECUTOR_STALLED not in rig.rec.kinds()

    def test_a_shut_down_executor_is_not_a_stall(self, rig):
        rig.loop.executor_down = True
        self._responsive_loop_tick(rig, 0)
        assert rig.dog._exec_probe.done.is_set()


class TestFileDescriptors:
    @pytest.mark.parametrize("usage", [None, (500, 1000)])
    def test_unknown_or_low_usage_is_quiet(self, rig, usage):
        rig.fds = usage
        rig.tick()
        assert rig.rec.alerts == []
        assert rig.rec.exits == []

    def test_high_usage_alerts_once_and_recovers(self, rig):
        rig.fds = (850, 1000)
        rig.tick()
        rig.tick()
        rig.fds = (100, 1000)
        rig.tick()
        rig.tick()
        assert rig.rec.kinds() == [Kind.FDS_HIGH, Kind.RECOVERED]
        kind, message, fields = rig.rec.alerts[0]
        assert message == "850 of 1000 file descriptors open (85%); the server exits at 95%"
        assert fields == {"level": logging.ERROR, "open_fds": 850, "fd_limit": 1000}

    def test_exhaustion_exits(self, rig):
        rig.fds = (960, 1000)
        rig.tick()
        assert rig.rec.exits == [("960 of 1000 file descriptors open", {"open_fds": 960, "fd_limit": 1000})]
        assert rig.rec.alerts == []


class TestProgress:
    def test_a_missing_heartbeat_alerts_once_and_recovers(self, rig):
        rig.progress.expect("manifest reconciler", 300)
        rig.tick(299)
        assert rig.rec.alerts == []
        rig.tick(1)
        rig.tick(60)
        ((kind, message, fields),) = rig.rec.alerts
        assert kind is Kind.HEARTBEAT_STALLED
        assert message == "The manifest reconciler has not completed for 300s; nothing new is being scheduled"
        assert fields == {"level": logging.ERROR, "heartbeat": "manifest reconciler", "late_seconds": 300}
        rig.progress.beat("manifest reconciler")
        rig.tick(1)
        assert rig.rec.kinds() == [Kind.HEARTBEAT_STALLED, Kind.RECOVERED]

    def test_zero_never_alerts(self, rig):
        rig.progress.expect("manifest reconciler", 0)
        rig.tick(10_000)
        assert rig.rec.alerts == []

    def test_a_forgotten_heartbeat_is_dropped(self, rig):
        rig.progress.expect("manifest reconciler", 10)
        rig.tick(20)
        rig.progress.forget("manifest reconciler")
        rig.tick(1)
        assert rig.dog._late == set()

    def test_a_long_job_alerts_once_with_its_detail(self, rig):
        rig.progress.job_started("manifest_run_worker", "Manifest 'a' run", detail=lambda: "queued behind it: b")
        rig.tick(599)
        assert rig.rec.alerts == []
        rig.tick(1)
        rig.tick(100)
        ((kind, message, fields),) = rig.rec.alerts
        assert kind is Kind.RUN_TOO_LONG
        assert message == (
            "Manifest 'a' run has been running for 600s on manifest_run_worker; queued behind it: b; "
            "everything queued behind it waits"
        )
        assert fields == {
            "level": logging.ERROR,
            "worker": "manifest_run_worker",
            "job": "Manifest 'a' run",
            "elapsed_seconds": 600,
        }

    def test_the_next_job_on_the_same_worker_can_alert_again(self, rig):
        rig.progress.job_started("w", "first")
        rig.tick(600)
        rig.progress.job_finished("w")
        rig.tick(1)
        assert rig.dog._long_runs == set()
        rig.progress.job_started("w", "second")
        rig.tick(600)
        assert [fields["job"] for _, _, fields in rig.rec.alerts] == ["first", "second"]
        assert rig.rec.alerts[0][1] == "first has been running for 600s on w; everything queued behind it waits"

    def test_a_failing_detail_is_left_out(self, rig):
        rig.progress.job_started("w", "job", detail=lambda: 1 / 0)
        rig.tick(600)
        assert rig.rec.alerts[0][1] == "job has been running for 600s on w; everything queued behind it waits"

    def test_run_alerts_can_be_turned_off(self, rig):
        rig.dog._run_alert = 0
        rig.progress.job_started("w", "job")
        rig.tick(100_000)
        assert rig.rec.alerts == []


class TestProgressTracker:
    def test_records_and_snapshots(self):
        clock = Clock(5.0)
        tracker = watchdog.Progress(clock=clock)
        tracker.expect("hb", 30)
        clock.now = 7.0
        tracker.beat("hb")
        tracker.job_started("w", "job")
        expected, beats, jobs = tracker.snapshot()
        assert expected == {"hb": 30}
        assert beats == {"hb": 7.0}
        assert jobs == {"w": watchdog.Job("job", 7.0, None)}
        tracker.job_finished("w")
        tracker.job_finished("w")  # idempotent
        tracker.forget("hb")
        tracker.forget("hb")
        assert tracker.snapshot() == ({}, {}, {})
        tracker.expect("hb", 1)
        tracker.reset()
        assert tracker.snapshot() == ({}, {}, {})


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_runs_ticks_on_its_own_thread_until_stopped(self, monkeypatch):
        monkeypatch.setattr(watchdog, "_register_dump_signal", lambda: True)
        monkeypatch.setattr(watchdog, "_unregister_dump_signal", lambda: None)
        ticked = threading.Event()
        dog = watchdog.Watchdog(asyncio.get_running_loop(), probe_seconds=0.01, stall_seconds=60, run_alert_seconds=0)
        monkeypatch.setattr(dog, "tick", ticked.set)
        dog.start()
        assert dog._tid == threading.get_native_id()
        assert await asyncio.to_thread(ticked.wait, 5)
        dog.stop()
        assert not dog._thread.is_alive()

    @pytest.mark.asyncio
    async def test_real_ticks_against_a_live_loop(self, monkeypatch):
        monkeypatch.setattr(watchdog, "_register_dump_signal", lambda: True)
        monkeypatch.setattr(watchdog, "_unregister_dump_signal", lambda: None)
        rec = Recorder()
        dog = watchdog.Watchdog(
            asyncio.get_running_loop(),
            probe_seconds=0.01,
            stall_seconds=60,
            run_alert_seconds=0,
            tracker=watchdog.Progress(),
            alert=rec.alert,
            exit=rec.exit,
        )
        submitted = []
        real_submit = dog._submit
        monkeypatch.setattr(dog, "_submit", lambda probe: (submitted.append(probe), real_submit(probe)))
        dog.start()
        await asyncio.sleep(0.2)  # the loop answers, the pool runs
        dog.stop()
        assert rec.exits == []
        assert rec.alerts == []
        # The last probe may still be in flight when stopped; earlier ones ran.
        assert any(probe.done.is_set() for probe in submitted)

    def test_a_failing_tick_is_logged_and_the_thread_goes_on(self, monkeypatch, caplog):
        dog = watchdog.Watchdog(FakeLoop(), probe_seconds=0.001, stall_seconds=60, run_alert_seconds=0)
        calls = []

        def tick():
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("boom")
            dog._stop.set()

        monkeypatch.setattr(dog, "tick", tick)
        with caplog.at_level(logging.ERROR, logger="soliplex.agents.watchdog"):
            dog._run()
        assert len(calls) == 2
        assert "Watchdog tick failed" in caplog.text

    @pytest.mark.parametrize(
        "has_procfs, state, exits",
        [
            (True, "R", True),  # Linux, /proc readable
            (True, None, False),  # Linux, /proc unreadable: alert only
            (False, None, True),  # no /proc expected: no kernel waits to confuse
        ],
    )
    def test_self_check_at_start(self, monkeypatch, caplog, has_procfs, state, exits):
        monkeypatch.setattr(watchdog, "_register_dump_signal", lambda: True)
        monkeypatch.setattr(watchdog, "_unregister_dump_signal", lambda: None)
        seen = []
        dog = watchdog.Watchdog(
            FakeLoop(),
            probe_seconds=1,
            stall_seconds=60,
            run_alert_seconds=0,
            state_of=lambda tid: seen.append(tid) or state,
            has_procfs=has_procfs,
        )
        with caplog.at_level(logging.WARNING, logger="soliplex.agents.watchdog"):
            dog.start()
        dog.stop()
        assert dog._exit_on_stall is exits
        assert ("cannot read /proc" in caplog.text) is not exits
        assert seen == ([threading.get_native_id()] if has_procfs else [])

    def test_procfs_defaults_to_linux(self, monkeypatch):
        monkeypatch.setattr(watchdog.sys, "platform", "linux")
        assert watchdog.Watchdog(FakeLoop(), probe_seconds=1, stall_seconds=60, run_alert_seconds=0)._has_procfs
        monkeypatch.setattr(watchdog.sys, "platform", "win32")
        assert not watchdog.Watchdog(FakeLoop(), probe_seconds=1, stall_seconds=60, run_alert_seconds=0)._has_procfs

    def test_stop_without_start(self, monkeypatch):
        monkeypatch.setattr(watchdog, "_unregister_dump_signal", lambda: None)
        watchdog.Watchdog(FakeLoop(), probe_seconds=1, stall_seconds=60, run_alert_seconds=0).stop()

    def test_disabled_by_zero_stall(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "watchdog_stall_seconds", 0.0)
        with caplog.at_level(logging.INFO, logger="soliplex.agents.watchdog"):
            assert watchdog.start(FakeLoop()) is None
        assert "Watchdog disabled" in caplog.text

    @pytest.mark.asyncio
    async def test_start_from_settings(self, monkeypatch):
        monkeypatch.setattr(watchdog, "_register_dump_signal", lambda: True)
        monkeypatch.setattr(watchdog, "_unregister_dump_signal", lambda: None)
        monkeypatch.setattr(settings, "watchdog_probe_seconds", 0.5)
        monkeypatch.setattr(settings, "watchdog_stall_seconds", 30.0)
        monkeypatch.setattr(settings, "watchdog_run_alert_seconds", 90.0)
        dog = watchdog.start()
        try:
            assert dog._loop is asyncio.get_running_loop()
            assert (dog._probe_seconds, dog._stall, dog._run_alert) == (0.5, 30.0, 90.0)
        finally:
            dog.stop()

    def test_default_alert_goes_to_the_alerts_logger(self, caplog):
        dog = watchdog.Watchdog(FakeLoop(), probe_seconds=1, stall_seconds=60, run_alert_seconds=0)
        with caplog.at_level(logging.INFO, logger=alerts.LOGGER_NAME):
            dog._alert(Kind.FDS_HIGH, "many fds", level=logging.ERROR, open_fds=9)
        (record,) = [r for r in caplog.records if r.name == alerts.LOGGER_NAME]
        assert record.levelno == logging.ERROR
        assert record.alert == "fds_high"
        assert record.open_fds == 9
        assert dog._exit is watchdog.fatal_exit


class TestDumpSignal:
    def test_registers_where_the_platform_has_both(self, monkeypatch):
        calls = []
        monkeypatch.setattr(watchdog.faulthandler, "register", lambda *a, **k: calls.append(("reg", a, k)), raising=False)
        monkeypatch.setattr(watchdog.faulthandler, "unregister", lambda *a: calls.append(("unreg", a)), raising=False)
        monkeypatch.setattr(watchdog.signal, "SIGUSR1", 10, raising=False)
        assert watchdog._register_dump_signal() is True
        watchdog._unregister_dump_signal()
        assert calls == [("reg", (10,), {"all_threads": True}), ("unreg", (10,))]

    def test_skipped_without_sigusr1(self, monkeypatch):
        monkeypatch.delattr(watchdog.signal, "SIGUSR1", raising=False)
        assert watchdog._register_dump_signal() is False
        watchdog._unregister_dump_signal()

    def test_skipped_without_faulthandler_register(self, monkeypatch):
        monkeypatch.setattr(watchdog.signal, "SIGUSR1", 10, raising=False)
        monkeypatch.delattr(watchdog.faulthandler, "register", raising=False)
        monkeypatch.delattr(watchdog.faulthandler, "unregister", raising=False)
        assert watchdog._register_dump_signal() is False
        watchdog._unregister_dump_signal()


class TestFatalExit:
    @pytest.fixture
    def exited(self, monkeypatch):
        codes = []
        monkeypatch.setattr(watchdog, "_exit", codes.append)
        monkeypatch.setattr(watchdog, "FATAL_DRAIN_SECONDS", 0)
        return codes

    def test_dumps_alerts_and_exits_70(self, exited, monkeypatch, caplog):
        dumps = []
        monkeypatch.setattr(watchdog.faulthandler, "dump_traceback", lambda **k: dumps.append(k))
        with caplog.at_level(logging.CRITICAL, logger=alerts.LOGGER_NAME):
            watchdog.fatal_exit("event loop blocked for 120s", open_fds=3)
        assert dumps == [{"all_threads": True}]
        (record,) = [r for r in caplog.records if r.name == alerts.LOGGER_NAME]
        assert record.levelno == logging.CRITICAL
        assert record.alert == "fatal_exit"
        assert record.reason == "event loop blocked for 120s"
        assert record.open_fds == 3
        assert record.getMessage() == ("soliplex-agents is exiting (code 70) to be restarted: event loop blocked for 120s")
        assert exited == [70]

    def test_a_hanging_alert_does_not_hold_up_the_exit(self, exited, monkeypatch):
        release = threading.Event()
        monkeypatch.setattr(watchdog.faulthandler, "dump_traceback", lambda **k: None)
        monkeypatch.setattr(watchdog.alerts, "service_alert", lambda *a, **k: release.wait(5))
        monkeypatch.setattr(watchdog, "ALERT_TIMEOUT", 0.05)
        monkeypatch.setattr(watchdog, "FATAL_DRAIN_SECONDS", 99)  # would hang if reached
        watchdog.fatal_exit("stuck")
        release.set()
        assert exited == [70]

    def test_a_failing_dump_or_flush_is_ignored(self, exited, monkeypatch):
        def broken(**kwargs):
            raise ValueError("no fileno")

        class BadHandler(logging.Handler):
            def emit(self, record):
                pass

            def flush(self):
                raise OSError("disk full")

        monkeypatch.setattr(watchdog.faulthandler, "dump_traceback", broken)
        handler = BadHandler()
        alerts.logger.addHandler(handler)
        try:
            watchdog.fatal_exit("x")
        finally:
            alerts.logger.removeHandler(handler)
        assert exited == [70]


class TestEmitBounded:
    def test_reports_whether_it_finished(self):
        assert watchdog.emit_bounded(lambda: None) is True
        release = threading.Event()
        assert watchdog.emit_bounded(lambda: release.wait(5), timeout=0.05) is False
        release.set()

    def test_exceptions_are_swallowed(self):
        assert watchdog.emit_bounded(lambda: 1 / 0) is True


class TestProc:
    @pytest.fixture
    def proc(self, tmp_path, monkeypatch):
        monkeypatch.setattr(watchdog, "_PROC", tmp_path)
        task = tmp_path / "self" / "task" / "42"
        task.mkdir(parents=True)
        return tmp_path

    def test_thread_state_parses_past_a_tricky_comm(self, proc):
        (proc / "self" / "task" / "42" / "stat").write_text("42 (a (b) c) D 1 42 42 0 -1\n")
        assert watchdog.thread_state(42) == "D"

    def test_thread_state_unknown(self, proc):
        assert watchdog.thread_state(42) is None  # no stat file
        (proc / "self" / "task" / "42" / "stat").write_text("42 (truncated)")
        assert watchdog.thread_state(42) is None

    def test_wchan(self, proc):
        (proc / "self" / "task" / "42" / "wchan").write_text("rpc_wait_bit_killable")
        (proc / "7").mkdir()
        (proc / "7" / "wchan").write_text("0\n")
        assert watchdog.thread_wchan(42) == "rpc_wait_bit_killable"
        assert watchdog.process_wchan(7) == "0"
        (proc / "7" / "wchan").write_text("")
        assert watchdog.process_wchan(7) is None
        assert watchdog.process_wchan(8) is None

    def test_fd_usage(self, proc, monkeypatch):
        assert watchdog.fd_usage() is None  # no fd dir
        fd = proc / "self" / "fd"
        fd.mkdir()
        for name in ("0", "1", "2"):
            (fd / name).write_text("")
        monkeypatch.setattr(watchdog, "_nofile_limit", lambda: 1024)
        assert watchdog.fd_usage() == (3, 1024)
        monkeypatch.setattr(watchdog, "_nofile_limit", lambda: None)
        assert watchdog.fd_usage() is None


class TestNofileLimit:
    def _resource(self, monkeypatch, soft):
        fake = types.SimpleNamespace(RLIMIT_NOFILE=7, RLIM_INFINITY=-1, getrlimit=lambda which: (soft, soft))
        monkeypatch.setitem(sys.modules, "resource", fake)

    def test_the_soft_limit(self, monkeypatch):
        self._resource(monkeypatch, 1024)
        assert watchdog._nofile_limit() == 1024

    @pytest.mark.parametrize("soft", [-1, 0])
    def test_unlimited_or_nonsense_is_unknown(self, monkeypatch, soft):
        self._resource(monkeypatch, soft)
        assert watchdog._nofile_limit() is None

    def test_no_resource_module(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "resource", None)
        assert watchdog._nofile_limit() is None


class TestWorkerSupervisor:
    @pytest.fixture
    def restarts(self):
        return []

    @pytest.fixture
    def supervisor(self, restarts):
        return watchdog.WorkerSupervisor("w", lambda: restarts.append(1))

    @staticmethod
    async def _finish(supervisor, coro):
        task = asyncio.create_task(coro)
        supervisor.watch(task)
        try:
            await task
        except BaseException:  # noqa: S110 - the supervisor is what's under test
            pass
        await asyncio.sleep(0)  # let the done-callback run

    @staticmethod
    async def _raises():
        raise ValueError("bad")

    @staticmethod
    async def _returns():
        return None

    @staticmethod
    def _records(caplog):
        return [r for r in caplog.records if r.name == alerts.LOGGER_NAME]

    @pytest.mark.asyncio
    async def test_a_dead_worker_is_restarted_and_reported(self, supervisor, restarts, caplog):
        watchdog.progress.job_started("w", "job")
        with caplog.at_level(logging.ERROR):
            await self._finish(supervisor, self._raises())
        assert restarts == [1]
        (record,) = self._records(caplog)
        assert record.levelno == logging.ERROR
        assert record.alert == "worker_restarted"
        assert record.cause == "ValueError: bad"
        assert record.getMessage() == "Queue worker 'w' ended unexpectedly (ValueError: bad); restarted it"
        assert "ended with an exception" in caplog.text
        assert "w" not in watchdog.progress.snapshot()[2]

    @pytest.mark.asyncio
    async def test_dying_again_inside_the_window_leaves_it_down(self, supervisor, restarts, caplog):
        with caplog.at_level(logging.ERROR):
            await self._finish(supervisor, self._raises())
            await self._finish(supervisor, self._returns())
        assert restarts == [1]
        records = self._records(caplog)
        assert [r.alert for r in records] == ["worker_restarted", "worker_down"]
        assert records[1].levelno == logging.CRITICAL
        assert records[1].cause == "returned"
        assert "leaving it down" in records[1].getMessage()

    @pytest.mark.asyncio
    async def test_reset_forgets_earlier_restarts(self, supervisor, restarts, caplog):
        with caplog.at_level(logging.ERROR):
            await self._finish(supervisor, self._raises())
            supervisor.reset()
            await self._finish(supervisor, self._raises())
        assert restarts == [1, 1]

    @pytest.mark.asyncio
    async def test_zero_run_alert_uses_the_default_window(self, supervisor, restarts, monkeypatch, caplog):
        monkeypatch.setattr(settings, "watchdog_run_alert_seconds", 0.0)
        with caplog.at_level(logging.ERROR):
            await self._finish(supervisor, self._raises())
            await self._finish(supervisor, self._raises())
        assert restarts == [1]
        assert "within 3600s of its last restart" in self._records(caplog)[-1].getMessage()

    @pytest.mark.asyncio
    async def test_a_leaked_cancellation_counts_as_a_death(self, supervisor, restarts, caplog):
        async def leaks():
            raise asyncio.CancelledError

        with caplog.at_level(logging.ERROR):
            await self._finish(supervisor, leaks())
        assert restarts == [1]
        assert self._records(caplog)[0].cause == "cancelled"

    @pytest.mark.asyncio
    async def test_a_deliberate_stop_is_not_a_death(self, supervisor, restarts):
        supervisor.watch(asyncio.create_task(asyncio.sleep(10)))
        supervisor.stop()
        supervisor._task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert restarts == []

    @pytest.mark.asyncio
    async def test_a_replaced_task_is_ignored(self, supervisor, restarts):
        old = asyncio.create_task(self._raises())
        supervisor.watch(old)
        supervisor._task = asyncio.create_task(asyncio.sleep(0))
        with pytest.raises(ValueError, match="bad"):
            await old
        await asyncio.sleep(0)
        assert restarts == []
        await supervisor._task
