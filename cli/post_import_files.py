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
from uuid import UUID

import httpx2
from destiny_sdk.imports import ImportBatchIn
from pydantic import ValidationError

from app.core.config import Environment
from cli.client import ApiArgumentParser
from cli.post_import_file import (
    add_import_record_arguments,
    finalise_import_record,
    register_import_batch,
    register_import_record,
    without_query,
)

BATCH_FILE_FIELDS = ["import_record_id", "batch_id", "file"]


def read_file_urls(url_file: Path) -> list[str]:
    """Read the file's URLs, refusing it whole if any line is unusable."""
    file_urls: list[str] = []
    first_line_of: dict[str, int] = {}
    with url_file.open() as lines:
        for number, line in enumerate(lines, start=1):
            file_url = line.strip()
            if not file_url:
                continue
            try:
                import_batch_in = ImportBatchIn(storage_url=file_url)
            except ValidationError:
                # Named by number only: a malformed line can still hold a signature.
                msg = f"Line {number} is not a valid file URL."
                raise ValueError(msg) from None
            file_name = without_query(str(import_batch_in.storage_url))
            if file_name in first_line_of:
                msg = (
                    f"Lines {first_line_of[file_name]} and {number} name the same "
                    f"file: {file_name}"
                )
                raise ValueError(msg)
            first_line_of[file_name] = number
            file_urls.append(file_url)
    if not file_urls:
        msg = f"No file URLs in {url_file}."
        raise ValueError(msg)
    return file_urls


def post_import_files(  # noqa: PLR0913
    client: httpx2.Client,
    file_urls: list[str],
    batch_dir: Path,
    expected_reference_count: int,
    processor_name: str,
    processor_version: str,
    source_name: str,
    notes: str | None = None,
) -> UUID:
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
        try:
            for file_url in file_urls:
                batch = register_import_batch(client, import_record.id, file_url)
                writer.writerow([import_record.id, batch.id, without_query(file_url)])
                ledger.flush()
        except BaseException:
            print(
                f"Registration stopped part way: import record {import_record.id} is "
                f"not finalised, and {batch_file} lists the batches registered so far. "
                f"It stopped registering {without_query(file_url)}: if the record has "
                "a batch for it that stays created, it was not queued, so register "
                "that file again with the files not listed."
            )
            raise
    finalise_import_record(client, import_record.id)
    print(
        f"{len(file_urls)} batches registered under import record {import_record.id}, "
        f"listed in {batch_file}"
    )
    return import_record.id


def check_arguments(
    env: Environment, url: str | None, import_record_id: UUID
) -> list[str]:
    """Arguments for cli.check_import_batches that follow this run's batches."""
    arguments = ["--env", env.value, "--import-record-id", str(import_record_id)]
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

    try:
        file_urls = read_file_urls(args.url_file)
        with args.client as client:
            import_record_id = post_import_files(
                client=client,
                file_urls=file_urls,
                batch_dir=args.url_file.parent,
                expected_reference_count=args.expected_reference_count,
                processor_name=args.processor_name,
                processor_version=args.processor_version,
                source_name=args.source_name,
                notes=args.notes,
            )
    except (httpx2.HTTPError, ValueError, OSError) as exc:
        print(f"Import failed: {exc}")
        sys.exit(1)

    print(
        "Follow the batches with:\n  uv run python -m cli.check_import_batches "
        + shlex.join(check_arguments(args.env, args.url, import_record_id))
    )
