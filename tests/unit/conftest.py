"""Shared pytest fixtures for unit tests."""

import os
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import aiohttp
import pytest
from obstore.store import MemoryStore
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from soliplex.agents import local_state
from soliplex.agents import store as agent_store
from soliplex.agents import telemetry
from soliplex.agents import watchdog


@pytest.fixture
def spans(monkeypatch):
    """Route :mod:`soliplex.agents.telemetry` spans to an in-memory exporter.

    Returns a helper with ``all()`` (finished spans, in finish order) and
    ``named(name)`` (those with that span name).
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))

    class _Spans:
        @staticmethod
        def all():
            return list(exporter.get_finished_spans())

        @staticmethod
        def named(name):
            return [s for s in exporter.get_finished_spans() if s.name == name]

    return _Spans()


@pytest.fixture(autouse=True)
def _close_state_connections():
    """Drop cached SQLite handles between tests.

    ``local_state`` keeps one connection per state file open for the life of
    the process. Tests point ``state_dir`` at a fresh ``tmp_path`` each time,
    so without this the handles accumulate and keep temp databases open --
    which on Windows blocks their cleanup.
    """
    local_state.close_state_connections()
    yield
    local_state.close_state_connections()


@pytest.fixture(autouse=True)
def _guard_killpg(monkeypatch):
    """Refuse to signal a process group a test never started.

    ``run_haiku`` kills its child's whole group on any unclean exit. A fake
    process's ``MagicMock`` pid converts to 1, and ``killpg(1)`` in a
    container is the init process's group -- everything, the test run
    included. Real children (real int pids above 1) pass through.
    """
    real = getattr(os, "killpg", None)
    if real is None:  # pragma: no cover - POSIX only
        return

    def guarded(pid, sig):  # pragma: no cover - POSIX only
        if type(pid) is not int or pid <= 1:
            raise AssertionError(f"test tried to killpg({pid!r}); give the fake process a pid or patch _kill_group")
        real(pid, sig)

    monkeypatch.setattr(os, "killpg", guarded)


@pytest.fixture(autouse=True)
def _reset_watchdog_progress():
    """The queue workers report jobs to a process-wide tracker; start each test clean."""
    watchdog.progress.reset()
    yield
    watchdog.progress.reset()


@pytest.fixture
def memory_store(monkeypatch):
    """Swap the obstore S3Store for one shared in-process MemoryStore.

    `_make_s3_store` exists as its own function so this is the only seam a test
    needs; nothing else about S3DocumentStore is mocked. One instance per test,
    so two stores resolved for the same target see the same objects -- which is
    what a real bucket does.
    """
    shared = MemoryStore()
    monkeypatch.setattr(agent_store, "_make_s3_store", lambda bucket, options: shared)
    return shared


def create_async_context_manager(return_value):
    """Create an async context manager that returns the given value."""
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=return_value)
    ctx.__aexit__ = AsyncMock(return_value=None)
    return ctx


@pytest.fixture
def mock_response():
    """Create a mock aiohttp response."""

    def _mock_response(status: int = 200, json_data: dict | list | None = None, text_data: str | None = None):
        response = AsyncMock(spec=aiohttp.ClientResponse)
        response.status = status

        if json_data is not None:
            response.json = AsyncMock(return_value=json_data)

        if text_data is not None:
            response.text = AsyncMock(return_value=text_data)
            response.read = AsyncMock(return_value=text_data.encode())
        else:
            response.read = AsyncMock(return_value=b"test content")

        response.raise_for_status = MagicMock()

        return response

    return _mock_response


@pytest.fixture
def mock_session(mock_response):
    """Create a mock aiohttp session."""

    def _mock_session(responses: list[tuple[int, dict | list | None]] | None = None):
        session = AsyncMock(spec=aiohttp.ClientSession)

        if responses:
            # Multiple responses for multiple calls
            response_mocks = [mock_response(status, data) for status, data in responses]
            # Create proper async context managers
            async_contexts = []
            for r in response_mocks:
                ctx = AsyncMock()
                ctx.__aenter__ = AsyncMock(return_value=r)
                ctx.__aexit__ = AsyncMock(return_value=None)
                async_contexts.append(ctx)
            session.get.side_effect = async_contexts
            session.post.side_effect = async_contexts
        else:
            # Single default response
            default_response = mock_response(200, {"result": "success"})
            ctx = AsyncMock()
            ctx.__aenter__ = AsyncMock(return_value=default_response)
            ctx.__aexit__ = AsyncMock(return_value=None)
            session.get.return_value = ctx
            session.post.return_value = ctx

        return session

    return _mock_session


@pytest.fixture
def sample_file_record():
    """Sample file record from SCM API."""
    return {
        "name": "test.md",
        "path": "docs/test.md",
        "url": "https://api.example.com/repos/owner/repo/contents/docs/test.md",
        "html_url": "https://example.com/owner/repo/src/branch/main/docs/test.md",
        "type": "file",
        "content": "VGVzdCBjb250ZW50",  # "Test content" in base64
        "sha": "abc123",
        "last_committer_date": "2024-01-01T00:00:00Z",
        "last_commit_sha": "def456",
    }


@pytest.fixture
def sample_issue():
    """Sample issue from SCM API."""
    return {
        "id": 1,
        "number": 1,
        "title": "Test Issue",
        "body": "Test issue body",
        "state": "open",
        "url": "https://api.example.com/repos/owner/repo/issues/1",
        "html_url": "https://example.com/owner/repo/issues/1",
        "user": {"login": "testuser"},
        "created_at": "2024-01-01T00:00:00Z",
    }


@pytest.fixture
def sample_comment():
    """Sample comment from SCM API."""
    return {
        "id": 1,
        "body": "Test comment",
        "user": {"login": "testuser"},
        "issue_url": "https://api.example.com/repos/owner/repo/issues/1",
        "created_at": "2024-01-01T00:00:00Z",
    }
