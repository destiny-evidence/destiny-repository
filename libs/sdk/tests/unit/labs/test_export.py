"""Tests for destiny_sdk.labs.export."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest
from destiny_sdk.labs import export as export_module
from destiny_sdk.labs.export import (
    _RETRY_ATTEMPTS,
    ChunkCollector,
    ExportClient,
    _chunk_stats,
    _status_repr,
    download_export,
    retry_decorator,
)
from destiny_sdk.references import (
    ExportFormat,
    ExportStatus,
    SearchExportChunkRead,
    SearchExportRead,
)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Neutralise all waiting (tenacity backoff and export polling)."""
    sleep = MagicMock()
    monkeypatch.setattr(export_module.time, "sleep", sleep)
    return sleep


def _chunk(
    chunk_index: int,
    status: ExportStatus = ExportStatus.COMPLETED,
    error: str | None = None,
    url: str | None = None,
) -> SearchExportChunkRead:
    return SearchExportChunkRead(
        id=uuid.uuid4(),
        status=status,
        export_format=ExportFormat.JSONL,
        result_url=url or f"https://example.com/chunk_{chunk_index}.jsonl",
        chunk_index=chunk_index,
        error=error,
    )


def _export(
    id: uuid.UUID | None = None,
    status: ExportStatus = ExportStatus.RUNNING,
    chunks: list[SearchExportChunkRead] | None = None,
    error: str | None = None,
) -> SearchExportRead:
    return SearchExportRead(
        id=id or uuid.uuid4(),
        status=status,
        chunks=chunks or [],
        error=error,
    )


