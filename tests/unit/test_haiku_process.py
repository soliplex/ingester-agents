"""Tests for the traced haiku subprocess runner — 100% branch coverage."""

import asyncio
import logging
import signal
import sys
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from opentelemetry.trace import StatusCode

from soliplex.agents.config import settings
from soliplex.agents.manifest import haiku_process

_EXEC = "soliplex.agents.manifest.haiku_process.asyncio.create_subprocess_exec"
_LOGGER = "soliplex.agents.manifest.haiku_process"


class _FakeStream:
    """Stand-in for asyncio.StreamReader: one chunk per read, then EOF or a hang."""

    def __init__(self, chunks, hang=False):
        self._chunks = list(chunks)
        self._hang = hang

    async def read(self, n=-1):
        if self._chunks:
            return self._chunks.pop(0)
        if self._hang:
            await asyncio.Event().wait()
        return b""


def _fake_proc(returncode=0, stdout=(b"ok\n",), stderr=(), hang=False):
    proc = MagicMock()
    proc.stdout = _FakeStream(stdout, hang=hang)
    proc.stderr = _FakeStream(stderr)
    proc.returncode = returncode
    proc.kill = MagicMock()
    proc.wait = AsyncMock()
    return proc


def _stream(chunk_bytes=16, flush_seconds=1000.0, max_bytes=0):
    return haiku_process._StreamLog(
        "load", "src", "stderr", chunk_bytes=chunk_bytes, flush_seconds=flush_seconds, max_bytes=max_bytes
    )


def _parts(caplog):
    """The logged parts, as (header, body) pairs."""
    return [
        tuple(r.getMessage().split("\n", 1))
        for r in caplog.records
        if r.name == _LOGGER and " part " in r.getMessage().split("\n", 1)[0]
    ]


@pytest.fixture(autouse=True)
def _clean_abandoned(monkeypatch):
    """Each test starts with no abandoned children and nothing refused."""
    monkeypatch.setattr(haiku_process, "_abandoned", {})
    monkeypatch.setattr(haiku_process, "_reapers", set())
    monkeypatch.setattr(haiku_process, "_refused_sources", set())
    monkeypatch.setattr(haiku_process, "_limit_refused", False)


@pytest.fixture
def killed(monkeypatch):
    """Record process-group kills instead of sending them (fake procs have no real pid)."""
    kill = MagicMock()
    monkeypatch.setattr(haiku_process, "_kill_group", kill)
    return kill


async def _run(proc, **kwargs):
    args = {"operation": "load", "source": "src", "env": {}, "cwd": None, "timeout": 30} | kwargs
    with patch(_EXEC, new_callable=AsyncMock, return_value=proc) as mock_exec:
        run = await haiku_process.run_haiku(["haiku-ingester", "--config=/my cfg.yaml", "run-batch"], **args)
    return run, mock_exec


class TestTailBuffer:
    def test_keeps_everything_under_the_limit(self):
        buffer = haiku_process._TailBuffer(limit=100)
        buffer.add(b"a  \r\nb\n")
        assert buffer.text() == "a\nb"
        assert buffer.total == 7

    def test_keeps_only_the_tail_and_drops_the_partial_line(self):
        buffer = haiku_process._TailBuffer(limit=8)
        buffer.add(b"first line\nsecond\n")
        # 18 bytes seen, the last 8 kept ("\nsecond\n"); its leading fragment is dropped.
        assert buffer.total == 18
        assert buffer.text() == "second"

    def test_undecodable_bytes_are_replaced(self):
        buffer = haiku_process._TailBuffer()
        buffer.add(b"\xff ok\n")
        assert buffer.text() == "� ok"


def test_tail_takes_last_lines():
    assert haiku_process.tail("a\nb\nc", lines=2) == "b\nc"


