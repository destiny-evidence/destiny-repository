"""Tests for the experimental export download helpers."""

import logging
from types import SimpleNamespace
from uuid import uuid7

import httpx2
import pytest
from destiny_sdk.labs import export as export_module
from destiny_sdk.labs.export import download_export
from pytest_httpx2 import HTTPXMock

BASE_URL = "https://api.destiny.example.com"
EXPORTS_URL = f"{BASE_URL}/references/search/exports/"
SEARCH_PARAMS = {"q": "climate", "sort": "-publication_year"}


def _export_payload(
    export_id: str,
    status: str,
    chunks: list[dict] | None = None,
    error: str | None = None,
) -> dict:
    payload: dict = {
        "id": export_id,
        "status": status,
        "chunks": chunks or [],
    }
    if error is not None:
        payload["error"] = error
    return payload


def _chunk_payload(
    index: int,
    status: str,
    url: str | None = None,
    error: str | None = None,
) -> dict:
    payload: dict = {
        "id": str(uuid7()),
        "status": status,
        "chunk_index": index,
    }
    if url is not None:
        payload["result_url"] = url
    if error is not None:
        payload["error"] = error
    return payload


def _chunk_url(index: int) -> str:
    return f"https://chunks.example.com/{index}.jsonl"


@pytest.fixture
def api(httpx2_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch) -> HTTPXMock:
    """Replace OAuth setup with a plain client served by the HTTPX mock."""
    client = httpx2.Client(base_url=BASE_URL)
    monkeypatch.setattr(export_module, "OAuthMiddleware", lambda **_: None)
    monkeypatch.setattr(
        export_module,
        "OAuthClient",
        lambda **_: SimpleNamespace(get_client=lambda: client),
    )
    yield httpx2_mock
    client.close()


