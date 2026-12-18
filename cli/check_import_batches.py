"""
A utility to follow the batches of an import record.

Reads every batch's status in one request and summarises them, naming the batches
that failed, or the batch of one named file.
"""

# ruff: noqa: T201
import sys
from collections import Counter
from uuid import UUID

import httpx2
from destiny_sdk.imports import ImportBatchRead, ImportBatchStatus

from cli.client import ApiArgumentParser
from cli.post_import_file import stored_file_name, without_query

FINISHED = ImportBatchStatus.get_terminal_statuses()


def check_import_batches(
    client: httpx2.Client, import_record_id: UUID, file_name: str | None = None
) -> None:
    """Summarise an import record's batches, naming the failed ones or one file's."""
    # Statuses are derived from every batch's results in one query, which has
    # taken minutes on production.
    response = client.get(f"/imports/records/{import_record_id}/batches/", timeout=600)
    response.raise_for_status()
    batches = [ImportBatchRead.model_validate(batch) for batch in response.json()]

    counts = Counter(batch.status for batch in batches)
    unfinished = sum(n for status, n in counts.items() if status not in FINISHED)
    print(
        f"{len(batches)} batches, {unfinished} not finished: "
        + ", ".join(f"{n} {status}" for status, n in counts.items())
    )
    if file_name is None:
        named = [
            batch
            for batch in batches
            if batch.status in FINISHED - {ImportBatchStatus.COMPLETED}
        ]
    else:
        named = [
            batch
            for batch in batches
            if without_query(str(batch.storage_url)) == file_name
        ]
        if not named:
            print(f"No batch for {file_name}")
    for batch in named:
        print(
            f"{batch.status}: batch {batch.id}, {without_query(str(batch.storage_url))}"
        )


def argument_parser() -> ApiArgumentParser:
    """Parse the environment and the import record."""
    parser = ApiArgumentParser(description="Follows the batches of an import record.")
    parser.add_argument(
        "--import-record-id",
        type=UUID,
        required=True,
        help="The import record whose batches to summarise.",
    )
    parser.add_argument(
        "--file",
        type=stored_file_name,
        help="Name only this file's batch, whatever its status, or say it has none.",
    )
    return parser


if __name__ == "__main__":
    args = argument_parser().parse_args()

    try:
        with args.client as client:
            check_import_batches(client, args.import_record_id, args.file)
    except httpx2.HTTPError as exc:
        print(f"Check failed: {exc}")
        sys.exit(1)