class _StatusHTTPError(httpx2.HTTPError):
    """HTTP error that carries a status code the retry decorator can read."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class _StreamResponse:
    """Context-manager stand-in for an `httpx2.stream` response."""

    def __init__(
        self,
        content: bytes = b"chunk-data",
        status_code: int = 200,
        error: Exception | None = None,
    ) -> None:
        self.content = content
        self.status_code = status_code
        self.error = error

    def __enter__(self) -> "_StreamResponse":
        return self

    def __exit__(self, *exc: object) -> bool:  # type: ignore[exit-return]
        return False

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx2.Request("GET", "https://example.com/chunk.jsonl")
            response = httpx2.Response(self.status_code, request=request)
            msg = f"HTTP {self.status_code}"
            raise httpx2.HTTPStatusError(msg, request=request, response=response)

    def iter_bytes(self):
        if self.error is not None:
            raise self.error
        yield self.content


def _api_response(export: SearchExportRead) -> SimpleNamespace:
    """Stand-in for the API response consumed by `ExportClient._request`."""
    return SimpleNamespace(
        json=lambda: export.model_dump(mode="json"),
        raise_for_status=lambda: None,
    )


def _mock_stream(monkeypatch, response=None, side_effect=None) -> MagicMock:
    """Patch `httpx2.stream` in the export module and return the mock."""
    stream = MagicMock(side_effect=side_effect)
    if side_effect is None:
        stream.return_value = response or _StreamResponse()
    monkeypatch.setattr(export_module.httpx2, "stream", stream)
    return stream


def _mock_oauth(monkeypatch) -> MagicMock:
    """Patch the OAuth machinery; return the mocked underlying HTTP client."""
    monkeypatch.setattr(export_module, "OAuthMiddleware", MagicMock())
    http_client = MagicMock()
    oauth_client = MagicMock()
    oauth_client.return_value.get_client.return_value = http_client
    monkeypatch.setattr(export_module, "OAuthClient", oauth_client)
    return http_client


def _export_client(monkeypatch) -> tuple[ExportClient, MagicMock]:
    """An `ExportClient` whose underlying HTTP client is mocked out."""
    http_client = _mock_oauth(monkeypatch)
    return ExportClient(env="staging", client_id="client", client_secret=None), (
        http_client
    )


# ---------------------------------------------------------------------------
# Status helpers
# ---------------------------------------------------------------------------


def test_chunk_stats_counts_by_status():
    export = _export(
        chunks=[
            _chunk(0, status=ExportStatus.COMPLETED),
            _chunk(1, status=ExportStatus.RUNNING),
            _chunk(2, status=ExportStatus.COMPLETED),
        ]
    )

    stats = _chunk_stats(export)

    assert stats == {ExportStatus.COMPLETED.value: 2, ExportStatus.RUNNING.value: 1}


def test_status_repr_includes_counts_and_details():
    export = _export(
        id=uuid.UUID("9c0c9a0e-1b1b-4b6f-9a2e-3f4d5c6b7a89"),
        status=ExportStatus.RUNNING,
        chunks=[
            _chunk(0, status=ExportStatus.COMPLETED),
            _chunk(1, status=ExportStatus.PENDING),
        ],
    )

    result = _status_repr(export)

    assert result == (
        "ExportStatus(id=9c0c9a0e-1b1b-4b6f-9a2e-3f4d5c6b7a89, status=running, "
        "n_references=None, chunks={'completed': 1, 'pending': 1}, format=jsonl, "
        "error=None, result_url=None)"
    )


# ---------------------------------------------------------------------------
# retry_decorator
# ---------------------------------------------------------------------------


def test_retry_decorator_retries_transport_errors():
    func = MagicMock(side_effect=[httpx2.ConnectError("boom"), "ok"])

    result = retry_decorator(func)()

    assert result == "ok"
    assert func.call_count == 2


def test_retry_decorator_retries_transient_status():
    func = MagicMock(side_effect=[_StatusHTTPError("slow down", 429), "ok"])

    result = retry_decorator(func)()

    assert result == "ok"
    assert func.call_count == 2


def test_retry_decorator_gives_up_after_max_attempts():
    func = MagicMock(side_effect=httpx2.ConnectError("still failing"))

    with pytest.raises(httpx2.ConnectError):
        retry_decorator(func)()

    assert func.call_count == _RETRY_ATTEMPTS


def test_retry_decorator_does_not_retry_permanent_status():
    func = MagicMock(side_effect=_StatusHTTPError("not found", 404))

    with pytest.raises(_StatusHTTPError):
        retry_decorator(func)()

    assert func.call_count == 1


def test_retry_decorator_does_not_retry_plain_http_error():
    func = MagicMock(side_effect=httpx2.HTTPError("bad request"))

    with pytest.raises(httpx2.HTTPError):
        retry_decorator(func)()

    assert func.call_count == 1


# ---------------------------------------------------------------------------
# ExportClient
# ---------------------------------------------------------------------------


def test_export_client_request_without_context_raises():
    client = ExportClient(env="staging", client_id="client", client_secret=None)

    with pytest.raises(RuntimeError, match="Call `request_export` in `with` context"):
        client.request_export({"q": "*"})


def test_export_client_request_export_posts_to_exports_endpoint(monkeypatch):
    client, http_client = _export_client(monkeypatch)
    http_client.request.return_value = _api_response(_export())

    with client:
        export = client.request_export({"q": "*"})

    assert export.status == ExportStatus.RUNNING
    method, path = http_client.request.call_args.args
    assert method == "POST"
    assert path == "/references/search/exports/"
    assert http_client.request.call_args.kwargs["params"] == {"q": "*"}


def test_export_client_check_export_polls_by_id(monkeypatch):
    client, http_client = _export_client(monkeypatch)
    export = _export(status=ExportStatus.RUNNING)
    http_client.request.return_value = _api_response(
        _export(id=export.id, status=ExportStatus.COMPLETED)
    )

    with client:
        updated = client.check_export(export)

    assert updated.status == ExportStatus.COMPLETED
    method, path = http_client.request.call_args.args
    assert method == "GET"
    assert path == f"/references/search/exports/{export.id}/"


def test_export_client_retries_transient_failures(monkeypatch):
    client, http_client = _export_client(monkeypatch)
    http_client.request.side_effect = [
        _StatusHTTPError("bad gateway", 502),
        _api_response(_export()),
    ]

    with client:
        export = client.check_export(_export())

    assert export.status == ExportStatus.RUNNING
    assert http_client.request.call_count == 2


def test_export_client_closes_underlying_client(monkeypatch):
    client, http_client = _export_client(monkeypatch)

    with client:
        pass

    http_client.close.assert_called_once()


# ---------------------------------------------------------------------------
# ChunkCollector setup
# ---------------------------------------------------------------------------


def test_chunk_file_path_is_zero_padded(tmp_path):
    collector = ChunkCollector(tmp_path / "export")

    assert collector.chunk_file_path(3) == tmp_path / "export" / "chunk_00003.jsonl"


def test_chunk_collector_refuses_existing_progress_file(tmp_path):
    (tmp_path / "export").mkdir(parents=True)
    (tmp_path / "export" / ".info.log").write_text("done\n")

    with pytest.raises(FileExistsError, match="pass resume=True"):
        ChunkCollector(tmp_path / "export")


def test_chunk_collector_refuses_resume_without_progress_file(tmp_path):
    with pytest.raises(FileNotFoundError, match="Cannot resume"):
        ChunkCollector(tmp_path / "export", resume=True)


def test_process_chunks_requires_with_context(tmp_path):
    collector = ChunkCollector(tmp_path / "export")

    with pytest.raises(RuntimeError, match="`with` context"):
        collector.process_chunks(_export(chunks=[_chunk(0)]))


def test_register_export_writes_header(tmp_path):
    target = tmp_path / "export"
    export = _export(status=ExportStatus.COMPLETED)

    with ChunkCollector(target) as collector:
        collector.register_export(export)

    assert collector.export_id == export.id
    header = (target / ".info.log").read_text()
    assert header.startswith(f"{export.id}\t")


def test_register_export_is_noop_when_already_registered(tmp_path):
    target = tmp_path / "export"
    first = _export()
    second = _export()

    with ChunkCollector(target) as collector:
        collector.register_export(first)
        collector.register_export(second)

    assert collector.export_id == first.id
    assert (target / ".info.log").read_text().count("\n") == 1


def test_process_chunks_requires_with_context_after_exit(tmp_path):
    collector = ChunkCollector(tmp_path / "export")
    with collector:
        pass

    with pytest.raises(RuntimeError, match="`with` context"):
        collector.process_chunks(_export(chunks=[_chunk(0)]))


# ---------------------------------------------------------------------------
# ChunkCollector.process_chunks
# ---------------------------------------------------------------------------


def test_process_chunks_streams_completed_chunks_to_files(tmp_path, monkeypatch):
    target = tmp_path / "export"
    chunk = _chunk(0)
    stream = _mock_stream(monkeypatch, _StreamResponse(content=b"row-one\nrow-two\n"))

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        collector.process_chunks(_export(chunks=[chunk]))

    assert collector.chunk_file_path(0).read_bytes() == b"row-one\nrow-two\n"
    assert stream.call_args.args == ("GET", str(chunk.result_url))


def test_process_chunks_records_processed_chunk_in_info_file(tmp_path, monkeypatch):
    target = tmp_path / "export"
    chunk = _chunk(0)
    _mock_stream(monkeypatch, _StreamResponse(content=b"12345"))

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        collector.process_chunks(_export(chunks=[chunk]))

    info_lines = (target / ".info.log").read_text().splitlines()
    assert len(info_lines) == 2
    chunk_id, chunk_index, n_written, url = info_lines[1].split("\t")
    assert chunk_id == str(chunk.id)
    assert chunk_index == "0"
    assert n_written == "5"
    assert url == str(chunk.result_url)


def test_process_chunks_writes_all_chunks_before_returning(tmp_path, monkeypatch):
    target = tmp_path / "export"
    chunks = [_chunk(i) for i in range(4)]
    stream = _mock_stream(monkeypatch, _StreamResponse(content=b"data"))

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        collector.process_chunks(_export(chunks=chunks))
        # process_chunks blocks until every download finished
        for chunk in chunks:
            assert collector.chunk_file_path(chunk.chunk_index).read_bytes() == b"data"

    assert stream.call_count == 4


def test_process_chunks_skips_non_completed_chunks(tmp_path, monkeypatch):
    target = tmp_path / "export"
    stream = _mock_stream(monkeypatch)

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        collector.process_chunks(
            _export(
                chunks=[
                    _chunk(0, status=ExportStatus.PENDING),
                    _chunk(1, status=ExportStatus.RUNNING),
                ]
            )
        )

    stream.assert_not_called()


def test_process_chunks_downloads_completed_chunk_with_error_and_warns(
    tmp_path, monkeypatch, caplog
):
    target = tmp_path / "export"
    _mock_stream(monkeypatch, _StreamResponse(content=b"partial"))
    collector = ChunkCollector(target)

    with collector, caplog.at_level("WARNING"):
        collector.register_export(_export())
        collector.process_chunks(_export(chunks=[_chunk(0, error="partial results")]))

    assert collector.chunk_file_path(0).read_bytes() == b"partial"
    assert "partial results" in caplog.text


def test_process_chunks_skips_already_processed_chunks(tmp_path, monkeypatch):
    target = tmp_path / "export"
    chunk = _chunk(0)
    stream = _mock_stream(monkeypatch)

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        export = _export(chunks=[chunk])
        collector.process_chunks(export)
        collector.process_chunks(export)

    stream.assert_called_once()


def test_process_chunks_raises_when_download_fails(tmp_path, monkeypatch):
    target = tmp_path / "export"
    stream = _mock_stream(monkeypatch, side_effect=httpx2.ConnectError("reset"))

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        with pytest.raises(httpx2.ConnectError):
            collector.process_chunks(_export(chunks=[_chunk(0)]))

    assert stream.call_count == _RETRY_ATTEMPTS


def test_download_chunk_retries_transient_failure(tmp_path, monkeypatch):
    target = tmp_path / "export"
    stream = _mock_stream(
        monkeypatch,
        side_effect=[
            httpx2.ConnectError("reset"),
            _StreamResponse(content=b"full-content"),
        ],
    )

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        collector.process_chunks(_export(chunks=[_chunk(0)]))

    assert stream.call_count == 2
    assert collector.chunk_file_path(0).read_bytes() == b"full-content"


def test_process_chunks_replaces_truncated_file_on_retry(tmp_path, monkeypatch):
    target = tmp_path / "export"
    attempts: list[str] = []

    def flaky_stream(_method, url, **_kwargs):
        attempts.append(url)
        if len(attempts) <= _RETRY_ATTEMPTS:
            msg = "reset"
            raise httpx2.ConnectError(msg)
        return _StreamResponse(content=b"complete")

    stream = _mock_stream(monkeypatch, side_effect=flaky_stream)

    with ChunkCollector(target) as collector:
        collector.register_export(_export())
        with pytest.raises(httpx2.ConnectError):
            collector.process_chunks(_export(chunks=[_chunk(0)]))
        collector.process_chunks(_export(chunks=[_chunk(0)]))

    assert stream.call_count == _RETRY_ATTEMPTS + 1
    assert collector.chunk_file_path(0).read_bytes() == b"complete"


# ---------------------------------------------------------------------------
# ChunkCollector resume
# ---------------------------------------------------------------------------


def test_resume_skips_chunks_with_valid_files(tmp_path, monkeypatch):
    target = tmp_path / "export"
    target.mkdir()
    export = _export()
    done = _chunk(0)
    pending = _chunk(1)
    (target / ".info.log").write_text(
        f"{export.id}\t10\t\n{done.id}\t{done.chunk_index}\t123\t{done.result_url}\n"
    )
    target.joinpath("chunk_00000.jsonl").write_bytes(b"already-here")
    stream = _mock_stream(monkeypatch, _StreamResponse(content=b"new"))

    with ChunkCollector(target, resume=True) as collector:
        assert collector.export_id == export.id
        collector.process_chunks(_export(id=export.id, chunks=[done, pending]))

    stream.assert_called_once()
    assert collector.chunk_file_path(1).read_bytes() == b"new"
    assert collector.chunk_file_path(0).read_bytes() == b"already-here"


def test_resume_retries_chunks_with_missing_files(tmp_path, monkeypatch):
    target = tmp_path / "export"
    target.mkdir()
    export = _export()
    lost = _chunk(0)
    (target / ".info.log").write_text(
        f"{export.id}\t10\t\n{lost.id}\t{lost.chunk_index}\t123\t{lost.result_url}\n"
    )
    stream = _mock_stream(monkeypatch, _StreamResponse(content=b"redownloaded"))

    with ChunkCollector(target, resume=True) as collector:
        collector.process_chunks(_export(id=export.id, chunks=[lost]))

    stream.assert_called_once()
    assert collector.chunk_file_path(0).read_bytes() == b"redownloaded"


# ---------------------------------------------------------------------------
# download_export
# ---------------------------------------------------------------------------


def _patched_download(monkeypatch, api_responses, stream_response=None) -> MagicMock:
    """Wire mocks for a full `download_export` run; returns the HTTP client mock."""
    http_client = _mock_oauth(monkeypatch)
    http_client.request.side_effect = api_responses
    _mock_stream(monkeypatch, stream_response or _StreamResponse(content=b"row\n"))
    return http_client


def test_download_export_runs_to_completion(tmp_path, monkeypatch):
    target = tmp_path / "export"
    chunk = _chunk(0)
    running = _export(status=ExportStatus.RUNNING, chunks=[chunk])
    completed = _export(id=running.id, status=ExportStatus.COMPLETED, chunks=[chunk])
    http_client = _patched_download(
        monkeypatch, [_api_response(running), _api_response(completed)]
    )

    download_export(target=target, params={"q": "*"}, check_interval=0)

    assert (target / "chunk_00000.jsonl").read_bytes() == b"row\n"
    info_lines = (target / ".info.log").read_text().splitlines()
    assert info_lines[0].startswith(f"{running.id}\t")
    assert len(info_lines) == 2
    assert http_client.request.call_args_list[0].args[:2] == (
        "POST",
        "/references/search/exports/",
    )
    assert http_client.request.call_args_list[1].args[1] == (
        f"/references/search/exports/{running.id}/"
    )


def test_download_export_raises_on_failed_export(tmp_path, monkeypatch):
    target = tmp_path / "export"
    running = _export(status=ExportStatus.RUNNING)
    failed = _export(
        id=running.id,
        status=ExportStatus.FAILED,
        error="upstream exploded",
        chunks=[_chunk(0, status=ExportStatus.FAILED, error="chunk died")],
    )
    _patched_download(monkeypatch, [_api_response(running), _api_response(failed)])

    with pytest.raises(RuntimeError, match="upstream exploded"):
        download_export(target=target, params={"q": "*"}, check_interval=0)


def test_download_export_resumes_without_new_request(tmp_path, monkeypatch):
    target = tmp_path / "export"
    target.mkdir()
    export = _export(status=ExportStatus.RUNNING)
    (target / ".info.log").write_text(f"{export.id}\t10\t\n")
    completed = _export(id=export.id, status=ExportStatus.COMPLETED)
    http_client = _patched_download(monkeypatch, [_api_response(completed)])

    download_export(target=target, params={"q": "*"}, resume=True, check_interval=0)

    assert http_client.request.call_count == 1
    method, path = http_client.request.call_args.args
    assert method == "GET"
    assert path == f"/references/search/exports/{export.id}/"


def test_download_export_refuses_existing_export(tmp_path, monkeypatch):
    target = tmp_path / "export"
    target.mkdir()
    (target / ".info.log").write_text("stale\n")
    _patched_download(monkeypatch, [])

    with pytest.raises(FileExistsError, match="pass resume=True"):
        download_export(target=target, params={"q": "*"}, check_interval=0)