class TestDownloadExport:
    """Tests for the download_export convenience function."""

    def test_creates_parent_dirs_and_writes_completed_chunks(
        self, api: HTTPXMock, tmp_path
    ) -> None:
        export_id = str(uuid7())
        target = tmp_path / "results" / "nested" / "export.jsonl"
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            json=_export_payload(export_id, "running"),
        )
        api.add_response(
            method="GET",
            url=f"{EXPORTS_URL}{export_id}/",
            json=_export_payload(
                export_id,
                "completed",
                chunks=[
                    _chunk_payload(0, "completed", url=_chunk_url(0)),
                    _chunk_payload(1, "completed", url=_chunk_url(1)),
                ],
            ),
        )
        api.add_response(url=_chunk_url(0), content=b'{"a": 1}\n')
        api.add_response(url=_chunk_url(1), content=b'{"b": 2}\n')

        download_export(target=target, params=SEARCH_PARAMS, check_interval=0)

        assert target.exists()
        assert target.read_bytes() == b'{"a": 1}\n{"b": 2}\n'

    def test_raises_file_exists_when_target_exists_and_not_forced(
        self, api: HTTPXMock, tmp_path
    ) -> None:
        target = tmp_path / "export.jsonl"
        target.write_bytes(b"old content")

        with pytest.raises(FileExistsError):
            download_export(target=target, params=SEARCH_PARAMS, check_interval=0)

        assert target.read_bytes() == b"old content"
        assert api.get_requests() == []

    def test_force_overwrites_existing_target(self, api: HTTPXMock, tmp_path) -> None:
        export_id = str(uuid7())
        target = tmp_path / "export.jsonl"
        target.write_bytes(b"old content")
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            json=_export_payload(
                export_id,
                "completed",
                chunks=[_chunk_payload(0, "completed", url=_chunk_url(0))],
            ),
        )
        api.add_response(url=_chunk_url(0), content=b"new content")

        download_export(
            target=target, params=SEARCH_PARAMS, force=True, check_interval=0
        )

        assert target.read_bytes() == b"new content"

    def test_sends_search_params_and_polls_until_completed(
        self, api: HTTPXMock, tmp_path
    ) -> None:
        export_id = str(uuid7())
        target = tmp_path / "export.jsonl"
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            json=_export_payload(export_id, "pending"),
        )
        api.add_response(
            method="GET",
            url=f"{EXPORTS_URL}{export_id}/",
            json=_export_payload(export_id, "running"),
        )
        api.add_response(
            method="GET",
            url=f"{EXPORTS_URL}{export_id}/",
            json=_export_payload(
                export_id,
                "completed",
                chunks=[_chunk_payload(0, "completed", url=_chunk_url(0))],
            ),
        )
        api.add_response(url=_chunk_url(0), content=b"chunk0")

        download_export(target=target, params=SEARCH_PARAMS, check_interval=0)

        post_request = api.get_requests(method="POST")[0]
        assert post_request.url.params["q"] == "climate"
        assert post_request.url.params["sort"] == "-publication_year"
        polls = api.get_requests(method="GET", url=f"{EXPORTS_URL}{export_id}/")
        assert len(polls) == 2
        assert target.read_bytes() == b"chunk0"

    def test_completed_chunk_downloaded_only_once_across_polls(
        self, api: HTTPXMock, tmp_path
    ) -> None:
        export_id = str(uuid7())
        target = tmp_path / "export.jsonl"
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            json=_export_payload(export_id, "running"),
        )
        api.add_response(
            method="GET",
            url=f"{EXPORTS_URL}{export_id}/",
            json=_export_payload(
                export_id,
                "running",
                chunks=[_chunk_payload(0, "completed", url=_chunk_url(0))],
            ),
        )
        api.add_response(
            method="GET",
            url=f"{EXPORTS_URL}{export_id}/",
            json=_export_payload(
                export_id,
                "completed",
                chunks=[
                    _chunk_payload(0, "completed", url=_chunk_url(0)),
                    _chunk_payload(1, "completed", url=_chunk_url(1)),
                ],
            ),
        )
        # Not reusable: a second request to the chunk URL would fail the test.
        api.add_response(url=_chunk_url(0), content=b"chunk0")
        api.add_response(url=_chunk_url(1), content=b"chunk1")

        download_export(target=target, params=SEARCH_PARAMS, check_interval=0)

        assert target.read_bytes() == b"chunk0chunk1"

    def test_non_completed_chunks_are_skipped(self, api: HTTPXMock, tmp_path) -> None:
        export_id = str(uuid7())
        target = tmp_path / "export.jsonl"
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            json=_export_payload(
                export_id,
                "completed",
                chunks=[
                    _chunk_payload(0, "completed", url=_chunk_url(0)),
                    _chunk_payload(1, "running"),
                ],
            ),
        )
        api.add_response(url=_chunk_url(0), content=b"chunk0")

        download_export(target=target, params=SEARCH_PARAMS, check_interval=0)

        assert target.read_bytes() == b"chunk0"
        assert api.get_requests(url=_chunk_url(1)) == []

    def test_failed_export_raises_runtime_error(self, api: HTTPXMock, tmp_path) -> None:
        export_id = str(uuid7())
        target = tmp_path / "export.jsonl"
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            json=_export_payload(export_id, "running"),
        )
        api.add_response(
            method="GET",
            url=f"{EXPORTS_URL}{export_id}/",
            json=_export_payload(
                export_id,
                "failed",
                chunks=[_chunk_payload(0, "failed", error="chunk died")],
                error="upstream exploded",
            ),
        )

        with pytest.raises(RuntimeError) as exc_info:
            download_export(target=target, params=SEARCH_PARAMS, check_interval=0)

        assert "upstream exploded" in exc_info.value.args
        assert "chunk died" in exc_info.value.args

    def test_completed_chunk_with_error_logs_warning_but_still_downloads(
        self, api: HTTPXMock, tmp_path, caplog: pytest.LogCaptureFixture
    ) -> None:
        export_id = str(uuid7())
        target = tmp_path / "export.jsonl"
        caplog.set_level(logging.WARNING, logger="destiny_sdk.labs.export")
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            json=_export_payload(
                export_id,
                "completed",
                chunks=[
                    _chunk_payload(
                        0, "completed", url=_chunk_url(0), error="partial data"
                    )
                ],
            ),
        )
        api.add_response(url=_chunk_url(0), content=b"chunk0")

        download_export(target=target, params=SEARCH_PARAMS, check_interval=0)

        assert "Error on chunk 0: partial data" in caplog.text
        assert target.read_bytes() == b"chunk0"

    def test_export_request_http_error_propagates(
        self, api: HTTPXMock, tmp_path
    ) -> None:
        target = tmp_path / "export.jsonl"
        api.add_response(
            method="POST",
            url=EXPORTS_URL,
            match_params=SEARCH_PARAMS,
            status_code=400,
        )

        with pytest.raises(httpx2.HTTPStatusError):
            download_export(target=target, params=SEARCH_PARAMS, check_interval=0)