class TestStreamLog:
    """Output is logged in parts: nothing lost, nothing logged line by line."""

    def test_small_output_is_one_part_at_flush(self, caplog):
        stream = _stream()
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.add(b"one\ntwo\n")
            assert _parts(caplog) == []
            stream.flush(final=True)
        assert _parts(caplog) == [("haiku load src stderr output part 1:", "one\ntwo")]
        assert stream.parts == 1
        assert stream.logged_bytes == 8

    def test_full_chunks_split_at_the_last_line_break(self, caplog):
        stream = _stream(chunk_bytes=16)
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.add(b"aaaa\nbbbb\ncccc\ndddd\neeee\n")
            stream.flush(final=True)
        # Each part ends on a line: no line is split between two records.
        assert [body for _, body in _parts(caplog)] == ["aaaa\nbbbb\ncccc", "dddd\neeee"]

    def test_carriage_return_counts_as_a_line_break(self, caplog):
        stream = _stream(chunk_bytes=12)
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.add(b"10%\r20%\r30%\r40%\r")
            stream.flush(final=True)
        assert [body for _, body in _parts(caplog)] == ["10%\n20%\n30%", "40%"]

    def test_output_with_no_line_break_is_cut_at_the_limit(self, caplog):
        stream = _stream(chunk_bytes=4)
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.add(b"abcdefghij")
            stream.flush(final=True)
        assert [body for _, body in _parts(caplog)] == ["abcd", "efgh", "ij"]

    def test_a_character_cut_by_the_limit_is_completed_in_the_next_part(self, caplog):
        # "é" is two bytes; a 4-byte limit cuts it after its first byte.
        stream = _stream(chunk_bytes=4)
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.add("abcé".encode())
            stream.flush(final=True)
        assert [body for _, body in _parts(caplog)] == ["abc", "é"]

    def test_pending_output_is_flushed_after_the_interval(self, caplog):
        stream = _stream(chunk_bytes=1024, flush_seconds=30)
        clock = [1000.0]
        with (
            patch("soliplex.agents.manifest.haiku_process.time.monotonic", side_effect=lambda: clock[0]),
            caplog.at_level(logging.INFO, logger=_LOGGER),
        ):
            stream._last_flush = clock[0]
            stream.add(b"early\n")
            assert _parts(caplog) == []
            clock[0] += 31
            stream.add(b"later\n")
        assert [body for _, body in _parts(caplog)] == ["early\nlater"]

    def test_flush_with_nothing_pending_logs_nothing(self, caplog):
        # What a quiet reader triggers before the child has written anything.
        stream = _stream()
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.flush()
        assert _parts(caplog) == []

    def test_blank_output_is_not_a_part(self, caplog):
        stream = _stream()
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.add(b"\n\r\n")
            stream.flush(final=True)
            stream.flush(final=True)
        assert _parts(caplog) == []
        assert stream.parts == 0

    def test_cap_stops_logging_once_and_counts_the_rest(self, caplog):
        stream = _stream(chunk_bytes=4, max_bytes=8)
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            stream.add(b"aaa\nbbb\nccc\nd")
            # A later part that would fit under the cap is still not logged.
            stream.add(b"\n")
            stream.flush(final=True)
        assert [body for _, body in _parts(caplog)] == ["aaa", "bbb"]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].getMessage() == (
            "haiku load src stderr output exceeded 8 bytes; the rest is counted but not logged"
        )
        assert stream.dropped_bytes == 6
        assert stream.total == 14
        assert stream.tail.text() == "aaa\nbbb\nccc\nd"


class TestDrain:
    @pytest.mark.asyncio
    async def test_quiet_reader_flushes_pending_output(self, caplog):
        class _Quiet:
            """Delivers a chunk, goes quiet past the flush interval, then EOF."""

            def __init__(self):
                self._reads = 0

            async def read(self, n=-1):
                self._reads += 1
                if self._reads == 1:
                    return b"progress\n"
                if self._reads == 2:
                    await asyncio.sleep(1)  # outlasts the 0.01s interval
                return b""

        stream = _stream(chunk_bytes=1024, flush_seconds=0.01)
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            await haiku_process._drain(_Quiet(), stream, 0.01)
        # Logged while the reader was quiet, before EOF.
        assert [body for _, body in _parts(caplog)] == ["progress"]


