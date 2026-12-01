"""Tests for the serialized manifest run queue."""

import asyncio
import logging
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
import pytest_asyncio
from opentelemetry import trace
from opentelemetry.trace import StatusCode

from soliplex.agents import watchdog
from soliplex.agents.config import FSComponent
from soliplex.agents.manifest import runner
from soliplex.agents.server import haiku_queue
from soliplex.agents.server import manifest_queue


@pytest_asyncio.fixture(autouse=True)
async def _stopped_worker():
    """Guarantee no worker leaks between tests."""
    yield
    await manifest_queue.stop_worker()


def _write_manifest(tmp_path, name, mid):
    """Write a minimal manifest YAML file and return its path."""
    lines = [
        f"id: {mid}",
        f"name: Manifest {mid}",
        f"source: src-{mid}",
        "components:",
        "  - type: fs",
        "    name: comp",
        "    path: /data",
    ]
    (tmp_path / name).write_text("\n".join(lines) + "\n")
    return str(tmp_path / name)


async def _drain():
    """Let the worker run until the queue is empty."""
    await asyncio.wait_for(manifest_queue._queue.join(), timeout=5)


class TestEnqueue:
    @pytest.mark.asyncio
    async def test_warns_and_drops_when_worker_not_started(self, caplog):
        with caplog.at_level(logging.WARNING):
            result = await manifest_queue.enqueue_manifest("x", "/nope.yml")
        assert result is manifest_queue.EnqueueResult.NOT_STARTED
        assert "queue not started" in caplog.text

    @pytest.mark.asyncio
    async def test_coalesces_a_manifest_already_pending(self, caplog):
        manifest_queue.start_worker()
        # Park the worker on an item so the second enqueue sees it pending.
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch(
                "soliplex.agents.manifest.runner.run_manifest",
                new_callable=AsyncMock,
                return_value={"results": [], "summary": {}},
            ),
            caplog.at_level(logging.INFO),
        ):
            ms.haiku_load_enabled = False
            first = await manifest_queue.enqueue_manifest("dup", "/a.yml")
            second = await manifest_queue.enqueue_manifest("dup", "/a.yml")
            assert first is manifest_queue.EnqueueResult.QUEUED
            assert second is manifest_queue.EnqueueResult.COALESCED
            assert manifest_queue.pending_manifests() == frozenset({"dup"})
        assert "coalescing this run" in caplog.text

    @pytest.mark.asyncio
    async def test_pending_clears_after_the_run(self, tmp_path):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch(
                "soliplex.agents.manifest.runner.run_manifest",
                new_callable=AsyncMock,
                return_value={"results": [], "summary": {}},
            ),
        ):
            ms.haiku_load_enabled = False
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
        assert manifest_queue.pending_manifests() == frozenset()


