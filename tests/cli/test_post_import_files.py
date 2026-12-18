"""Tests for posting several files as one import."""

import json
import runpy
import shlex
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict
from uuid import UUID, uuid7

import httpx2
import pytest
from pytest_httpx2 import HTTPXMock

from app.core.config import Environment
from cli.check_import_batches import argument_parser as check_argument_parser
from cli.post_import_files import check_arguments, post_import_files, read_file_urls
from tests.cli.conftest import DEST_URL, local_client

FILE_URLS = [
    f"https://store.blob.core.windows.net/files/part_{n}.jsonl?sig=s{n}" for n in (1, 2)
]


class RecordDetails(TypedDict):
    """What the command passes through to the import record."""

    expected_reference_count: int
    processor_name: str
    processor_version: str
    source_name: str
    notes: str


RECORD_DETAILS: RecordDetails = {
    "expected_reference_count": -1,
    "processor_name": "test-processor",
    "processor_version": "1.0.0",
    "source_name": "test-source",
    "notes": "test notes",
}


def test_every_file_becomes_a_batch_of_one_finalised_record(
    httpx2_mock: HTTPXMock,
    mock_registration: Callable[[UUID, list[UUID], str], None],
) -> None:
    """A batch per file under one record, finalised once all are added."""
    record_id, batch_ids = uuid7(), [uuid7(), uuid7()]
    mock_registration(record_id, batch_ids, FILE_URLS[0])

    with local_client(DEST_URL) as client:
        post_import_files(
            client=client,
            file_urls=FILE_URLS,
            env=Environment.LOCAL,
            url=DEST_URL,
            **RECORD_DETAILS,
        )

    requests = httpx2_mock.get_requests()
    calls = [(request.method, request.url.path) for request in requests]
    record_request = json.loads(requests[0].content)
    assert {key: record_request[key] for key in RECORD_DETAILS} == RECORD_DETAILS
    batch_urls = [
        json.loads(request.content)["storage_url"]
        for request in requests
        if request.url.path.endswith("/batches/")
    ]
    assert calls.count(("POST", "/v1/imports/records/")) == 1
    assert batch_urls == FILE_URLS
    assert calls[-1] == ("PATCH", f"/v1/imports/records/{record_id}/finalise/")