class TestRunHaiku:
    @pytest.mark.asyncio
    async def test_success_opens_a_span_and_logs_output_in_parts(self, spans, caplog):
        proc = _fake_proc(returncode=0, stdout=[b"step 1\n", b"done\n"], stderr=[b"note\n"])
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            run, mock_exec = await _run(proc, attributes={"haiku.db": "/db"})

        assert run == haiku_process.HaikuRun(returncode=0, timed_out=False, stdout="step 1\ndone", stderr="note")
        assert mock_exec.call_args.args == ("haiku-ingester", "--config=/my cfg.yaml", "run-batch")
        assert sorted(_parts(caplog)) == [
            ("haiku load src stderr output part 1:", "note"),
            ("haiku load src stdout output part 1:", "step 1\ndone"),
        ]
        (span,) = spans.all()
        assert span.name == "haiku load"
        assert span.attributes["logfire.msg"] == "haiku load src"
        assert span.attributes["haiku.trace_wrapper"] is False
        assert span.attributes["haiku.cli"] == "haiku-ingester '--config=/my cfg.yaml' run-batch"
        assert span.attributes["haiku.operation"] == "load"
        assert span.attributes["haiku.source"] == "src"
        assert span.attributes["haiku.db"] == "/db"
        assert span.attributes["haiku.returncode"] == 0
        assert span.attributes["haiku.timed_out"] is False
        assert span.attributes["haiku.stdout_bytes"] == len(b"step 1\ndone\n")
        assert span.attributes["haiku.stdout_parts"] == 1
        assert span.attributes["haiku.stderr_parts"] == 1
        assert span.attributes["haiku.output_dropped_bytes"] == 0
        # Output is in log messages, not attributes: Logfire's scrubber blanks
        # an attribute value containing "auth", "session", ...
        assert "haiku.stderr_tail" not in span.attributes
        assert span.status.status_code is StatusCode.UNSET
        assert "Starting haiku load for source 'src': haiku-ingester" in caplog.text
        assert "haiku load for source 'src' completed" in caplog.text

    @pytest.mark.asyncio
    async def test_settings_shape_the_parts(self, spans, caplog, monkeypatch):
        monkeypatch.setattr(settings, "haiku_output_chunk_bytes", 4, raising=False)
        monkeypatch.setattr(settings, "haiku_output_max_bytes", 8, raising=False)
        proc = _fake_proc(stdout=[b"aaa\nbbb\nccc\n"])
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            await _run(proc)
        assert [body for _, body in _parts(caplog)] == ["aaa", "bbb"]
        (span,) = spans.all()
        assert span.attributes["haiku.stdout_parts"] == 2
        assert span.attributes["haiku.output_dropped_bytes"] == 4

    @pytest.mark.asyncio
    async def test_failure_quotes_stderr_and_marks_span_error(self, spans, caplog):
        proc = _fake_proc(returncode=3, stdout=[], stderr=[b"Traceback\n", b"KeyError: x\n"])
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            run, _ = await _run(proc, operation="vacuum")

        assert run.returncode == 3
        assert "haiku vacuum for source 'src' failed (rc=3); last stderr:\nTraceback\nKeyError: x" in caplog.text
        (span,) = spans.all()
        assert span.status.status_code is StatusCode.ERROR
        assert span.status.description == "exited with code 3"

    @pytest.mark.asyncio
    async def test_failure_without_stderr_says_so(self, spans, caplog):
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            await _run(_fake_proc(returncode=1, stdout=[]))
        assert "last stderr:\n(no stderr)" in caplog.text

    @pytest.mark.asyncio
    async def test_signal_kill_reports_oom_hint(self, spans, caplog):
        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            run, _ = await _run(_fake_proc(returncode=-9))
        assert run.returncode == -9
        # SIGKILL off POSIX is just "signal 9", so assert what holds on both.
        signame = "SIGKILL" if hasattr(signal, "SIGKILL") else "signal 9"
        assert f"was killed by {signame} (rc=-9)" in caplog.text
        assert "memory limit" in caplog.text
        (span,) = spans.all()
        assert span.status.description == f"killed by {signame}"
        assert span.attributes["haiku.signal"] == signame

    @pytest.mark.asyncio
    async def test_timeout_logs_and_keeps_partial_output(self, spans, caplog, killed):
        proc = _fake_proc(stdout=[b"halfway\n"], stderr=[b"slow step\n"], hang=True)
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            run, mock_exec = await _run(proc, timeout=0.05)

        killed.assert_called_once_with(proc)
        proc.wait.assert_awaited_once()
        assert mock_exec.call_args.kwargs["start_new_session"] is True
        assert run == haiku_process.HaikuRun(returncode=None, timed_out=True, stdout="halfway", stderr="slow step")
        # Read before the cancellation, so logged rather than lost.
        assert ("haiku load src stdout output part 1:", "halfway") in _parts(caplog)
        assert "timed out after 0.05s; last stderr:\nslow step" in caplog.text
        (span,) = spans.all()
        assert span.attributes["haiku.timed_out"] is True
        assert "haiku.returncode" not in span.attributes
        assert span.status.status_code is StatusCode.ERROR

    @pytest.mark.asyncio
    async def test_spawn_failure_raises_and_is_recorded(self, spans):
        with pytest.raises(FileNotFoundError):
            await haiku_process.run_haiku(
                ["definitely-not-a-haiku-binary-7f3a"],
                operation="load",
                source="src",
                env={},
                cwd=None,
                timeout=30,
            )
        (span,) = spans.all()
        assert span.status.status_code is StatusCode.ERROR
        assert span.events[0].name == "exception"

    @pytest.mark.asyncio
    async def test_real_subprocess_with_an_unterminated_line_past_64k(self, spans, caplog):
        # A progress bar redrawn with '\r' never ends a line; line-based reads
        # raise past asyncio's 64 KiB limit. Chunked reads must not.
        script = "import sys; sys.stderr.write('\\r'.join(['x' * 100] * 2000)); sys.exit(4)"
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            run = await haiku_process.run_haiku(
                [sys.executable, "-c", script],
                operation="load",
                source="src",
                env=None,
                cwd=None,
                timeout=60,
            )
        assert run.returncode == 4
        assert run.timed_out is False
        assert len(run.stderr) > 64 * 1024
        # ~200 KB of output in 64 KiB parts, with every redraw logged somewhere.
        bodies = [body for _, body in _parts(caplog)]
        assert len(bodies) >= 3
        assert sum(body.count("x" * 100) for body in bodies) == 2000


