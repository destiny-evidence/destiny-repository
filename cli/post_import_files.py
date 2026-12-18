"""
A utility to post several files to the Destiny API as one import.

Actions:
1. Create an import record
2. Register an import batch for each file URL
3. Finalise the import record

It does not wait for the batches to finish.
"""

# ruff: noqa: T201
import shlex
import sys
from pathlib import Path
from uuid import UUID

import httpx2
from pydantic import ValidationError

from app.core.config import Environment
from cli.client import ApiArgumentParser
from cli.post_import_file import (
    add_import_record_arguments,
    finalise_import_record,
    register_import_batch,
    register_import_record,
    stored_file_name,
    without_query,
)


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
                file_name = stored_file_name(file_url)
            except ValidationError:
                # Named by number only: a malformed line can still hold a signature.
                msg = f"Line {number} is not a valid file URL."
                raise ValueError(msg) from None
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
    env: Environment,
    url: str | None,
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
    try:
        for file_url in file_urls:
            register_import_batch(client, import_record.id, file_url)
    except BaseException:
        print(
            f"Registration stopped at {without_query(file_url)}: import record "
            f"{import_record.id} is not finalised. The files listed before it were "
            "registered and those after it were not sent. That file may have a batch "
            "even so. Check with:\n  uv run python -m cli.check_import_batches "
            + shlex.join(
                check_arguments(env, url, import_record.id, without_query(file_url))
            )
            + "\nRegister it again only if, a few minutes later, this still finds no "
            "batch for it, as two imports of the same lines running together can both "
            "miss the exact-duplicate check. A batch for it that stays created after "
            "the record's other batches finish needs investigating, not registering "
            "again."
        )
        raise
    print(
        f"{len(file_urls)} batches registered under import record {import_record.id}."
        "\nFollow the batches with:\n  uv run python -m cli.check_import_batches "
        + shlex.join(check_arguments(env, url, import_record.id))
    )
    finalise_import_record(client, import_record.id)


def check_arguments(
    env: Environment,
    url: str | None,
    import_record_id: UUID,
    file_name: str | None = None,
) -> list[str]:
    """Arguments for cli.check_import_batches that follow this run's batches."""
    arguments = ["--env", env.value, "--import-record-id", str(import_record_id)]
    if url:
        arguments += ["--url", url]
    if file_name:
        arguments += ["--file", file_name]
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
        help="Path to a file of newline-delimited URLs of the files to import.",
    )
    add_import_record_arguments(parser)
    return parser


if __name__ == "__main__":
    args = argument_parser().parse_args()

    try:
        file_urls = read_file_urls(args.url_file)
        with args.client as client:
            post_import_files(
                client=client,
                file_urls=file_urls,
                env=args.env,
                url=args.url,
                expected_reference_count=args.expected_reference_count,
                processor_name=args.processor_name,
                processor_version=args.processor_version,
                source_name=args.source_name,
                notes=args.notes,
            )
    except (httpx2.HTTPError, ValueError, OSError) as exc:
        print(f"Import failed: {exc}")
        sys.exit(1)