def _server_error(_request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(500, json={"detail": "Internal Server Error"})


def _interrupt(_request: httpx2.Request) -> httpx2.Response:
    raise KeyboardInterrupt


@pytest.mark.httpx2_mock(assert_all_responses_were_requested=False)
@pytest.mark.parametrize(
    ("second_registration", "stop"),
    [(_server_error, httpx2.HTTPStatusError), (_interrupt, KeyboardInterrupt)],
)
def test_a_registration_stopped_part_way_says_how_to_recover(
    second_registration: Callable[[httpx2.Request], httpx2.Response],
    stop: type[BaseException],
    httpx2_mock: HTTPXMock,
    mock_registration: Callable[[UUID, list[UUID], str], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing finalises, and the printed check names the record and stopped file."""
    record_id, first_batch_id = uuid7(), uuid7()
    mock_registration(record_id, [first_batch_id], FILE_URLS[0])
    httpx2_mock.add_callback(
        second_registration,
        method="POST",
        url=f"{DEST_URL}/imports/records/{record_id}/batches/",
    )

    with local_client(DEST_URL) as client, pytest.raises(stop):
        post_import_files(
            client=client,
            file_urls=FILE_URLS,
            env=Environment.LOCAL,
            url=DEST_URL,
            **RECORD_DETAILS,
        )

    assert all(request.method != "PATCH" for request in httpx2_mock.get_requests())
    output = capsys.readouterr().out
    assert f"{record_id} is not finalised" in output
    recovery = output.partition("Registration stopped")[2]
    printed = recovery.partition("cli.check_import_batches ")[2].splitlines()[0]
    parsed = check_argument_parser().parse_args(shlex.split(printed))
    assert (parsed.url, parsed.import_record_id, parsed.file) == (
        DEST_URL,
        record_id,
        FILE_URLS[1].partition("?")[0],
    )
    assert "sig=" not in output


@pytest.mark.httpx2_mock(assert_all_responses_were_requested=False)
def test_a_failed_finalise_still_prints_the_check(
    httpx2_mock: HTTPXMock,
    mock_registration: Callable[[UUID, list[UUID], str], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The check prints even if finalising fails, so the batches can be followed."""
    record_id = uuid7()
    httpx2_mock.add_callback(
        _server_error,
        method="PATCH",
        url=f"{DEST_URL}/imports/records/{record_id}/finalise/",
    )
    mock_registration(record_id, [uuid7(), uuid7()], FILE_URLS[0])

    with local_client(DEST_URL) as client, pytest.raises(httpx2.HTTPStatusError):
        post_import_files(
            client=client,
            file_urls=FILE_URLS,
            env=Environment.LOCAL,
            url=DEST_URL,
            **RECORD_DETAILS,
        )

    assert f"--import-record-id {record_id}" in capsys.readouterr().out


@pytest.mark.parametrize("url", [DEST_URL, None])
def test_the_follow_up_check_targets_the_same_api_and_record(
    url: str | None,
) -> None:
    """The printed check command keeps any --url override and the record."""
    record_id = uuid7()
    printed = shlex.join(check_arguments(Environment.STAGING, url, record_id))

    parsed = check_argument_parser().parse_args(shlex.split(printed))

    assert (parsed.env, parsed.url, parsed.import_record_id) == (
        Environment.STAGING,
        url,
        record_id,
    )


def test_a_url_file_yields_its_urls_without_blank_lines(tmp_path: Path) -> None:
    """Surrounding whitespace and blank lines are dropped; order is kept."""
    url_file = tmp_path / "urls.txt"
    url_file.write_text(f"\n  {FILE_URLS[0]}  \n\n{FILE_URLS[1]}\n")

    assert read_file_urls(url_file) == FILE_URLS


@pytest.mark.parametrize(
    ("lines", "refusal"),
    [
        (["", "  "], "No file URLs"),
        ([FILE_URLS[0], "", "htps//store/part_3.jsonl?sig=s3"], "Line 3 is not"),
        ([FILE_URLS[0], "sig=s9"], "Line 2 is not"),
        ([FILE_URLS[0], FILE_URLS[0].replace("sig=s1", "sig=s9")], "Lines 1 and 2"),
        (
            [FILE_URLS[0], FILE_URLS[0].replace("store.", "Store.", 1)],
            "Lines 1 and 2",
        ),
    ],
)
def test_an_unusable_url_file_is_refused_without_its_signatures(
    lines: list[str], refusal: str, tmp_path: Path
) -> None:
    """Empty, invalid or repeated entries stop the run before anything registers."""
    url_file = tmp_path / "urls.txt"
    url_file.write_text("\n".join(lines) + "\n")

    with pytest.raises(ValueError, match=refusal) as refused:
        read_file_urls(url_file)

    assert "sig=" not in "".join(traceback.format_exception(refused.value))


def _run_command(monkeypatch: pytest.MonkeyPatch, url_file: Path) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "post_import_files",
            *("--url", DEST_URL),
            *("--url-file", str(url_file)),
            *("--processor-name", "cli.test"),
            *("--processor-version", "1.0.0"),
            *("--source-name", "test"),
        ],
    )
    monkeypatch.delitem(sys.modules, "cli.post_import_files")
    runpy.run_module("cli.post_import_files", run_name="__main__")


def test_the_command_registers_the_url_file_and_prints_its_check(
    httpx2_mock: HTTPXMock,
    mock_registration: Callable[[UUID, list[UUID], str], None],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The count defaults to unknown, and the check keeps the API override."""
    record_id = uuid7()
    mock_registration(record_id, [uuid7(), uuid7()], FILE_URLS[0])
    url_file = tmp_path / "urls.txt"
    url_file.write_text("\n".join(FILE_URLS) + "\n")

    _run_command(monkeypatch, url_file)

    record_request = json.loads(httpx2_mock.get_requests()[0].content)
    assert record_request["expected_reference_count"] == -1
    output = capsys.readouterr().out
    printed = output.partition("cli.check_import_batches ")[2].splitlines()[0]
    assert shlex.split(printed) == shlex.split(
        shlex.join(check_arguments(Environment.LOCAL, DEST_URL, record_id))
    )


def test_a_missing_url_file_fails_the_command_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reported like the other refusals, not as a traceback."""
    with pytest.raises(SystemExit) as exited:
        _run_command(monkeypatch, tmp_path / "missing.txt")

    assert exited.value.code == 1
    assert "Import failed" in capsys.readouterr().out
