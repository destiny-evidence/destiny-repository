"""Export download helpers for the Destiny SDK labs module."""

import datetime as dt
import logging
import time
from collections import Counter
from pathlib import Path
from types import TracebackType
from typing import IO, Any

import httpx2
from pydantic import SecretStr

from destiny_sdk.client import _ENV_TYPE, OAuthClient, OAuthMiddleware
from destiny_sdk.references import ExportStatus, SearchExportRead

logger = logging.getLogger(__name__)


def _chunk_stats(export: SearchExportRead) -> dict[str, int]:
    return dict(Counter([chunk.status.value for chunk in export.chunks]).most_common())


def _status_repr(export: SearchExportRead) -> str:
    return (
        f"ExportStatus(id={export.id}, status={export.status}, "
        f"n_references={export.n_references}, chunks={_chunk_stats(export)}, "
        f"format={export.export_format}, error={export.error}, "
        f"result_url={export.result_url})"
    )


class ChunkCollector:
    """Append completed export chunks to a file as they become available."""

    def __init__(
        self,
        path: str | Path,
        mode: str = "w",
        encoding: str = "utf-8",
    ) -> None:
        """
        Set up the output file and chunk tracking state.

        :param path: Path of the file to append completed chunks to.
        :param mode: File open mode, e.g. "w" or "wb".
        :param encoding: Text encoding used when the mode is not binary.
        """
        self.path = Path(path)
        self.mode = mode
        self.encoding = encoding
        self._file: IO | None = None
        self._processed_chunks: set[int] = set()

    def __enter__(self) -> "ChunkCollector":
        """Open the output file and return the collector."""
        self._file = self.path.open(
            self.mode, encoding=None if "b" in self.mode else self.encoding
        )
        return self

    def process_chunks(self, export: SearchExportRead) -> None:
        """
        Download and write chunks that completed since the last call.

        :param export: The export whose chunks should be processed.
        """
        for chunk in export.chunks:
            if chunk.chunk_index in self._processed_chunks:
                continue
            if chunk.status != ExportStatus.COMPLETED:
                continue
            if chunk.error:
                logger.warning(
                    "Error on chunk %s: %s",
                    chunk.chunk_index,
                    chunk.error,
                )

            logger.debug(
                "Downloading chunk %s / %s...",
                chunk.chunk_index,
                len(export.chunks),
            )
            download = httpx2.get(str(chunk.result_url))
            download.raise_for_status()
            self.write(download.content)
            self._processed_chunks.add(chunk.chunk_index)

    def write(self, data: str | bytes) -> int:
        """
        Write data to the open output file and return the amount written.

        :param data: The data to write to the file.

        :return: The number of characters or bytes written.
        """
        if self._file is None or self._file.closed:
            message = "File is not open. Call write() inside a 'with' block."
            raise RuntimeError(message)
        return self._file.write(data)

    def __exit__(  # type: ignore[exit-return]
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        """Close the output file."""
        _ = (exc_tb, exc_val)
        if self._file is not None and not self._file.closed:
            self._file.close()
        # Return False so any exception inside `with` propagates after cleanup.
        return False


def download_export(  # noqa: PLR0913  # convenience wrapper over OAuthClient config
    target: Path,
    params: dict[str, Any],
    force: bool = False,  # noqa: FBT001,FBT002
    env: _ENV_TYPE = "staging",
    client_id: str | None = None,
    client_secret: SecretStr | None = None,
    check_interval: int = 60,
) -> None:
    """
    Create a search export and stream its completed chunks to the target file.

    Example usage:
    ```python
    download_export(
        target=Path("/path/to/export.jsonl"),
        check_interval=60,
        env=os.getenv('DESTINY_ENV', 'staging'),

        # Optional client authentication for headless setup
        client_id=os.getenv('DESTINY_CLIENT_ID'),
        client_secret=os.getenv('DESTINY_CLIENT_SECRET'),

        # See documentation for search options:
        # https://api.evidence-repository.org/redoc#tag/exports
        params={
            'q': '*',
            'annotation': 'domain-inclusion/relevant',
            'sort': '-publication_year',
        },
    )
    ```

    :param target: Path of the file to write the export results to.
    :param params: Search parameters for the export request, passed to the
        API as query parameters.
    :param force: Overwrite the target file if it already exists, instead of
        raising FileExistsError.
    :param env: Environment to run against, e.g. "staging" or "production".
    :param client_id: OAuth client ID for headless authentication; falls back
        to browser-based OAuth flow if not set.
    :param client_secret: OAuth client secret for headless authentication;
        falls back to browser-based OAuth flow if not set.
    :param check_interval: Seconds to wait between export status polls.
    """
    target.parent.mkdir(parents=True, exist_ok=True)

    if not force and target.exists():
        logger.error("Target file already exists: %s", target.resolve())
        raise FileExistsError

    logger.info("Setting up client for %s environment", env)
    auth = OAuthMiddleware(env=env, client_id=client_id, client_secret=client_secret)
    client = OAuthClient(auth=auth, env=env).get_client()

    logger.info("Using environment: %s", env)
    logger.info("API base: %s", client.base_url)

    logger.info("Requesting export...")
    response = client.post("/references/search/exports/", params=params)
    response.raise_for_status()
    export = SearchExportRead.model_validate(response.json())

    logger.info("Export status %s", _status_repr(export))

    logger.info("Will write results to %s", target)
    with ChunkCollector(path=target, mode="wb") as collector:
        last_check = dt.datetime.now(tz=dt.UTC)
        while export.status in (ExportStatus.PENDING, ExportStatus.RUNNING):
            # Sleep for `check_interval` seconds if that time has not passed already
            # by downloading chunks since the last check
            time.sleep(
                max(
                    check_interval - (dt.datetime.now(tz=dt.UTC) - last_check).seconds,
                    0,
                )
            )
            response = client.get(f"/references/search/exports/{export.id}/")
            response.raise_for_status()
            last_check = dt.datetime.now(tz=dt.UTC)

            export = SearchExportRead.model_validate(response.json())
            logger.info("Export status update: %s", _status_repr(export))
            collector.process_chunks(export)

        if export.status == ExportStatus.FAILED:
            logger.warning("Export failed, stoping here!")
            chunk_errors = [chunk.error for chunk in export.chunks if chunk.error]
            raise RuntimeError(export.error, *chunk_errors)

        logger.info("All export chunks ready, processing remaining chunks...")
        collector.process_chunks(export)

    logger.info("Completed export! Now available at %s", target)
