"""Projection functions for import domain data."""

from app.core.exceptions import ProjectionError
from app.domain.base import GenericProjection
from app.domain.imports.models.models import (
    ImportBatch,
    ImportBatchStatus,
    ImportDistributionStatus,
    ImportResultStatus,
)


class ImportBatchStatusProjection(GenericProjection[ImportBatch]):
    """Projection functions to hydrate import batch status."""

    @classmethod
    def get_from_status_set(
        cls,
        import_batch: ImportBatch,
        import_result_status_set: set[ImportResultStatus],
    ) -> ImportBatch:
        """Project the import batch status from its distribution and result statuses."""
        # Distribution still running or stopped short -> results can't complete it
        if import_batch.distribution_status == ImportDistributionStatus.STARTED:
            import_batch.status = ImportBatchStatus.STARTED
        elif import_batch.distribution_status == ImportDistributionStatus.INTERRUPTED:
            import_batch.status = ImportBatchStatus.FAILED

        # Not yet claimed -> created, whatever the results say: they are read after
        # the batch, so they can include lines queued by a claim this read missed
        elif import_batch.distribution_status == ImportDistributionStatus.PENDING:
            import_batch.status = ImportBatchStatus.CREATED

        # Distributed to EOF with nothing to import -> completed
        elif (
            import_batch.distribution_status == ImportDistributionStatus.COMPLETED
            and not import_result_status_set
        ):
            import_batch.status = ImportBatchStatus.COMPLETED

        # Untracked with no results or nothing begun processing -> created
        elif (
            import_batch.distribution_status == ImportDistributionStatus.UNTRACKED
            and (
                not import_result_status_set
                or import_result_status_set == {ImportResultStatus.CREATED}
            )
        ):
            import_batch.status = ImportBatchStatus.CREATED

        # Something in progress -> started
        elif {
            ImportResultStatus.STARTED,
            ImportResultStatus.RETRYING,
            ImportResultStatus.CREATED,
        } & import_result_status_set:
            import_batch.status = ImportBatchStatus.STARTED

        # Everything completed -> completed
        elif import_result_status_set == {ImportResultStatus.COMPLETED}:
            import_batch.status = ImportBatchStatus.COMPLETED

        # Everything failed -> failed
        elif import_result_status_set.issubset(
            {ImportResultStatus.FAILED, ImportResultStatus.PARTIALLY_FAILED}
        ):
            import_batch.status = ImportBatchStatus.FAILED

        # Some completed, some failed -> partially failed
        elif (
            ImportResultStatus.COMPLETED in import_result_status_set
            and {ImportResultStatus.FAILED, ImportResultStatus.PARTIALLY_FAILED}
            & import_result_status_set
        ):
            import_batch.status = ImportBatchStatus.PARTIALLY_FAILED

        # Some other state we haven't foreseen
        else:
            msg = f"Could not resolve import batch status. {import_result_status_set}."
            raise ProjectionError(msg)

        return import_batch