class TestWorker:
    @pytest.mark.asyncio
    async def test_runs_queued_manifests_in_order(self, tmp_path):
        paths = [(_write_manifest(tmp_path, f"{m}.yml", m), m) for m in ("aaa", "bbb", "ccc")]
        started = []

        async def fake_run(manifest):
            started.append(manifest.id)
            await asyncio.sleep(0)  # a real run yields on I/O
            return {"results": [], "summary": {}}

        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", side_effect=fake_run),
        ):
            ms.haiku_load_enabled = False
            for path, mid in paths:
                await manifest_queue.enqueue_manifest(mid, path)
            await _drain()
        assert started == ["aaa", "bbb", "ccc"]

    @pytest.mark.asyncio
    async def test_only_one_manifest_runs_at_a_time(self, tmp_path):
        paths = [(_write_manifest(tmp_path, f"{m}.yml", m), m) for m in ("aaa", "bbb", "ccc")]
        concurrent = 0
        peak = 0

        async def fake_run(manifest):
            nonlocal concurrent, peak
            concurrent += 1
            peak = max(peak, concurrent)
            await asyncio.sleep(0.01)
            concurrent -= 1
            return {"results": [], "summary": {}}

        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", side_effect=fake_run),
        ):
            ms.haiku_load_enabled = False
            for path, mid in paths:
                await manifest_queue.enqueue_manifest(mid, path)
            await _drain()
        assert peak == 1

    @pytest.mark.asyncio
    async def test_a_failing_manifest_does_not_stop_the_queue(self, tmp_path, caplog):
        paths = [(_write_manifest(tmp_path, f"{m}.yml", m), m) for m in ("aaa", "bbb")]
        started = []

        async def fake_run(manifest):
            started.append(manifest.id)
            if manifest.id == "aaa":
                raise RuntimeError("boom")
            return {"results": [], "summary": {}}

        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", side_effect=fake_run),
            caplog.at_level(logging.ERROR),
        ):
            ms.haiku_load_enabled = False
            for path, mid in paths:
                await manifest_queue.enqueue_manifest(mid, path)
            await _drain()
        assert started == ["aaa", "bbb"]
        assert "Error running manifest 'aaa'" in caplog.text
        assert manifest_queue.pending_manifests() == frozenset()

    @pytest.mark.asyncio
    async def test_queues_a_haiku_load_when_enabled(self, tmp_path):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch(
                "soliplex.agents.manifest.runner.run_manifest",
                new_callable=AsyncMock,
                return_value={"results": [], "summary": {}},
            ),
            patch("soliplex.agents.server.manifest_queue.enqueue_load", new_callable=AsyncMock) as mock_load,
        ):
            ms.haiku_load_enabled = True
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
        assert mock_load.await_count == 1
        assert mock_load.await_args.args[0].id == "aaa"
        assert mock_load.await_args.kwargs["run_result"] == {"results": [], "summary": {}}

    @pytest.mark.asyncio
    async def test_a_run_with_errors_queues_no_load(self, tmp_path, caplog):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        manifest_queue.start_worker()
        failed = {"results": [], "summary": {"component_errors": 1, "file_errors": 2}}
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", new_callable=AsyncMock, return_value=failed),
            patch("soliplex.agents.server.manifest_queue.enqueue_load", new_callable=AsyncMock) as mock_load,
            caplog.at_level(logging.ERROR, logger="soliplex.agents.server.manifest_queue"),
        ):
            ms.haiku_load_enabled = True
            ms.haiku_load_on_error = False
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
        mock_load.assert_not_called()
        assert "Manifest 'aaa' had errors (component_errors=1, file_errors=2); haiku load not queued" in caplog.text

    @pytest.mark.asyncio
    async def test_a_run_with_only_404s_queues_a_load(self, tmp_path):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch(
                "soliplex.agents.manifest.runner.run_manifest",
                new_callable=AsyncMock,
                return_value={"results": [], "summary": {"not_found": 3}},
            ),
            patch("soliplex.agents.server.manifest_queue.enqueue_load", new_callable=AsyncMock) as mock_load,
        ):
            ms.haiku_load_enabled = True
            ms.haiku_load_on_error = False
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
        assert mock_load.await_count == 1

    @pytest.mark.asyncio
    async def test_load_on_error_queues_a_load_anyway(self, tmp_path):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch(
                "soliplex.agents.manifest.runner.run_manifest",
                new_callable=AsyncMock,
                return_value={"results": [], "summary": {"file_errors": 1}},
            ),
            patch("soliplex.agents.server.manifest_queue.enqueue_load", new_callable=AsyncMock) as mock_load,
        ):
            ms.haiku_load_enabled = True
            ms.haiku_load_on_error = True
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
        assert mock_load.await_count == 1

    @pytest.mark.asyncio
    async def test_a_run_skipped_by_pre_run_queues_no_load(self, tmp_path, caplog):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        manifest_queue.start_worker()
        skipped = {"results": [], "summary": {"skipped": True}, "skipped": {"method": "m:f", "message": None}}
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", new_callable=AsyncMock, return_value=skipped),
            patch("soliplex.agents.server.manifest_queue.enqueue_load", new_callable=AsyncMock) as mock_load,
            caplog.at_level(logging.INFO, logger="soliplex.agents.server.manifest_queue"),
        ):
            ms.haiku_load_enabled = True
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
        mock_load.assert_not_called()
        assert "Manifest 'aaa' skipped by pre-run; no haiku load queued" in caplog.text