class TestTraceContextExport:
    """The haiku span's context reaches the child as TRACEPARENT, always."""

    @pytest.mark.asyncio
    async def test_the_child_env_names_the_haiku_span(self, spans):
        _, mock_exec = await _run(_fake_proc(), env={"KEEP": "1", "TRACESTATE": "stale=1"})

        (span,) = spans.all()
        env = mock_exec.call_args.kwargs["env"]
        ctx = span.get_span_context()
        # version-trace_id-parent_id-flags; the flags vary by SDK version.
        version, trace_id, parent_id, _flags = env["TRACEPARENT"].split("-")
        assert (version, trace_id, parent_id) == ("00", f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}")
        assert env["KEEP"] == "1"
        # A tracestate from some other trace is not passed on.
        assert "TRACESTATE" not in env

    @pytest.mark.asyncio
    async def test_an_inherited_env_is_copied_before_adding_to_it(self, spans, monkeypatch):
        monkeypatch.setenv("FROM_PARENT", "yes")
        _, mock_exec = await _run(_fake_proc(), env=None)
        env = mock_exec.call_args.kwargs["env"]
        assert env["FROM_PARENT"] == "yes"
        assert "TRACEPARENT" in env

    def test_tracestate_is_passed_on_when_there_is_one(self, monkeypatch):
        def inject(carrier):
            carrier.update(traceparent="00-" + "1" * 32 + "-" + "2" * 16 + "-01", tracestate="vendor=x")

        monkeypatch.setattr(haiku_process.propagate, "inject", inject)
        env = haiku_process._with_trace_context({})
        assert env["TRACESTATE"] == "vendor=x"

    def test_without_an_active_span_the_env_is_untouched(self):
        env = {"A": "1"}
        assert haiku_process._with_trace_context(env) is env
        assert haiku_process._with_trace_context(None) is None


