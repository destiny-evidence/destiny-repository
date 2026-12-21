"""
Wrapper for the ODS export API.

Provides an API client wrapper that handles authentication, and a retry
decorator for transient HTTP failures. This also handles stop-and-resume.
"""

import datetime as dt
import functools
import logging
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from types import TracebackType
from typing import Any

import httpx2
import tenacity
from pydantic import SecretStr

from destiny_sdk.client import _ENV_TYPE, OAuthClient, OAuthMiddleware
from destiny_sdk.references import ExportStatus, SearchExportChunkRead, SearchExportRead

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 120
_RETRY_ATTEMPTS = 4
_RETRY_DELAY = 1.0
_RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class _TransientRequestError(BaseException):
    pass


def retry_decorator[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Retry the wrapped function on transient HTTP failures."""

    def log_retry(retry_state: tenacity.RetryCallState) -> None:
        logger.warning(
            "Failed at attempt %s: %s; retrying in %.0f s",
            retry_state.attempt_number,
            retry_state.outcome.exception() if retry_state.outcome else None,
            retry_state.upcoming_sleep,
        )

    retryer = tenacity.Retrying(
        retry=tenacity.retry_if_exception_type(
            (httpx2.TransportError, _TransientRequestError)
        ),
        wait=tenacity.wait_exponential(multiplier=_RETRY_DELAY, exp_base=2),
        stop=tenacity.stop_after_attempt(_RETRY_ATTEMPTS),
        before_sleep=log_retry,
        reraise=True,
    )

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        def check_response() -> R:
            try:
                return func(*args, **kwargs)
            except httpx2.HTTPError as exc:
                status = getattr(exc, "status_code", getattr(exc, "status", None))
                if status in _RETRY_STATUS_CODES:
                    raise _TransientRequestError from exc
                raise

        return retryer(check_response)

    return wrapper


def _chunk_stats(export: SearchExportRead) -> dict[str, int]:
    return dict(Counter([chunk.status.value for chunk in export.chunks]).most_common())


def _status_repr(export: SearchExportRead) -> str:
    return (
        f"ExportStatus(id={export.id}, status={export.status}, "
        f"n_references={export.n_references}, chunks={_chunk_stats(export)}, "
        f"format={export.export_format}, error={export.error}, "
        f"result_url={export.result_url})"
    )


class ExportClient:
    """API client wrapper handling authentication and retries."""

    def __init__(
        self,
        env: _ENV_TYPE,
        client_id: str | None,
        client_secret: SecretStr | None,
        timeout: int = _DEFAULT_TIMEOUT,
    ) -> None:
        """Initialise the API client wrapper, handling authentication and retries."""
        self.env: _ENV_TYPE = env
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self._client: httpx2.Client | None = None

    def __enter__(self) -> "ExportClient":
        """Prepare authenticated API client."""
        auth = OAuthMiddleware(
            env=self.env,
            client_id=self.client_id,
            client_secret=self.client_secret,
        )
        oauth_client = OAuthClient(auth=auth, env=self.env, timeout=self.timeout)
        self._client = oauth_client.get_client()
        if self._client:
            logger.info("Prepared client with API base: %s", self._client.base_url)
        else:
            logger.warning("Failed to prepare OAuth client!")
        return self

    @retry_decorator
    def _request(
        self, method: str, path: str, params: dict[str, Any] | None = None
    ) -> SearchExportRead:
        if not self._client:
            msg = "Call `request_export` in `with` context!"
            raise RuntimeError(msg)

        response = self._client.request(method, path, params=params)
        response.raise_for_status()
        export = SearchExportRead.model_validate(response.json())
        logger.info("Export status: %s", _status_repr(export))
        return export

    def request_export(self, params: dict[str, Any]) -> SearchExportRead:
        """Register new export and return status."""
        logger.info("Requesting export...")
        return self._request(
            method="POST",
            path="/references/search/exports/",
            params=params,
        )

    def check_export(self, export: SearchExportRead) -> SearchExportRead:
        """Get current export status."""
        logger.info("Checking export status...")
        return self._request(
            method="GET",
            path=f"/references/search/exports/{export.id}/",
        )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Shut down the download pool."""
        _ = (exc_val, exc_tb)
        if self._client:
            self._client.close()
            self._client.auth = None  # ty: ignore[invalid-assignment]


class ChunkCollector:
    """Append completed export chunks to a file as they become available."""

    def __init__(
        self,
        path: str | Path,
        resume: bool = False,  # noqa: FBT001, FBT002
        n_concurrent: int = 4,
    ) -> None:
        """
        Set up the output file and chunk tracking state.

        :param path: Path of the file to append completed chunks to.
        :param resume: Continue a download from the existing progress file.
        :param n_concurrent: Maximum number of chunk downloads in parallel.
        """
        self.path = Path(path).resolve()
        self._processed_chunks: set[int] = set()
        self.resume = resume
        self.export_id: uuid.UUID | None = None
        self.n_concurrent = n_concurrent
        self._pool: ThreadPoolExecutor | None = None
        self._info_lock = threading.Lock()

        if not resume and self.info_file.exists():
            msg = (
                f"Export progress file already exists, "
                f"pass resume=True or remove it: {self.info_file}"
            )
            raise FileExistsError(msg)
        if resume and not self.info_file.exists():
            msg = f"Cannot resume, export progress file is missing: {self.info_file}"
            raise FileNotFoundError(msg)

    @property
    def info_file(self) -> Path:
        """Path of the progress file tracking the export and processed chunks."""
        return self.path / ".info.log"

    def chunk_file_path(self, chunk_index: int) -> Path:
        """Return the path of the data file for a given chunk."""
        return self.path / f"chunk_{chunk_index:05d}.jsonl"

    def __enter__(self) -> "ChunkCollector":
        """Prepare the target, load resume state, and start the download pool."""
        self.path.mkdir(parents=True, exist_ok=True)

        # Read existing progress file and check chunk files are present
        if self.info_file.exists():
            with self.info_file.open("r") as f:
                self.export_id = uuid.UUID(next(f).split("\t")[0])
                processed = {int(line.split("\t")[1]) for line in f}

            valid_chunks = {
                chunk_index
                for chunk_index in processed  # \
                if (data_file := self.chunk_file_path(chunk_index)).exists()
                and data_file.stat().st_size > 0
            }
            if len(valid_chunks) != processed:
                logger.warning(
                    "Potentially invalid chunks, will retry: %s",
                    processed - valid_chunks,
                )
            logger.info(
                "Processed %d chunks before of which %d have valid files",
                len(processed),
                len(valid_chunks),
            )
            self._processed_chunks = valid_chunks

        self._pool = ThreadPoolExecutor(
            max_workers=self.n_concurrent, thread_name_prefix="chunk-download"
        )
        return self

    def register_export(self, export: SearchExportRead) -> None:
        """Record the export in the progress file so later runs can resume it."""
        if self.export_id or self.info_file.exists():
            return

        self.export_id = export.id
        with self.info_file.open("w") as f:
            f.write(f"{export.id}\t{export.n_references}\t{export.result_url}\n")

    def process_chunks(self, export: SearchExportRead) -> None:
        """
        Download and write all completed chunks of an export that are not yet processed.

        Chunks are downloaded concurrently, limited by n_concurrent; this blocks
        until all of them are written. Raises if any download fails.

        :param export: The export whose chunks should be processed.
        """
        if self._pool is None:
            msg = "`ChunkCollector` must be used in `with` context!"
            raise RuntimeError(msg)

        ready_to_download = []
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
            ready_to_download.append(chunk)

        if not ready_to_download:
            return

        futures = [
            self._pool.submit(self._download_chunk, chunk)
            for chunk in ready_to_download
        ]
        wait(futures)
        for future in futures:
            future.result()

    @retry_decorator
    def _download_chunk(self, chunk: SearchExportChunkRead) -> None:
        """
        Stream a single chunk to its data file and record it as processed.

        Each retry re-runs fetch_once, which reopens the file with 'wb', so a
        truncated partial write is always replaced by the full download.

        :param chunk: The chunk to download.

        :return: The number of bytes written.
        """
        logger.debug("Downloading chunk %s", chunk.chunk_index)
        with httpx2.stream(
            "GET", str(chunk.result_url), timeout=_DEFAULT_TIMEOUT
        ) as response:
            response.raise_for_status()
            with self.chunk_file_path(chunk.chunk_index).open("wb") as f_data:
                n_written = 0
                for part in response.iter_bytes():
                    n_written += f_data.write(part)

        with self._info_lock, self.info_file.open("a") as f_info:
            f_info.write(
                f"{chunk.id}\t{chunk.chunk_index}\t{n_written}\t{dt.datetime.now(tz=dt.UTC).isoformat()}\t{chunk.result_url}\n"
            )

        self._processed_chunks.add(chunk.chunk_index)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Shut down the download pool."""
        _ = (exc_val, exc_tb)
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None


def download_export(  # noqa: PLR0913
    target: Path,
    params: dict[str, Any],
    resume: bool = False,  # noqa: FBT001, FBT002
    env: _ENV_TYPE = "staging",
    client_id: str | None = None,
    client_secret: SecretStr | None = None,
    check_interval: int = 60,
    n_concurrent: int = 4,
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
    :param resume: Continue an export that already started.
    :param env: Environment to run against, e.g. "staging" or "production".
    :param client_id: OAuth client ID for headless authentication; falls back
        to browser-based OAuth flow if not set.
    :param client_secret: OAuth client secret for headless authentication;
        falls back to browser-based OAuth flow if not set.
    :param check_interval: Seconds to wait between export status polls.
    :param n_concurrent: Number of concurrent downloads.
    """
    logger.info("Setting up client for %s environment", env)
    logger.info("Will write results to %s", target)
    with (
        ExportClient(
            env=env, client_id=client_id, client_secret=client_secret
        ) as client,
        ChunkCollector(
            path=target, resume=resume, n_concurrent=n_concurrent
        ) as collector,
    ):
        if resume and collector.export_id:
            logger.info("Continuing existing export...")
            export = client.check_export(
                SearchExportRead(id=collector.export_id, status=ExportStatus.RUNNING),
            )
        else:
            export = client.request_export(params=params)
            collector.register_export(export)

        last_check = dt.datetime.now(tz=dt.UTC)
        while export.status in (ExportStatus.PENDING, ExportStatus.RUNNING):
            logger.info("Processing export chunks that are ready for download...")
            collector.process_chunks(export)
            time.sleep(
                max(
                    check_interval
                    - (dt.datetime.now(tz=dt.UTC) - last_check).total_seconds(),
                    0,
                )
            )
            export = client.check_export(export)
            last_check = dt.datetime.now(tz=dt.UTC)

        if export.status == ExportStatus.FAILED:
            logger.warning("Export failed, stopping here!")
            chunk_errors = [chunk.error for chunk in export.chunks if chunk.error]
            raise RuntimeError(export.error, *chunk_errors)

        # Collect remaining chunks
        collector.process_chunks(export)

    logger.info("Completed export! Now available at %s", target)