class TestWorkerLifecycle:
    @pytest.mark.asyncio
    async def test_start_is_idempotent(self):
        manifest_queue.start_worker()
        first = manifest_queue._worker_task
        manifest_queue.start_worker()
        assert manifest_queue._worker_task is first

    @pytest.mark.asyncio
    async def test_stop_without_start_is_a_noop(self):
        await manifest_queue.stop_worker()
        assert manifest_queue._worker_task is None

    @pytest.mark.asyncio
    async def test_stop_cancels_the_in_flight_run_and_clears_state(self, tmp_path):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        running = asyncio.Event()

        async def fake_run(manifest):
            running.set()
            await asyncio.sleep(60)  # never completes on its own
            return {"results": [], "summary": {}}

        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", side_effect=fake_run),
        ):
            ms.haiku_load_enabled = False
            await manifest_queue.enqueue_manifest("aaa", path)
            await asyncio.wait_for(running.wait(), timeout=5)
            await asyncio.wait_for(manifest_queue.stop_worker(), timeout=5)

        assert manifest_queue._worker_task is None
        assert manifest_queue._queue is None
        assert manifest_queue.pending_manifests() == frozenset()


class TestManifestRunSpan:
    """Each queued run is one span; its components and its haiku load hang off it."""

    @pytest.mark.asyncio
    async def test_run_span_carries_the_outcome_and_parents_its_components(self, tmp_path, spans):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        seen = {}

        async def handler(component, manifest, metadata):
            seen["span"] = trace.get_current_span().get_span_context()
            return {"ingested": ["x"], "errors": [{"uri": "y", "error": "502"}]}

        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch.dict(runner._DISPATCH, {FSComponent: handler}),
        ):
            ms.haiku_load_enabled = False
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()

        (run,) = spans.named("manifest run")
        (component,) = spans.named("component")
        assert run.attributes["logfire.msg"] == "manifest aaa"
        assert run.attributes["manifest.id"] == "aaa"
        assert run.attributes["manifest.path"] == path
        assert run.attributes["manifest.queue_wait_s"] >= 0
        assert run.attributes["manifest.name"] == "Manifest aaa"
        assert run.attributes["manifest.source"] == "src-aaa"
        assert run.attributes["manifest.components"] == 1
        assert run.attributes["manifest.file_errors"] == 1
        assert run.attributes["manifest.ingested"] == 1
        assert run.status.status_code is StatusCode.ERROR
        # The component span is the run's child, and the agent ran inside it.
        assert component.parent.span_id == run.context.span_id
        assert seen["span"].span_id == component.context.span_id

    @pytest.mark.asyncio
    async def test_a_run_that_fails_to_load_fails_its_span(self, spans):
        manifest_queue.start_worker()
        with patch("soliplex.agents.server.manifest_queue.settings") as ms:
            ms.haiku_load_enabled = False
            await manifest_queue.enqueue_manifest("gone", "/nope/gone.yml")
            await _drain()

        (run,) = spans.named("manifest run")
        assert run.status.status_code is StatusCode.ERROR
        assert run.status.description == "manifest run failed: FileNotFoundError"
        assert run.events[0].name == "exception"

    @pytest.mark.asyncio
    async def test_the_haiku_load_joins_the_manifest_trace(self, tmp_path, spans, caplog):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        loaded = {}

        async def fake_load(manifest, *, queue_wait_s=None, run_result=None):
            loaded["span"] = trace.get_current_span().get_span_context()
            loaded["queue_wait_s"] = queue_wait_s
            loaded["run_result"] = run_result
            return {}

        manifest_queue.start_worker()
        haiku_queue.start_worker()
        try:
            with (
                patch("soliplex.agents.server.manifest_queue.settings") as ms,
                patch(
                    "soliplex.agents.manifest.runner.run_manifest",
                    new_callable=AsyncMock,
                    return_value={"results": [], "summary": {}},
                ),
                patch("soliplex.agents.manifest.haiku_loader.run_load", side_effect=fake_load),
                caplog.at_level(logging.INFO, logger="soliplex.agents.server.haiku_queue"),
            ):
                ms.haiku_load_enabled = True
                await manifest_queue.enqueue_manifest("aaa", path)
                await _drain()
                await asyncio.wait_for(haiku_queue._queue.join(), timeout=5)
        finally:
            await haiku_queue.stop_worker()

        (run,) = spans.named("manifest run")
        # The load ran later, on the haiku worker, but under the run's context:
        # anything it traces is a child of the run, in the same trace.
        assert loaded["span"].trace_id == run.context.trace_id
        assert loaded["span"].span_id == run.context.span_id
        assert "Starting queued haiku load for source 'src-aaa' after" in caplog.text
        # The wait is handed to the load, which records it on its span.
        assert loaded["queue_wait_s"] >= 0
        # So is the run that queued it, for post-process callbacks.
        assert loaded["run_result"] == {"results": [], "summary": {}}