class TestTraceWrapper:
    """HAIKU_TRACE_WRAPPER runs a console script through traced_run; off by default."""

    @pytest.mark.asyncio
    async def test_off_by_default(self, spans):
        _, mock_exec = await _run(_fake_proc())
        assert mock_exec.call_args.args == ("haiku-ingester", "--config=/my cfg.yaml", "run-batch")

    @pytest.mark.asyncio
    async def test_a_console_script_is_wrapped(self, spans, monkeypatch):
        monkeypatch.setattr(settings, "haiku_trace_wrapper", True, raising=False)
        with patch(_EXEC, new_callable=AsyncMock, return_value=_fake_proc()) as mock_exec:
            await haiku_process.run_haiku(
                ["/venv/bin/si-agent", "manifest", "vacuum"],
                operation="vacuum",
                source="src",
                env={},
                cwd=None,
                timeout=30,
            )
        assert mock_exec.call_args.args == (
            sys.executable,
            "-m",
            "soliplex.agents.traced_run",
            "/venv/bin/si-agent",
            "manifest",
            "vacuum",
        )
        (span,) = spans.all()
        assert span.attributes["haiku.trace_wrapper"] is True
        # The span still names the command as configured, not the wrapper.
        assert span.attributes["haiku.cli"] == "/venv/bin/si-agent manifest vacuum"

    @pytest.mark.asyncio
    async def test_a_command_that_isnt_a_console_script_runs_unwrapped(self, spans, monkeypatch, caplog):
        monkeypatch.setattr(settings, "haiku_trace_wrapper", True, raising=False)
        with (
            caplog.at_level(logging.DEBUG, logger=_LOGGER),
            patch(_EXEC, new_callable=AsyncMock, return_value=_fake_proc()) as mock_exec,
        ):
            await haiku_process.run_haiku(
                ["/opt/custom/load.sh", "--db=/db"], operation="load", source="src", env={}, cwd=None, timeout=30
            )
        assert mock_exec.call_args.args == ("/opt/custom/load.sh", "--db=/db")
        assert "is not a console script in this environment; running it unwrapped" in caplog.text
        assert spans.all()[0].attributes["haiku.trace_wrapper"] is False


@pytest.mark.asyncio
async def test_none_attributes_are_left_off_the_span(spans):
    await _run(_fake_proc(), attributes={"haiku.queue_wait_s": None, "haiku.db": "/db"})
    (span,) = spans.all()
    assert "haiku.queue_wait_s" not in span.attributes
    assert span.attributes["haiku.db"] == "/db"


class _RaisingStream:
    async def read(self, n=-1):
        raise OSError("pipe broke")


class TestKillGuarantee:
    """However run_haiku ends short of a clean finish, the group is killed and reaped."""

    @pytest.mark.asyncio
    async def test_a_clean_finish_kills_nothing(self, spans, killed):
        await _run(_fake_proc())
        killed.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancelling_the_caller_kills_the_child(self, spans, killed):
        proc = _fake_proc(hang=True)
        task = asyncio.create_task(_run(proc))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        killed.assert_called_once_with(proc)
        proc.wait.assert_awaited_once()
        (span,) = spans.all()
        assert span.status.status_code is StatusCode.ERROR

    @pytest.mark.asyncio
    async def test_an_exception_while_draining_kills_the_child(self, spans, killed):
        proc = _fake_proc()
        proc.stdout = _RaisingStream()
        with pytest.raises(OSError, match="pipe broke"):
            await _run(proc)
        killed.assert_called_once_with(proc)


