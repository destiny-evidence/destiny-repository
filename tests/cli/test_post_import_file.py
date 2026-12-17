"""Tests for posting a single file for import."""

from collections.abc import Callable
from uuid import UUID, uuid7

import pytest

from cli.post_import_file import post_import_file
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
