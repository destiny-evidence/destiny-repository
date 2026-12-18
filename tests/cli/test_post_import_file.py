"""Tests for posting a single file for import."""

import traceback
from collections.abc import Callable
from uuid import UUID, uuid7

import pytest

from cli.post_import_file import post_import_file, register_import_batch
from tests.cli.conftest import DEST_URL, local_client

SIGNED_URL = (
    "https://store.blob.core.windows.net/files/part_1.jsonl?sv=2024-11-04&sig=SECRET"
)


def test_a_signed_url_is_never_printed(
    mock_import: Callable[[UUID, list[UUID], str], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The signature is a read credential; output names the file without it."""
    mock_import(uuid7(), [uuid7()], SIGNED_URL)

    with local_client(DEST_URL) as client:
        post_import_file(
            client=client,
            file_url=SIGNED_URL,
            expected_reference_count=2,
            processor_name="test",
            processor_version="1.0.0",
            source_name="test",
            poll_interval=0,
        )

    output = capsys.readouterr().out
    assert "SECRET" not in output
    assert "files/part_1.jsonl" in output
    assert "failure_details" in output


def test_an_invalid_signed_url_is_refused_without_its_signature() -> None:
    """The refusal, traceback included, names the file but not the signature."""
    malformed = "htps//store.blob.core.windows.net/files/part_1.jsonl?sig=SECRET"

    with (
        local_client(DEST_URL) as client,
        pytest.raises(ValueError, match="Not a valid file URL") as refused,
    ):
        register_import_batch(client, uuid7(), malformed)

    shown = "".join(traceback.format_exception(refused.value))
    assert "SECRET" not in shown
    assert "files/part_1.jsonl" in shown