class TestKillGroup:
    def test_kills_the_group_where_there_are_groups(self, monkeypatch):
        calls = []
        monkeypatch.setattr(haiku_process.os, "killpg", lambda pid, sig: calls.append((pid, sig)), raising=False)
        proc = MagicMock(pid=4321)
        haiku_process._kill_group(proc)
        assert calls == [(4321, getattr(signal, "SIGKILL", 9))]
        proc.kill.assert_not_called()

    def test_kills_the_child_where_there_are_none(self, monkeypatch):
        monkeypatch.delattr(haiku_process.os, "killpg", raising=False)
        proc = MagicMock(pid=4321)
        haiku_process._kill_group(proc)
        proc.kill.assert_called_once_with()

    @pytest.mark.parametrize("has_killpg", [True, False])
    def test_already_gone_is_fine(self, monkeypatch, has_killpg):
        def gone(*args):
            raise ProcessLookupError

        if has_killpg:
            monkeypatch.setattr(haiku_process.os, "killpg", gone, raising=False)
        else:
            monkeypatch.delattr(haiku_process.os, "killpg", raising=False)
        proc = MagicMock(pid=4321)
        proc.kill.side_effect = gone
        haiku_process._kill_group(proc)


def _stuck_proc(pid=777):
    """A hung child whose wait() only returns once ``proc.exited`` is set."""
    proc = _fake_proc(hang=True)
    proc.pid = pid
    proc.returncode = None
    proc.exited = asyncio.Event()

    async def wait():
        await proc.exited.wait()
        proc.returncode = -9
        return -9

    proc.wait = AsyncMock(side_effect=wait)
    return proc


def _service_alerts(caplog):
    return [r for r in caplog.records if r.name == "soliplex.agents.alerts"]


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


