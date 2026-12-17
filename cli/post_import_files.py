"""
A utility to post several files to the Destiny API as one import.

Actions:
1. Create an import record
2. Register an import batch for each file URL
3. Finalise the import record

It does not wait for the batches to finish.
"""

# ruff: noqa: T201
import csv
import shlex
import sys
from pathlib import Path

import httpx2

from app.core.config import Environment
from cli.client import ApiArgumentParser
from cli.post_import_file import (
    add_import_record_arguments,
    finalise_import_record,
    register_import_batch,
    register_import_record,
    without_query,
)

BATCH_FILE_FIELDS = ["import_record_id", "batch_id", "file", "status"]


def post_import_files(  # noqa: PLR0913
    client: httpx2.Client,
    file_urls: list[str],
    batch_dir: Path,
    expected_reference_count: int,
    processor_name: str,
    processor_version: str,
    source_name: str,
    notes: str | None = None,
) -> Path:
    """
    Register each file as a batch of one import record, then finalise it.

    Each batch is listed, as it is registered, in a batch file in ``batch_dir``.
    """
    import_record = register_import_record(
        client,
        expected_reference_count,
        processor_name,
        processor_version,
        source_name,
        notes=notes,
    )
    batch_file = batch_dir / f"import-record-{import_record.id}-batches.csv"
    with batch_file.open("w", newline="") as ledger:
        writer = csv.writer(ledger)
        writer.writerow(BATCH_FILE_FIELDS)
        for file_url in file_urls:
            batch = register_import_batch(client, import_record.id, file_url)
            writer.writerow(
                [import_record.id, batch.id, without_query(file_url), batch.status]
            )
    finalise_import_record(client, import_record.id)
    print(
        f"{len(file_urls)} batches registered under import record {import_record.id}, "
        f"listed in {batch_file}"
    )
    return batch_file


def check_arguments(env: Environment, url: str | None, batch_file: Path) -> list[str]:
    """Arguments for cli.check_import_batches that follow this run's batches."""
    arguments = ["--env", env.value, "--batch-file", str(batch_file)]
    if url:
        arguments += ["--url", url]
    return arguments


def argument_parser() -> ApiArgumentParser:
    """Parse the environment, the URL file and the import record details."""
    parser = ApiArgumentParser(
        description="Posts several files to the Destiny API as one import."
    )
    parser.add_argument(
        "--url-file",
        type=Path,
        required=True,
        help=(
            "Path to a file of newline-delimited URLs of the files to import. "
            "The batch file is written beside it."
        ),
    )
    add_import_record_arguments(parser)
    return parser


if __name__ == "__main__":
    args = argument_parser().parse_args()

    with args.url_file.open() as url_file:
        file_urls = [line.strip() for line in url_file if line.strip()]

    try:
        with args.client as client:
            batch_file = post_import_files(
                client=client,
                file_urls=file_urls,
                batch_dir=args.url_file.parent,
                expected_reference_count=args.expected_reference_count,
                processor_name=args.processor_name,
                processor_version=args.processor_version,
                source_name=args.source_name,
                notes=args.notes,
            )
    except httpx2.HTTPError as exc:
        print(f"Import failed: {exc}")
        sys.exit(1)

    print(
        "Follow the batches with:\n  uv run python -m cli.check_import_batches "
        + shlex.join(check_arguments(args.env, args.url, batch_file))
    )