class TestHaikuQueue:
    @pytest.mark.asyncio
    async def test_a_failed_post_process_is_logged_once(self, caplog):
        from soliplex.agents.config import Manifest

        manifest = Manifest(id="m", name="M", source="src", components=[{"type": "fs", "name": "c", "path": "/data"}])
        haiku_queue.start_worker()
        try:
            with (
                patch(
                    "soliplex.agents.manifest.haiku_loader.run_load",
                    new_callable=AsyncMock,
                    return_value={"returncode": 0, "timed_out": False, "post_process_error": "post-process x failed"},
                ),
                caplog.at_level(logging.INFO, logger="soliplex.agents.server.haiku_queue"),
            ):
                await haiku_queue.enqueue_load(manifest)
                await asyncio.wait_for(haiku_queue._queue.join(), timeout=5)
        finally:
            await haiku_queue.stop_worker()
        (record,) = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == haiku_queue.__name__]
        assert record.getMessage() == "Post-process failed for 'src': post-process x failed"
        assert record.exc_info is None


def _service_alerts(caplog):
    return [r for r in caplog.records if r.name == "soliplex.agents.alerts" and hasattr(r, "worker")]


def _haiku_manifest():
    from soliplex.agents.config import Manifest

    return Manifest(id="m", name="M", source="src", components=[{"type": "fs", "name": "c", "path": "/data"}])


class TestWatchdogHooks:
    """The workers report their jobs, and are restarted if they die."""

    @pytest.mark.asyncio
    async def test_a_run_is_reported_while_it_runs(self, tmp_path):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        running = asyncio.Event()
        release = asyncio.Event()
        seen = {}

        async def fake_run(manifest):
            running.set()
            await release.wait()
            return {"results": [], "summary": {}}

        manifest_queue.start_worker()
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", side_effect=fake_run),
        ):
            ms.haiku_load_enabled = False
            await manifest_queue.enqueue_manifest("aaa", path)
            await asyncio.wait_for(running.wait(), timeout=5)
            await manifest_queue.enqueue_manifest("bbb", path)
            seen["job"] = watchdog.progress.snapshot()[2][manifest_queue.WORKER_NAME]
            seen["detail"] = seen["job"].detail()
            release.set()
            await _drain()
        assert seen["job"].label == "Manifest 'aaa' run"
        assert seen["detail"] == "queued behind it: bbb"
        assert manifest_queue.WORKER_NAME not in watchdog.progress.snapshot()[2]

    def test_queued_behind_with_nothing_waiting(self):
        assert manifest_queue._queued_behind("aaa") == "nothing queued behind it"

    @pytest.mark.asyncio
    async def test_a_worker_killed_by_a_leaked_cancellation_is_restarted(self, tmp_path, caplog):
        path = _write_manifest(tmp_path, "a.yml", "aaa")
        calls = []

        async def fake_run(manifest):
            calls.append(manifest.id)
            if len(calls) == 1:
                raise asyncio.CancelledError  # e.g. leaked from a library's own timeout
            return {"results": [], "summary": {}}

        manifest_queue.start_worker()
        first = manifest_queue._worker_task
        with (
            patch("soliplex.agents.server.manifest_queue.settings") as ms,
            patch("soliplex.agents.manifest.runner.run_manifest", side_effect=fake_run),
            caplog.at_level(logging.ERROR),
        ):
            ms.haiku_load_enabled = False
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
            await asyncio.sleep(0)
            assert manifest_queue._worker_task is not first
            assert manifest_queue.pending_manifests() == frozenset()
            # The replacement drains the queue, and the manifest can run again.
            await manifest_queue.enqueue_manifest("aaa", path)
            await _drain()
        assert calls == ["aaa", "aaa"]
        (record,) = _service_alerts(caplog)
        assert record.alert == "worker_restarted"
        assert record.worker == manifest_queue.WORKER_NAME

    @pytest.mark.asyncio
    async def test_restart_releases_an_item_the_dead_worker_never_finished(self):
        manifest_queue.start_worker()
        # Retire the real worker unseen, then stage "died holding an item".
        manifest_queue._supervisor.stop()
        manifest_queue._worker_task.cancel()
        await asyncio.sleep(0)
        await manifest_queue._queue.put(("aaa", "/x.yml", 0.0))
        manifest_queue._pending.add("aaa")
        await manifest_queue._queue.get()
        manifest_queue._running = "aaa"
        manifest_queue._restart()
        assert manifest_queue.pending_manifests() == frozenset()
        assert manifest_queue._running is None
        await _drain()  # the item was accounted for, so join() returns