class TestAbandonedChildren:
    @pytest.fixture(autouse=True)
    def _fast_reap(self, monkeypatch, killed):
        monkeypatch.setattr(haiku_process, "REAP_TIMEOUT", 0.01)
        monkeypatch.setattr(haiku_process.watchdog, "process_wchan", lambda pid: "nfs_wait")

    @pytest.mark.asyncio
    async def test_a_child_that_survives_sigkill_is_abandoned_and_alerted(self, spans, caplog):
        proc = _stuck_proc()
        with caplog.at_level(logging.INFO):
            run, _ = await _run(proc, timeout=0.01)
        assert run.timed_out is True
        assert run.returncode is None
        assert haiku_process.abandoned_children() == [haiku_process.AbandonedChild(777, "load", "src")]
        (record,) = _service_alerts(caplog)
        assert record.levelno == logging.CRITICAL
        assert record.alert == "child_abandoned"
        assert record.child_pid == 777
        assert record.wchan == "nfs_wait"
        assert "still alive 0s after SIGKILL (wchan=nfs_wait)" in record.getMessage()
        proc.exited.set()
        await _settle()

    @pytest.mark.asyncio
    async def test_its_source_is_refused_until_it_exits(self, spans, caplog):
        proc = _stuck_proc()
        await _run(proc, timeout=0.01)
        with caplog.at_level(logging.INFO, logger="soliplex.agents.alerts"):
            for _ in range(3):
                with pytest.raises(haiku_process.ChildRefused, match="pid 777, an earlier haiku load for it, is stuck"):
                    await _run(_fake_proc(), operation="vacuum")
            # Another source still runs.
            run, _ = await _run(_fake_proc(), source="other")
            assert run.returncode == 0
            refusals = [r for r in _service_alerts(caplog) if r.alert == "child_refused"]
            assert len(refusals) == 1  # once, however often the cron retries
            assert refusals[0].levelno == logging.ERROR

            proc.exited.set()
            await _settle()
            assert haiku_process.abandoned_children() == []
            assert _service_alerts(caplog)[-1].alert == "recovered"
            run, _ = await _run(_fake_proc())
        assert run.returncode == 0
        refused = [s for s in spans.all() if s.events and s.events[0].name == "exception"]
        assert refused[0].events[0].attributes["exception.type"].endswith("ChildRefused")

    @pytest.mark.asyncio
    async def test_past_the_limit_every_source_is_refused(self, spans, caplog, monkeypatch):
        monkeypatch.setattr(settings, "haiku_abandoned_limit", 2)
        first, second = _stuck_proc(pid=1), _stuck_proc(pid=2)
        await _run(first, timeout=0.01, source="a")
        await _run(second, timeout=0.01, source="b")
        with caplog.at_level(logging.INFO, logger="soliplex.agents.alerts"):
            for source in ("c", "d"):
                with pytest.raises(haiku_process.ChildRefused, match=r"2 haiku subprocesses are stuck"):
                    await _run(_fake_proc(), source=source)
            assert [r.alert for r in _service_alerts(caplog)].count("child_refused") == 1
            first.exited.set()
            await _settle()
        assert haiku_process._limit_refused is False
        run, _ = await _run(_fake_proc(), source="c")
        assert run.returncode == 0
        second.exited.set()
        await _settle()

    @pytest.mark.asyncio
    async def test_a_source_stays_refused_while_another_of_its_children_is_stuck(self, spans):
        first, second = _stuck_proc(pid=1), _stuck_proc(pid=2)
        await _run(first, timeout=0.01)
        # A second stuck child of the same source.
        haiku_process._abandon(second, "vacuum", "src")
        with pytest.raises(haiku_process.ChildRefused):
            await _run(_fake_proc())
        first.exited.set()
        await _settle()
        assert "src" in haiku_process._refused_sources
        with pytest.raises(haiku_process.ChildRefused, match="pid 2"):
            await _run(_fake_proc())
        second.exited.set()
        await _settle()
        assert haiku_process._refused_sources == set()

    @pytest.mark.asyncio
    async def test_the_limit_stays_refused_while_still_at_it(self, spans, monkeypatch):
        monkeypatch.setattr(settings, "haiku_abandoned_limit", 1)
        procs = [_stuck_proc(pid=pid) for pid in (1, 2)]
        await _run(procs[0], timeout=0.01, source="a")
        haiku_process._abandon(procs[1], "load", "b")
        with pytest.raises(haiku_process.ChildRefused):
            await _run(_fake_proc(), source="c")
        procs[0].exited.set()
        await _settle()
        assert haiku_process._limit_refused is True
        procs[1].exited.set()
        await _settle()
        assert haiku_process._limit_refused is False

    @pytest.mark.asyncio
    async def test_cancelled_again_while_reaping_still_abandons(self, spans, monkeypatch):
        monkeypatch.setattr(haiku_process, "REAP_TIMEOUT", 30)
        proc = _stuck_proc()
        task = asyncio.create_task(haiku_process._reap(proc, "load", "src"))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [c.pid for c in haiku_process.abandoned_children()] == [777]
        proc.exited.set()
        await _settle()

    @pytest.mark.asyncio
    async def test_a_cancelled_reaper_leaves_the_child_tracked(self, spans):
        proc = _stuck_proc()
        haiku_process._abandon(proc, "load", "src")
        (reaper,) = haiku_process._reapers
        reaper.cancel()
        await _settle()
        assert haiku_process._reapers == set()
        assert [c.pid for c in haiku_process.abandoned_children()] == [777]

    @pytest.mark.asyncio
    async def test_releasing_an_unknown_pid_is_a_no_op(self):
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        haiku_process._release(task, 12345)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
class TestRealProcessGroups:
    @pytest.mark.asyncio
    async def test_a_timeout_kills_grandchildren_too(self, spans):
        import os

        # The child starts a grandchild sharing its pipes, reports its pid, and waits.
        script = (
            "import subprocess, sys, time;"
            "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
            "print(g.pid, flush=True); time.sleep(60)"
        )
        run = await haiku_process.run_haiku(
            [sys.executable, "-c", script], operation="load", source="src", env=None, cwd=None, timeout=2
        )
        assert run.timed_out is True
        grandchild = int(run.stdout.split()[0])
        for _ in range(50):
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.1)
        else:  # pragma: no cover - only reached on failure
            pytest.fail(f"grandchild {grandchild} survived")

    @pytest.mark.asyncio
    async def test_cancelling_the_caller_kills_a_real_child(self, spans, monkeypatch):
        started = {}
        real_exec = asyncio.create_subprocess_exec

        async def spy(*args, **kwargs):
            proc = await real_exec(*args, **kwargs)
            started["proc"] = proc
            return proc

        monkeypatch.setattr(haiku_process.asyncio, "create_subprocess_exec", spy)
        task = asyncio.create_task(
            haiku_process.run_haiku(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                operation="load",
                source="src",
                env=None,
                cwd=None,
                timeout=60,
            )
        )
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert started["proc"].returncode == -signal.SIGKILL
