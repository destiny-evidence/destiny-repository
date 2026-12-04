"""The service for interacting with and managing imports."""

from dataclasses import dataclass
from uuid import UUID

import httpx2
import tenacity
from asyncpg.exceptions import DeadlockDetectedError  # type: ignore[import-untyped]
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor
from sqlalchemy.exc import DBAPIError
from taskiq import SendTaskError

from app.core.config import get_settings
from app.core.exceptions import MessageTooLargeError, SQLIntegrityError
from app.core.telemetry.attributes import Attributes, sample_trace, trace_attribute
from app.core.telemetry.logger import get_logger
from app.core.telemetry.otel import new_linked_trace
from app.core.telemetry.taskiq import TaskPriority, queue_task_with_trace
from app.domain.imports.models.models import (
    ImportBatch,
    ImportDistributionStatus,
    ImportRecord,
    ImportRecordStatus,
    ImportResult,
    ImportResultStatus,
)
from app.domain.imports.services.anti_corruption_service import (
    ImportAntiCorruptionService,
)
from app.domain.references.service import ReferenceService
from app.domain.service import GenericService
from app.persistence.blob.repository import BlobRepository
from app.persistence.sql.uow import AsyncSqlUnitOfWork
from app.persistence.sql.uow import unit_of_work as sql_unit_of_work

logger = get_logger(__name__)
tracer = trace.get_tracer(__name__)
settings = get_settings()


@dataclass
class _DistributionProgress:
    """The last physical line committed, carried across retries."""

    last_processed_line: int = 0