class TestHaikuWatchdogHooks:
    @pytest_asyncio.fixture(autouse=True)
    async def _stopped_haiku_worker(self):
        yield
        await haiku_queue.stop_worker()

    @pytest.mark.asyncio
    async def test_a_load_is_reported_while_it_runs(self):
        running = asyncio.Event()
        release = asyncio.Event()
        seen = {}

        async def fake_load(manifest, *, queue_wait_s=None, run_result=None):
            running.set()
            await release.wait()
            return {}

        haiku_queue.start_worker()
        with patch("soliplex.agents.manifest.haiku_loader.run_load", side_effect=fake_load):
            await haiku_queue.enqueue_load(_haiku_manifest())
            await asyncio.wait_for(running.wait(), timeout=5)
            await haiku_queue.enqueue_load(_haiku_manifest())
            seen["job"] = watchdog.progress.snapshot()[2][haiku_queue.WORKER_NAME]
            seen["detail"] = seen["job"].detail()
            release.set()
            await asyncio.wait_for(haiku_queue._queue.join(), timeout=5)
        assert seen["job"].label == "haiku load (and post-process) for source 'src'"
        assert seen["detail"] == "1 load(s) queued behind it"
        assert haiku_queue.WORKER_NAME not in watchdog.progress.snapshot()[2]

    def test_queued_behind_without_a_queue(self):
        assert haiku_queue._queued_behind() == "0 load(s) queued behind it"

    @pytest.mark.asyncio
    async def test_a_worker_killed_by_a_leaked_cancellation_is_restarted(self, caplog):
        calls = []

        async def fake_load(manifest, *, queue_wait_s=None, run_result=None):
            calls.append(manifest.source)
            if len(calls) == 1:
                raise asyncio.CancelledError
            return {}

        haiku_queue.start_worker()
        first = haiku_queue._worker_task
        with (
            patch("soliplex.agents.manifest.haiku_loader.run_load", side_effect=fake_load),
            caplog.at_level(logging.ERROR),
        ):
            await haiku_queue.enqueue_load(_haiku_manifest())
            await asyncio.wait_for(haiku_queue._queue.join(), timeout=5)
            await asyncio.sleep(0)
            assert haiku_queue._worker_task is not first
            await haiku_queue.enqueue_load(_haiku_manifest())
            await asyncio.wait_for(haiku_queue._queue.join(), timeout=5)
        assert calls == ["src", "src"]
        assert [r.alert for r in _service_alerts(caplog)] == ["worker_restarted"]

    @pytest.mark.asyncio
    async def test_restart_releases_an_item_the_dead_worker_never_finished(self):
        haiku_queue.start_worker()
        haiku_queue._supervisor.stop()
        haiku_queue._worker_task.cancel()
        await asyncio.sleep(0)
        await haiku_queue._queue.put(("item",))
        await haiku_queue._queue.get()
        haiku_queue._running = True
        haiku_queue._restart()
        assert haiku_queue._running is False
        await asyncio.wait_for(haiku_queue._queue.join(), timeout=5)
