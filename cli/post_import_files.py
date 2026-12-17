"""
A utility to post several files to the Destiny API as one import.

Actions:
1. Create an import record
2. Register an import batch for each file URL
3. Finalise the import record

It does not wait for the batches to finish.
"""

# ruff: noqa: T201
import sys

import httpx2

from cli.client import ApiArgumentParser
from cli.post_import_file import (
    add_import_record_arguments,
    finalise_import_record,
    register_import_batch,
    register_import_record,
)


def post_import_files(  # noqa: PLR0913
    client: httpx2.Client,
    file_urls: list[str],
    expected_reference_count: int,
    processor_name: str,
    processor_version: str,
    source_name: str,
    notes: str | None = None,
) -> None:
    """Register each file as a batch of one import record, then finalise it."""
    import_record = register_import_record(
        client,
        expected_reference_count,
        processor_name,
        processor_version,
        source_name,
        notes=notes,
    )
    for file_url in file_urls:
        register_import_batch(client, import_record.id, file_url)
    finalise_import_record(client, import_record.id)
    print(
        f"{len(file_urls)} batches registered under import record {import_record.id}."
    )


def argument_parser() -> ApiArgumentParser:
    """Parse the environment, the URL file and the import record details."""
    parser = ApiArgumentParser(
        description="Posts several files to the Destiny API as one import."
    )
    parser.add_argument(
        "--url-file",
        required=True,
        help="Path to a file of newline-delimited URLs of the files to import.",
    )
    add_import_record_arguments(parser)
    return parser


if __name__ == "__main__":
    args = argument_parser().parse_args()

    with open(args.url_file) as url_file:  # noqa: PTH123
        file_urls = [line.strip() for line in url_file if line.strip()]

    try:
        with args.client as client:
            post_import_files(
                client=client,
                file_urls=file_urls,
                expected_reference_count=args.expected_reference_count,
                processor_name=args.processor_name,
                processor_version=args.processor_version,
                source_name=args.source_name,
                notes=args.notes,
            )
    except httpx2.HTTPError as exc:
        print(f"Import failed: {exc}")
        sys.exit(1)