class ImportService(GenericService[ImportAntiCorruptionService]):
    """The service which manages our imports and their processing."""

    def __init__(
        self,
        anti_corruption_service: ImportAntiCorruptionService,
        sql_uow: AsyncSqlUnitOfWork,
    ) -> None:
        """Initialize the service with a unit of work."""
        super().__init__(anti_corruption_service, sql_uow)

    async def _get_import_record(self, import_record_id: UUID) -> ImportRecord:
        """Get a single import by id."""
        return await self.sql_uow.imports.get_by_pk(import_record_id)

    @sql_unit_of_work
    async def get_import_record(self, import_record_id: UUID) -> ImportRecord:
        """Get a single import by id."""
        return await self._get_import_record(import_record_id)

    @sql_unit_of_work
    async def get_import_records(self, limit: int) -> list[ImportRecord]:
        """Get import records, up to the given limit."""
        return await self.sql_uow.imports.get_some(limit)

    @sql_unit_of_work
    async def get_import_record_with_batches(self, pk: UUID) -> ImportRecord:
        """Get a single import, eager loading its batches."""
        return await self.sql_uow.imports.get_by_pk(
            pk, preload=["batches", "ImportBatch.status"]
        )

    @sql_unit_of_work
    async def get_import_batch(self, import_batch_id: UUID) -> ImportBatch:
        """Get a single import batch."""
        return await self.sql_uow.imports.batches.get_by_pk(
            import_batch_id, preload=["status"]
        )

    @sql_unit_of_work
    async def get_import_result(
        self,
        import_result_id: UUID,
    ) -> ImportResult:
        """Get a single import result by id."""
        return await self.sql_uow.imports.batches.results.get_by_pk(import_result_id)

    @sql_unit_of_work
    async def wait_for_import_result_with_batch(
        self,
        import_result_id: UUID,
    ) -> ImportResult:
        """Wait for a single import result by id."""
        return await self.sql_uow.imports.batches.results.wait_for_pk(
            import_result_id, preload=["import_batch"], timeout=2, interval=0.1
        )

    @sql_unit_of_work
    async def get_imported_references_from_batch(
        self, import_batch_id: UUID
    ) -> set[UUID]:
        """Get all imported references from a batch."""
        results = await self.sql_uow.imports.batches.results.get_by_filter(
            import_batch_id=import_batch_id,
        )
        return {
            result.reference_id
            for result in results
            if result.reference_id
            and result.status
            in (ImportResultStatus.COMPLETED, ImportResultStatus.PARTIALLY_FAILED)
        }

    @sql_unit_of_work
    async def get_import_batch_with_results(self, import_batch_id: UUID) -> ImportBatch:
        """Get a single import batch with preloaded results."""
        return await self.sql_uow.imports.batches.get_by_pk(
            import_batch_id, preload=["import_results", "status"]
        )

    @sql_unit_of_work
    async def register_import(self, import_record: ImportRecord) -> ImportRecord:
        """Register an import, persisting it to the database."""
        return await self.sql_uow.imports.add(import_record)

    @sql_unit_of_work
    async def register_batch(self, batch: ImportBatch) -> ImportBatch:
        """Register an import batch, persisting it to the database."""
        batch = await self.sql_uow.imports.batches.add(batch)
        return await self.sql_uow.imports.batches.get_by_pk(
            batch.id, preload=["status"]
        )

    async def register_result(self, result: ImportResult) -> ImportResult:
        """Register an import result, persisting it to the database."""
        return await self.sql_uow.imports.batches.results.add(result)

    @sql_unit_of_work
    async def update_import_result(
        self, import_result_id: UUID, **kwargs: object
    ) -> ImportResult:
        """Update the status of an import result."""
        return await self._update_import_result(import_result_id, **kwargs)

    @sql_unit_of_work
    async def fail_retrying_import_result(
        self, import_result_id: UUID, failure_details: str
    ) -> None:
        """Mark an import result failed, unless another delivery has settled it."""
        await self.sql_uow.imports.batches.results.bulk_update_by_filter(
            filter_conditions={
                "id": import_result_id,
                "status": ImportResultStatus.RETRYING,
            },
            status=ImportResultStatus.FAILED,
            failure_details=failure_details,
        )

    async def _update_import_result(
        self, import_result_id: UUID, **kwargs: object
    ) -> ImportResult:
        """Update the status of an import result."""
        return await self.sql_uow.imports.batches.results.update_by_pk(
            import_result_id, **kwargs
        )

    async def import_reference(
        self,
        reference_service: ReferenceService,
        blob_repository: BlobRepository,
        import_result: ImportResult,
        content: str,
        line_number: int,
    ) -> tuple[ImportResult, UUID | None]:
        """
        Import a single reference, updating the import result as we go.

        :param reference_service: The reference service to use for ingestion.
        :type reference_service: ReferenceService
        :param blob_repository: Used to store full-text enhancements during
            ingestion.
        :type blob_repository: BlobRepository
        :param import_result: The import result to update.
        :type import_result: app.domain.imports.models.models.ImportResult
        :param content: The content of the reference to import.
        :type content: str
        :param line_number: The line number of the reference in the import file.
        :type line_number: int
        :return: The updated import result, and the duplicate decision id if one was
                 created. Duplicate decision ids are only created if deduplication is
                 enabled and the reference is successfully imported.
        :rtype: tuple[app.domain.imports.models.models.ImportResult, UUID | None]
        """
        import_result = await self.update_import_result(
            import_result.id, status=ImportResultStatus.STARTED
        )

        try:
            reference_result = await reference_service.ingest_reference(
                content, line_number, blob_repository
            )
        except SQLIntegrityError as exc:
            # This handles the case where files loaded in parallel cause a conflict at
            # the persistence layer.
            logger.warning(
                "Integrity error processing batch, likely caused by inconsistent state"
                " being loaded in parallel. Will retry if retries remaining.",
                exc_info=exc,
            )
            return await self.update_import_result(
                import_result.id,
                status=ImportResultStatus.RETRYING,
            ), None
        except (DBAPIError, DeadlockDetectedError) as exc:
            # This handles deadlocks that can occur when multiple processes try to
            # update the same record at the same time.
            logger.warning(
                "Deadlock while processing batch. Will retry if retries remaining.",
                exc_info=exc,
            )
            return await self.update_import_result(
                import_result.id,
                status=ImportResultStatus.RETRYING,
            ), None
        except Exception:
            logger.exception("Failed to import reference")
            return await self.update_import_result(
                import_result.id,
                status=ImportResultStatus.FAILED,
                failure_details="Uncaught exception at the repository.",
            ), None

        if not reference_result.reference:
            # Reference was not created
            import_result = await self.update_import_result(
                import_result.id,
                failure_details=reference_result.error_str,
                status=ImportResultStatus.FAILED,
            )
        elif reference_result.errors:
            # Reference was created, but errors occurred
            import_result = await self.update_import_result(
                import_result.id,
                status=ImportResultStatus.PARTIALLY_FAILED,
                reference_id=reference_result.reference_id,
                failure_details=reference_result.error_str,
            )
        else:
            import_result = await self.update_import_result(
                import_result.id,
                status=ImportResultStatus.COMPLETED,
                reference_id=reference_result.reference_id,
            )
        return import_result, reference_result.duplicate_decision_id

    @sql_unit_of_work
    async def _queue_import_line(
        self, import_batch_id: UUID, line: str, line_number: int
    ) -> None:
        """Queue a single line for import processing."""
        import_result = await self.register_result(
            ImportResult(
                import_batch_id=import_batch_id,
                status=ImportResultStatus.CREATED,
            )
        )
        trace_attribute(Attributes.IMPORT_RESULT_ID, str(import_result.id))
        try:
            await queue_task_with_trace(
                ("app.domain.imports.tasks", "import_reference"),
                import_result.id,
                line,
                line_number,
                settings.import_reference_retry_count,
                priority=TaskPriority.LOW,
                otel_enabled=settings.otel_enabled,
            )
        except SendTaskError as exc:
            # taskiq wraps every broker error, so the cause says which one this is
            if not isinstance(exc.__cause__, MessageTooLargeError):
                raise
            sample_trace()
            await self._update_import_result(
                import_result_id=import_result.id,
                status=ImportResultStatus.FAILED,
                failure_details=f"Entry {line_number}: {exc.__cause__.detail}",
            )

    @sql_unit_of_work
    async def _claim_distribution(self, import_batch_id: UUID) -> bool:
        """Mark an unfinished distribution started, or return False if it is final."""
        return bool(
            await self.sql_uow.imports.batches.bulk_update_by_filter(
                filter_conditions={
                    "id": import_batch_id,
                    "distribution_status": ImportDistributionStatus.sources_of(
                        ImportDistributionStatus.STARTED
                    ),
                },
                distribution_status=ImportDistributionStatus.STARTED,
            )
        )

    @sql_unit_of_work
    async def _complete_distribution(
        self, import_batch_id: UUID, last_processed_line: int
    ) -> bool:
        """Mark a started distribution completed, or return False if it was settled."""
        return bool(
            await self.sql_uow.imports.batches.bulk_update_by_filter(
                filter_conditions={
                    "id": import_batch_id,
                    "distribution_status": ImportDistributionStatus.sources_of(
                        ImportDistributionStatus.COMPLETED
                    ),
                },
                distribution_status=ImportDistributionStatus.COMPLETED,
                distribution_last_processed_line=last_processed_line,
            )
        )

    @sql_unit_of_work
    async def _interrupt_distribution(
        self, import_batch_id: UUID, last_processed_line: int, reason: str
    ) -> None:
        """Mark a started distribution interrupted, never overwriting a completion."""
        await self.sql_uow.imports.batches.bulk_update_by_filter(
            filter_conditions={
                "id": import_batch_id,
                "distribution_status": ImportDistributionStatus.sources_of(
                    ImportDistributionStatus.INTERRUPTED
                ),
            },
            distribution_status=ImportDistributionStatus.INTERRUPTED,
            distribution_failure_details=(
                f"Distribution stopped after line {last_processed_line} ({reason})."
            ),
            distribution_last_processed_line=last_processed_line,
        )

    async def distribute_import_batch(self, import_batch: ImportBatch) -> None:
        """Distribute an import batch, recording whether it reached the end."""
        if not await self._claim_distribution(import_batch.id):
            logger.info(
                "Skipping import batch distribution, status is final",
                import_batch_id=str(import_batch.id),
            )
            return
        progress = _DistributionProgress()
        try:
            await self._queue_lines(import_batch, progress)
        except Exception as exc:
            cause = exc.__cause__ or exc
            reason = (
                f"HTTP {cause.response.status_code}"
                if isinstance(cause, httpx2.HTTPStatusError)
                else type(cause).__name__
            )
            await self._interrupt_distribution(
                import_batch.id, progress.last_processed_line, reason
            )
            raise
        if not await self._complete_distribution(
            import_batch.id, progress.last_processed_line
        ):
            logger.warning(
                "Import batch reached EOF after its distribution was settled",
                import_batch_id=str(import_batch.id),
            )

    async def _queue_lines(
        self, import_batch: ImportBatch, progress: _DistributionProgress
    ) -> None:
        """Queue the batch's lines, retrying stream errors and failed sends."""
        async for attempt in tenacity.AsyncRetrying(
            retry=tenacity.retry_if_exception_type(
                (httpx2.TransportError, SendTaskError)
            ),
            before_sleep=lambda rs: logger.warning(
                "Retrying import batch stream",
                extra={
                    "import_batch_id": str(import_batch.id),
                    "attempt": rs.attempt_number,
                    "last_processed_line": progress.last_processed_line,
                    "exc": repr(rs.outcome.exception()),
                    "cause": repr(rs.outcome.exception().__cause__),
                },
            ),
            wait=tenacity.wait_exponential(multiplier=1, max=30),
            stop=tenacity.stop_after_attempt(5),
            reraise=True,
        ):
            with attempt:
                async with httpx2.AsyncClient(
                    follow_redirects=False,
                ) as client:
                    HTTPX2ClientInstrumentor().instrument_client(client)
                    async with client.stream(
                        "GET", str(import_batch.storage_url)
                    ) as response:
                        # Reject non-2xx explicitly: follow_redirects is
                        # disabled to prevent open-redirect, so 3xx must
                        # be caught here rather than relying on
                        # raise_for_status (4xx/5xx only).
                        if not response.is_success:
                            msg = (
                                f"Unexpected status {response.status_code} "
                                f"fetching storage_url"
                            )
                            raise httpx2.HTTPStatusError(
                                msg,
                                request=response.request,
                                response=response,
                            )
                        line_number = 0
                        async for line in response.aiter_lines():
                            line_number += 1
                            if line_number <= progress.last_processed_line:
                                continue
                            if line := line.strip():
                                with new_linked_trace(
                                    "Queue import reference task",
                                    attributes={
                                        Attributes.FILE_LINE_NO: line_number,
                                        Attributes.IMPORT_BATCH_ID: str(
                                            import_batch.id
                                        ),
                                    },
                                ):
                                    await self._queue_import_line(
                                        import_batch.id, line, line_number
                                    )
                            progress.last_processed_line = line_number

    @sql_unit_of_work
    async def get_import_results(
        self,
        import_batch_id: UUID,
        result_status: ImportResultStatus | None = None,
    ) -> list[ImportResult]:
        """Get a list of results for an import batch."""
        return await self.sql_uow.imports.batches.results.get_by_filter(
            import_batch_id=import_batch_id,
            status=result_status,
        )

    @sql_unit_of_work
    async def finalise_record(self, import_record_id: UUID) -> None:
        """Finalise an import record."""
        await self.sql_uow.imports.update_by_pk(
            import_record_id, status=ImportRecordStatus.COMPLETED
        )
