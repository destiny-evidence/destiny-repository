"""
A utility to follow the batches of an import posted by cli.post_import_files.

Each run reads the unfinished batches in the batch file in turn, writes their statuses
back to it and summarises them. Finished batches are never read again.
"""

# ruff: noqa: T201
import csv
import sys
from collections import Counter
from pathlib import Path

import httpx2
from destiny_sdk.imports import ImportBatchRead, ImportBatchStatus

from cli.client import ApiArgumentParser
from cli.post_import_files import BATCH_FILE_FIELDS

FINISHED = ImportBatchStatus.get_terminal_statuses()


def check_import_batches(client: httpx2.Client, batch_file: Path) -> None:
    """Update the batch file's statuses from the API and summarise them."""
    with batch_file.open(newline="") as ledger:
        reader = csv.DictReader(ledger)
        if reader.fieldnames != BATCH_FILE_FIELDS:
            msg = f"{batch_file} is not a batch file written by cli.post_import_files."
            raise ValueError(msg)
        rows = list(reader)

    try:
        for row in rows:
            if row["status"] in FINISHED:
                continue
            # A status read has taken over a minute on production, so stop at the first
            # batch still in progress: the ones after it are rarely further along.
            response = client.get(
                f"/imports/records/{row['import_record_id']}/batches/{row['batch_id']}/",
                timeout=120,
            )
            response.raise_for_status()
            row["status"] = ImportBatchRead.model_validate(response.json()).status
            if row["status"] not in FINISHED:
                break
    finally:
        with batch_file.open("w", newline="") as ledger:
            writer = csv.DictWriter(ledger, fieldnames=BATCH_FILE_FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    counts = Counter(row["status"] for row in rows)
    unfinished = sum(n for status, n in counts.items() if status not in FINISHED)
    print(
        f"{len(rows)} batches, {unfinished} not finished: "
        + ", ".join(f"{n} {status}" for status, n in counts.items())
    )
    stopped_at = next((row for row in rows if row["status"] not in FINISHED), None)
    if stopped_at:
        print(
            f"Stopped at batch {stopped_at['batch_id']}, {stopped_at['file']}, still "
            f"{stopped_at['status']}; the batches after it were not read this run."
        )
    for row in rows:
        if row["status"] in FINISHED - {ImportBatchStatus.COMPLETED}:
            print(f"{row['status']}: batch {row['batch_id']}, {row['file']}")


def argument_parser() -> ApiArgumentParser:
    """Parse the environment and the batch file."""
    parser = ApiArgumentParser(
        description="Follows the batches of an import posted by cli.post_import_files."
    )
    parser.add_argument(
        "--batch-file",
        type=Path,
        required=True,
        help="The batch file written by cli.post_import_files; updated in place.",
    )
    return parser


if __name__ == "__main__":
    args = argument_parser().parse_args()

    try:
        with args.client as client:
            check_import_batches(client, args.batch_file)
    except (httpx2.HTTPError, ValueError) as exc:
        print(f"Check failed: {exc}")
        sys.exit(1)
