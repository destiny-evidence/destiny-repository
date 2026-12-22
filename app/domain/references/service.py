"""The service for interacting with and managing references."""

import contextlib
import datetime
import functools
import resource
import sys
from collections import defaultdict
from collections.abc import AsyncGenerator, Collection, Iterable, Sequence
from uuid import UUID

from opentelemetry.trace import get_tracer

from app.core.config import (
    ESPercolationOperation,
    UploadFile,
    get_settings,
)
from app.core.exceptions import (
    AuthError,
    CandidateSearchTruncatedError,
    DeduplicationInputError,
    DuplicateEnhancementError,
    FullTextIngestionError,
    InvalidPayloadError,
    SQLIntegrityError,
    SQLNotFoundError,
    VocabularyFetchError,
)
from app.core.telemetry.attributes import Attributes, trace_attribute
from app.core.telemetry.logger import get_logger
from app.core.telemetry.taskiq import TaskPriority, queue_task_with_trace
from app.domain.references.models.models import (
    CandidateSelectionRequest,
    CandidateSelectionResult,
    CrossFacetResult,
    DeduplicationAssessment,
    DeduplicationAssessmentPurpose,
    DeduplicationRoute,
    DeduplicationUnresolvedReason,
    DeepDeduplicationOutcome,
    DuplicateDecisionAuthority,
    DuplicateDecisionTrigger,
    DuplicateDetermination,
    Enhancement,
    EnhancementRequest,
    EnhancementRequestStatus,
    EnhancementType,
    ExportFormat,
    ExternalIdentifier,
    FacetResult,
    FacetType,
    IdentifierLookup,
    LinkedExternalIdentifier,
    PendingEnhancement,
    PendingEnhancementStatus,
    Reference,
    ReferenceDuplicateDecision,
    ReferenceDuplicateDeterminationResult,
    ReferenceIds,
    ReferenceWithChangeset,
    RobotAutomation,
    RobotAutomationPercolationResult,
    RobotEnhancementBatch,
    SearchQuery,
)
from app.domain.references.models.projections import (
    DeduplicatedReferenceProjection,
    ReferenceRisProjection,
)
from app.domain.references.models.validators import ReferenceCreateResult
from app.domain.references.repository import (
    EnhancementRequestSQLPreloadable,
    RobotEnhancementBatchSQLPreloadable,
)
from app.domain.references.services.access_control_service import (
    RedactedReference,
    ReferenceAccessControlService,
)
from app.domain.references.services.anti_corruption_service import (
    ReferenceAntiCorruptionService,
)
from app.domain.references.services.deduper_pair_scorer import DeduperPairScorer
from app.domain.references.services.deduplication_assessment_recorder import (
    BlobAssessmentPayloadWriter,
    DeduplicationAssessmentRecorder,
)
from app.domain.references.services.deduplication_assessment_service import (
    DeduplicationAssessmentService,
)
from app.domain.references.services.deduplication_service import (
    ACTING_POLICY_GENERATION,
    DeduplicationService,
    decide_from_assessment,
)
from app.domain.references.services.enhancement_service import (
    EnhancementService,
    ProcessedResults,
)
from app.domain.references.services.linked_data_validation_service import (
    LinkedDataValidationService,
)
from app.domain.references.services.search_service import SearchService
from app.domain.references.services.synchronizer_service import (
    Synchronizer,
)
from app.domain.robots.service import RobotService
from app.domain.service import GenericService
from app.external.vocabulary.client import get_vocabulary_artifact_client
from app.persistence.blob.models import BlobStorageFile
from app.persistence.blob.repository import BlobRepository
from app.persistence.blob.stream import FileStream
from app.persistence.es.persistence import (
    ESSearchResult,
    ESSearchTotal,
)
from app.persistence.es.repository import ES_MAX_PAGE_SIZE
from app.persistence.es.uow import AsyncESUnitOfWork
from app.persistence.es.uow import (
    generator_unit_of_work as es_generator_unit_of_work,
)
from app.persistence.es.uow import unit_of_work as es_unit_of_work
from app.persistence.sql.uow import AsyncSqlUnitOfWork
from app.persistence.sql.uow import unit_of_work as sql_unit_of_work
from app.utils.aio import prefetch
from app.utils.lists import list_chunker
from app.utils.time_and_date import apply_positive_timedelta

logger = get_logger(__name__)
settings = get_settings()
tracer = get_tracer(__name__)


def _peak_resident_bytes() -> int:
    """
    Peak RSS for this worker process, in bytes.

    getrusage reports kibibytes on Linux and bytes on macOS.
    """
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


class _ActiveRetrievals:
    """In-flight deep deduplication shadows on this worker, scoring included."""

    def __init__(self) -> None:
        self._count = 0

    def __enter__(self) -> int:
        self._count += 1
        return self._count

    def __exit__(self, *_exc: object) -> None:
        self._count -= 1


_active_retrievals = _ActiveRetrievals()


class ReferenceService(GenericService[ReferenceAntiCorruptionService]):
    """The service which manages our references."""

    def __init__(
        self,
        anti_corruption_service: ReferenceAntiCorruptionService,
        sql_uow: AsyncSqlUnitOfWork,
        es_uow: AsyncESUnitOfWork,
    ) -> None:
        """Initialize the service with a unit of work."""
        super().__init__(anti_corruption_service, sql_uow, es_uow)
        self._linked_data_validation_service = LinkedDataValidationService(
            vocab_client=get_vocabulary_artifact_client()
        )
        self._enhancement_service = EnhancementService(
            anti_corruption_service, sql_uow, self._linked_data_validation_service
        )
        self._deduplication_service = DeduplicationService(
            anti_corruption_service, sql_uow, es_uow
        )
        self._search_service = SearchService(anti_corruption_service, sql_uow, es_uow)
        self._synchronizer = Synchronizer(sql_uow, es_uow)

    @sql_unit_of_work
    async def get_reference(self, reference_id: UUID) -> Reference:
        """Get a single reference by id."""
        return await self._get_reference(reference_id)

    async def _get_reference(self, reference_id: UUID) -> Reference:
        """Get a single reference by id without using the unit of work."""
        # This method is used internally and does not use the unit of work.
        return await self.sql_uow.references.get_by_pk(
            reference_id, preload=["identifiers", "enhancements"]
        )

    async def _get_deduplicated_references(
        self,
        reference_ids: Sequence[UUID] | None = None,
        references: Collection[Reference] | None = None,
        *,
        fail_on_missing: bool = True,
    ) -> list[Reference]:
        """
        Get the deduplicated reference for a given reference.

        :param reference_ids: The ID of the references to get the deduplicated view for.
        :type reference_ids: Sequence[UUID] | None
        :param references: The references to get the deduplicated view for. Must have
            identifiers, enhancements, duplicate_decision and duplicate_references
            preloaded.
        :type references: Collection[Reference] | None
        :param fail_on_missing: Whether to raise if any of ``reference_ids`` don't
            exist, rather than skip them.
        :type fail_on_missing: bool
        :return: The deduplicated reference.
        :rtype: Reference
        """
        if bool(reference_ids) == bool(references):
            msg = "Exactly one of reference_ids or references must be provided."
            raise ValueError(msg)

        if reference_ids:
            references = await self.sql_uow.references.get_by_pks(
                reference_ids,
                preload=[
                    "identifiers",
                    "enhancements",
                    "duplicate_decision",
                    "duplicate_references",
                ],
                fail_on_missing=fail_on_missing,
            )
            if missing := set(reference_ids) - {ref.id for ref in references}:
                logger.warning(
                    "Skipping missing references",
                    reference_ids=[str(pk) for pk in missing],
                )
        if not references:
            return []
        return [
            DeduplicatedReferenceProjection.get_from_reference(reference)
            for reference in references
        ]

    @sql_unit_of_work
    async def get_deduplicated_references(
        self,
        reference_ids: Sequence[UUID] | None = None,
        references: Collection[Reference] | None = None,
    ) -> list[Reference]:
        """
        Get the deduplicated reference for a given reference.

        :param reference_ids: The ID of the references to get the deduplicated view for.
        :type reference_ids: Sequence[UUID] | None
        :param references: The references to get the deduplicated view for. Must have
            identifiers, enhancements, duplicate_decision and duplicate_references
            preloaded.
        :type references: Collection[Reference] | None
        :return: The deduplicated reference.
        :rtype: Reference
        """
        return await self._get_deduplicated_references(
            reference_ids=reference_ids, references=references
        )

    async def stream_references_to_blob(  # noqa: PLR0913
        self,
        *,
        reference_ids: list[UUID],
        export_format: ExportFormat,
        access_control_service: ReferenceAccessControlService,
        blob_repository: BlobRepository,
        path: str,
        filename: str,
        chunk_size: int,
        fail_on_missing: bool = True,
    ) -> BlobStorageFile:
        """
        Stream deduplicated, redacted references to blob storage in the given format.

        References are written in the order of ``reference_ids``. Missing references
        raise, or are skipped if not ``fail_on_missing``.

        Rides the caller's active SQL unit of work (the per-chunk fetch is
        undecorated), so the caller's ``@sql_unit_of_work`` method owns the
        transaction spanning the whole stream.
        """
        file_stream = FileStream(
            self._serialize_references,
            [
                {
                    "reference_ids": chunk,
                    "export_format": export_format,
                    "access_control_service": access_control_service,
                    "fail_on_missing": fail_on_missing,
                }
                for chunk in list_chunker(reference_ids, chunk_size)
            ],
        )
        return await blob_repository.upload_file_to_blob_storage(
            content=file_stream,
            path=path,
            filename=filename,
        )

    async def _serialize_references(
        self,
        reference_ids: list[UUID],
        export_format: ExportFormat,
        access_control_service: ReferenceAccessControlService,
        *,
        fail_on_missing: bool,
    ) -> list[str]:
        """Fetch, redact and serialize one chunk of references, in the given order."""
        references = await self._get_deduplicated_references(
            reference_ids=reference_ids, fail_on_missing=fail_on_missing
        )
        return [
            await self._serialize_reference(
                access_control_service.redact_reference(reference), export_format
            )
            for reference in references
        ]

    async def _serialize_reference(
        self, reference: RedactedReference, export_format: ExportFormat
    ) -> str:
        """Serialize a single redacted reference into the requested format."""
        match export_format:
            case ExportFormat.RIS:
                return ReferenceRisProjection.get_from_reference(reference).render()
            case ExportFormat.JSONL:
                return (
                    await self._anti_corruption_service.reference_to_sdk(reference)
                ).to_jsonl()
            case _:
                msg = f"Serializing export format {export_format!r} is not implemented."
                raise NotImplementedError(msg)

    async def _get_deduplicated_reference(self, reference_id: UUID) -> Reference:
        """
        Get the deduplicated reference for a given reference.

        :param reference_id: The ID of the reference to get the deduplicated view for.
        :type reference_id: UUID
        :return: The deduplicated reference.
        :rtype: Reference
        """
        return (await self._get_deduplicated_references([reference_id]))[0]

    async def _get_deduplicated_canonical_reference(
        self, reference_id: UUID
    ) -> Reference:
        """
        Get the deduplicated canonical reference for a given reference ID.

        If the given reference is a duplicate, this will return the deduplicated view
        of its canonical reference.

        :param reference_id: The ID of the reference to get the deduplicated view for.
        :type reference_id: UUID
        """
        reference = await self.sql_uow.references.get_by_pk(
            reference_id,
            preload=["duplicate_decision"],
        )

        if reference.is_canonical_like:
            return await self._get_deduplicated_reference(reference.id)

        if (
            not reference.duplicate_decision
            or not reference.duplicate_decision.canonical_reference_id
        ):
            msg = (
                "Reference is not canonical but has no canonical reference id. "
                "This should not happen."
            )
            raise RuntimeError(msg)

        return await self._get_deduplicated_reference(
            reference.duplicate_decision.canonical_reference_id
        )

    async def _get_deduplicated_canonical_references(
        self,
        reference_ids: Collection[UUID] | None = None,
        references: Collection[Reference] | None = None,
    ) -> list[Reference]:
        """
        Get the deduplicated canonical references for a list of reference IDs.

        Only one of reference_ids or references should be provided.

        :param reference_ids: The references to get the deduplicated view for.
        :type reference_ids: Collection[UUID] | None
        :param references: The references with duplicate_decision preloaded to get the
            deduplicated view for.
        :type references: Collection[Reference] | None
        :return: The deduplicated canonical references.
        :rtype: list[Reference]
        """
        if bool(reference_ids) == bool(references):
            msg = "Exactly one of reference_ids or references must be provided."
            raise ValueError(msg)

        if reference_ids:
            references = await self.sql_uow.references.get_by_pks(
                reference_ids,
                preload=[
                    "identifiers",
                    "enhancements",
                    "duplicate_decision",
                    "duplicate_references",
                ],
            )

        if not references:
            return []

        canonical_references, duplicate_canonical_ids = [], []
        for reference in references:
            if reference.is_canonical_like:
                canonical_references.append(reference)
            else:
                if (
                    not reference.duplicate_decision
                    or not reference.duplicate_decision.canonical_reference_id
                ):
                    msg = (
                        "Reference is not canonical but has no canonical reference id. "
                        "This should not happen."
                    )
                    raise RuntimeError(msg)
                duplicate_canonical_ids.append(
                    reference.duplicate_decision.canonical_reference_id
                )

        if canonical_references:
            canonical_references = await self._get_deduplicated_references(
                references=canonical_references
            )

        if duplicate_canonical_ids:
            canonical_references += await self._get_deduplicated_references(
                reference_ids=duplicate_canonical_ids,
            )

        return canonical_references

    async def _get_canonical_reference_with_implied_changeset(
        self, reference_id: UUID
    ) -> ReferenceWithChangeset:
        """
        Get a canonical reference with its implied changeset per its duplicate decision.

        This is used after a duplicate decision as an automation trigger.

        If a reference is canonical, its implied changeset is itself.
        If a reference is a duplicate, its implied changeset is again itself, but the
        base reference is the deduplicated projection of its canonical reference.
        """
        reference = await self.sql_uow.references.get_by_pk(
            reference_id, preload=["identifiers", "enhancements", "duplicate_decision"]
        )
        deduplicated_canonical_reference = (
            await self._get_deduplicated_canonical_reference(reference_id)
        )
        return ReferenceWithChangeset(
            **deduplicated_canonical_reference.model_dump(),
            changeset=reference,
        )

    @sql_unit_of_work
    async def get_canonical_reference_with_implied_changeset(
        self, reference_id: UUID
    ) -> ReferenceWithChangeset:
        """Get a canonical reference with its implied changeset per its duplicate decision."""  # noqa: E501
        return await self._get_canonical_reference_with_implied_changeset(reference_id)

    async def _merge_reference(self, reference: Reference) -> Reference:
        """Persist a reference with an existing SQL & ES UOW."""
        db_reference = await self.sql_uow.references.merge(reference)
        await self._synchronizer.references.sql_to_es(db_reference.id)
        return db_reference

    @sql_unit_of_work
    @es_unit_of_work
    async def merge_reference(self, reference: Reference) -> Reference:
        """Persist a reference."""
        return await self._merge_reference(reference)

    async def _add_enhancement(
        self,
        enhancement: Enhancement,
        access_control_service: ReferenceAccessControlService,
    ) -> Enhancement:
        """
        Add an enhancement to a reference.

        :param enhancement: The enhancement to add
        :type enhancement: Enhancement
        :param access_control_service: The entitlements of the principal adding it
        :type access_control_service: ReferenceAccessControlService
        """
        await self._enhancement_service.validate_new_enhancement(
            enhancement, access_control_service
        )
        return await self.sql_uow.enhancements.add(enhancement)

    @sql_unit_of_work
    async def add_enhancement(
        self,
        enhancement: Enhancement,
        access_control_service: ReferenceAccessControlService,
    ) -> Enhancement:
        """Add an enhancement to a reference."""
        return await self._add_enhancement(enhancement, access_control_service)

    @sql_unit_of_work
    async def get_all_reference_ids(
        self, min_id: UUID | None, max_id: UUID | None
    ) -> list[UUID]:
        """
        Get all reference IDs.

        :param min_id: Inclusive lower bound for reference IDs to return.
        :type min_id: UUID | None
        :param max_id: Inclusive upper bound for reference IDs to return.
        :type max_id: UUID | None
        :rtype: list[UUID]

        """
        return await self.sql_uow.references.get_all_pks(min_id=min_id, max_id=max_id)

    @sql_unit_of_work
    async def get_reference_id_partition_boundaries(
        self, partition_size: int
    ) -> list[tuple[UUID, UUID]]:
        """Get the start and end reference IDs for each chunk of references."""
        return await self.sql_uow.references.get_partition_boundaries(partition_size)

    @sql_unit_of_work
    async def get_references_from_identifiers(
        self, identifiers: list[IdentifierLookup]
    ) -> list[Reference]:
        """Get a list of references from identifiers."""
        external_identifiers, db_identifiers = [], []
        for identifier in identifiers:
            if identifier.identifier_type:
                external_identifiers.append(identifier)
            else:
                db_identifiers.append(UUID(identifier.identifier))

        references = await self.sql_uow.references.find_with_identifiers(
            external_identifiers,
            preload=[
                "identifiers",
                "enhancements",
                "duplicate_decision",
                "duplicate_references",
            ],
            match="any",
        ) + await self.sql_uow.references.get_by_pks(
            db_identifiers,
            preload=[
                "identifiers",
                "enhancements",
                "duplicate_decision",
                "duplicate_references",
            ],
            fail_on_missing=False,
        )
        if not references:
            return []

        # Pre-filter duplicates
        references = list(
            {reference.id: reference for reference in references}.values()
        )
        references = await self._get_deduplicated_canonical_references(
            references=references
        )
        # Filter again in case multiple duplicates pointed to same canonical
        return list({reference.id: reference for reference in references}.values())

    @sql_unit_of_work
    @es_unit_of_work
    async def get_deduplication_candidates(
        self, request: CandidateSelectionRequest
    ) -> CandidateSelectionResult:
        """
        Retrieve ranked candidate canonicals for a reference, without persisting.

        Read-only evaluation surface for deduplication candidate retrieval: it runs
        the shared Elasticsearch candidate query and, optionally, unions exact
        identifier matches from Postgres, returning route provenance and retrieval
        diagnostics. It writes no duplicate-decision or candidate state.
        """
        return await self._deduplication_service.get_deduplication_candidates(request)

    @sql_unit_of_work
    @es_unit_of_work
    # Named before the shadow scored, so outcome and truncation queries from
    # retrieval-only runs still apply; its duration now includes scoring and recording.
    @tracer.start_as_current_span("Deep deduplication retrieval")
    async def run_deep_deduplication_shadow(
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        blob_repository: BlobRepository,
    ) -> None:
        """
        Assess and record a reference for measurement only, never deciding from it.

        A search stopped by its bound, or a reference too sparse to search, is an
        expected outcome recorded on the span. Other exceptions propagate so the
        caller logs the failure and the unit of work marks its span errored.
        """
        with _active_retrievals as active:
            trace_attribute(Attributes.DEEP_DEDUPLICATION_ACTIVE_RETRIEVALS, active)
            try:
                await self._assess_and_record(
                    reference_duplicate_decision,
                    blob_repository,
                    DeduplicationAssessmentPurpose.PERFORMANCE_SHADOW,
                )
            except DeduplicationInputError:
                trace_attribute(
                    Attributes.DEEP_DEDUPLICATION_OUTCOME,
                    DeepDeduplicationOutcome.UNSEARCHABLE.value,
                )
            except CandidateSearchTruncatedError as exc:
                trace_attribute(
                    Attributes.DEEP_DEDUPLICATION_OUTCOME,
                    DeepDeduplicationOutcome.TRUNCATED.value,
                )
                trace_attribute(Attributes.DEEP_DEDUPLICATION_STOPPED_BY, exc.bound)
                trace_attribute(Attributes.CANDIDATE_SELECTION_ES_TOOK_MS, exc.took_ms)
                logger.warning(
                    "Deep deduplication retrieval was stopped by its bound.",
                    reason=str(exc),
                )
            except Exception:
                trace_attribute(
                    Attributes.DEEP_DEDUPLICATION_OUTCOME,
                    DeepDeduplicationOutcome.FAILED.value,
                )
                raise
            else:
                trace_attribute(
                    Attributes.DEEP_DEDUPLICATION_OUTCOME,
                    DeepDeduplicationOutcome.COMPLETED.value,
                )
            finally:
                # After the work, or the high-water mark predates this retrieval.
                trace_attribute(
                    Attributes.DEEP_DEDUPLICATION_PEAK_RSS_BYTES, _peak_resident_bytes()
                )

    @sql_unit_of_work
    async def add_identifier(
        self, reference_id: UUID, identifier: ExternalIdentifier
    ) -> LinkedExternalIdentifier:
        """Register an identifier, persisting it to the database."""
        reference = await self.sql_uow.references.get_by_pk(reference_id)
        db_identifier = LinkedExternalIdentifier(
            reference_id=reference.id,
            identifier=identifier,
        )
        return await self.sql_uow.external_identifiers.add(db_identifier)

    async def _store_full_texts(
        self,
        reference: Reference,
        blob_repository: BlobRepository,
    ) -> list[str]:
        """
        Copy every remote full-text enhancement into our blob storage.

        FT enhancements that fail to store (fetch error, declared
        sha256/byte_size mismatch) are dropped from ``reference.enhancements``
        and a description of the failure is returned. The reference itself is
        not failed.
        """
        if not reference.enhancements:
            return []

        errors: list[str] = []
        kept: list[Enhancement] = []
        for enhancement in reference.enhancements:
            if enhancement.content.enhancement_type != EnhancementType.FULL_TEXT:
                kept.append(enhancement)
                continue
            try:
                await self._enhancement_service.store_full_text(
                    enhancement, blob_repository
                )
            except FullTextIngestionError as exc:
                logger.warning(
                    "Failed to store full text enhancement.",
                    reference_id=str(reference.id),
                    enhancement_id=str(enhancement.id),
                    exc=repr(exc),
                )
                errors.append(str(exc))
                continue
            kept.append(enhancement)
        reference.enhancements = kept
        return errors

    @sql_unit_of_work
    @es_unit_of_work
    async def ingest_reference(
        self,
        record_str: str,
        entry_ref: int,
        blob_repository: BlobRepository,
    ) -> ReferenceCreateResult:
        """Ingest a reference from a file."""
        # Full deduplication flow
        reference_create_result = ReferenceCreateResult.from_raw(record_str, entry_ref)
        if not reference_create_result.reference:
            return reference_create_result

        # Strip linked data enhancements that fail validation
        valid_enhancements = []
        for enhancement in reference_create_result.reference.enhancements or []:
            if enhancement.content.enhancement_type == EnhancementType.LINKED_DATA:
                try:
                    ld_result = await self._linked_data_validation_service.validate(
                        data=enhancement.content.data,
                        vocabulary_uri=str(enhancement.content.vocabulary_uri),
                    )
                except VocabularyFetchError as exc:
                    logger.warning(
                        "Vocabulary failed to fetch or parse.",
                        exc=repr(exc),
                    )
                    reference_create_result.errors.append(
                        "Could not fetch or parse the vocabulary needed to "
                        "validate this enhancement. This may be transient. "
                        f"Detail: {exc}"
                    )
                    continue
                if not ld_result.conforms:
                    reference_create_result.errors.extend(ld_result.errors)
                    continue
            valid_enhancements.append(enhancement)
        reference_create_result.reference.enhancements = valid_enhancements

        reference = self._anti_corruption_service.reference_from_sdk_file_input(
            reference_create_result.reference
        )
        reference_create_result.reference_id = reference.id
        trace_attribute(Attributes.REFERENCE_ID, str(reference.id))

        reference_create_result.errors.extend(
            await self._store_full_texts(reference, blob_repository)
        )

        canonical_reference = await self._deduplication_service.find_exact_duplicate(
            reference
        )
        if canonical_reference:
            logger.info(
                "Exact duplicate found during ingestion",
                reference_id=str(reference.id),
                canonical_reference_id=str(canonical_reference.id),
            )
            await self._deduplication_service.register_exact_duplicate_import_decision(
                reference_id=reference.id,
                canonical_reference_id=canonical_reference.id,
            )
            return reference_create_result

        duplicate_decision = (
            await self._deduplication_service.register_pending_import_decision(
                reference_id=reference.id
            )
        )
        await self._merge_reference(reference)
        reference_create_result.duplicate_decision_id = duplicate_decision.id

        return reference_create_result

    @sql_unit_of_work
    async def register_reference_enhancement_request(
        self,
        enhancement_request: EnhancementRequest,
    ) -> EnhancementRequest:
        """Create an enhancement request."""
        await self.sql_uow.references.verify_pk_existence(
            enhancement_request.reference_ids
        )

        await self.sql_uow.enhancement_requests.add(enhancement_request)

        await self._create_pending_enhancements(
            robot_id=enhancement_request.robot_id,
            reference_ids=enhancement_request.reference_ids,
            enhancement_request_id=enhancement_request.id,
        )

        return enhancement_request

    async def _create_pending_enhancements(
        self,
        robot_id: UUID,
        reference_ids: Iterable[UUID],
        enhancement_request_id: UUID | None = None,
        source: str | None = None,
    ) -> None:
        """
        Create pending enhancements for the given references.

        Idempotent over ``(enhancement_request_id, reference_id)``.
        """
        pending_enhancements_to_create = [
            PendingEnhancement(
                reference_id=ref_id,
                robot_id=robot_id,
                enhancement_request_id=enhancement_request_id,
                source=source,
            )
            for ref_id in reference_ids
        ]

        if pending_enhancements_to_create:
            await self.sql_uow.pending_enhancements.add_bulk_ignore_conflicts(
                pending_enhancements_to_create
            )

    @sql_unit_of_work
    async def create_pending_enhancements(
        self,
        robot_id: UUID,
        reference_ids: Iterable[UUID],
        enhancement_request_id: UUID | None = None,
        source: str | None = None,
    ) -> None:
        """Create pending enhancements in their own transaction."""
        await self._create_pending_enhancements(
            robot_id=robot_id,
            reference_ids=reference_ids,
            enhancement_request_id=enhancement_request_id,
            source=source,
        )

    @es_unit_of_work
    async def count_search_matches(self, search: SearchQuery) -> ESSearchTotal:
        """Count the references the search matches."""
        return await self._search_service.count(search)

    @es_generator_unit_of_work
    async def scan_search_reference_ids(
        self, search: SearchQuery
    ) -> AsyncGenerator[list[UUID], None]:
        """Yield the IDs of every reference the search matches, a page at a time."""
        async for page in self._search_service.scan(
            search, page_size=ES_MAX_PAGE_SIZE, score=False
        ):
            yield [hit.id for hit in page.hits]

    async def register_search_enhancement_request(
        self, enhancement_request: EnhancementRequest
    ) -> EnhancementRequest:
        """Persist a pending search enhancement request."""
        return await self._enhancement_service.register_search_enhancement_request(
            enhancement_request
        )

    @es_unit_of_work
    async def collect_pending_enhancements_from_search(
        self, enhancement_request_id: UUID
    ) -> None:
        """Scan the request's search and create pending enhancements, page by page."""
        enhancement_request = (
            await self._enhancement_service.claim_search_enhancement_request(
                enhancement_request_id
            )
        )
        if enhancement_request is None:
            logger.info(
                "Skipping search enhancement request; not pending",
                enhancement_request_id=str(enhancement_request_id),
            )
            return
        if enhancement_request.search is None:
            await self._enhancement_service.fail_search_enhancement_request(
                enhancement_request_id, "Request has no search to collect."
            )
            return
        search = enhancement_request.search
        total_count_recorded = False
        try:
            # Prefetched so the next ES page is retrieved while the current page
            # is being processed.
            async with contextlib.aclosing(
                prefetch(
                    self._search_service.scan(
                        search,
                        score=False,
                        page_size=settings.search_enhancement_scan_page_size,
                    )
                )
            ) as pages:
                async for page in pages:
                    if not total_count_recorded:
                        await self._enhancement_service.record_search_match_total(
                            enhancement_request_id, page.total.value
                        )
                        total_count_recorded = True
                    await self.create_pending_enhancements(
                        robot_id=enhancement_request.robot_id,
                        reference_ids=[hit.id for hit in page.hits],
                        enhancement_request_id=enhancement_request_id,
                    )
            if not total_count_recorded:
                await self._enhancement_service.record_search_match_total(
                    enhancement_request_id, 0
                )
        except Exception as exc:
            logger.exception(
                "Search enhancement request scan failed",
                enhancement_request_id=str(enhancement_request_id),
            )
            await self._enhancement_service.fail_search_enhancement_request(
                enhancement_request_id, f"Failed to collect references: {exc}"
            )
        else:
            await self._enhancement_service.complete_search_enhancement_request(
                enhancement_request_id
            )

    async def fail_search_enhancement_request(
        self, enhancement_request_id: UUID, error: str
    ) -> None:
        """Set the request's search_status to FAILED with an error message."""
        await self._enhancement_service.fail_search_enhancement_request(
            enhancement_request_id, error
        )

    async def get_search_enhancement_request(
        self, enhancement_request_id: UUID
    ) -> tuple[EnhancementRequest, dict[PendingEnhancementStatus, int]]:
        """Fetch a search request with derived status and per-status counts."""
        return await self._enhancement_service.get_search_enhancement_request(
            enhancement_request_id
        )

    @sql_unit_of_work
    async def expire_and_replace_stale_pending_enhancements(
        self,
        max_retry_count: int = 3,
        batch_size: int = settings.expire_pending_enhancements_batch_size,
    ) -> dict[str, int]:
        """
        Expire stale pending enhancements and create replacements.

        Searches for PendingEnhancements with expired leases and:
        1. Moves them to EXPIRED status
        2. Creates new PendingEnhancements as replacements (if retry limit not reached)
        3. Populates the retry_of field to link to the expired enhancement

        Args:
            max_retry_count: Maximum number of retries allowed (default: 3)
            batch_size: Maximum number of enhancements to expire in this run

        Returns:
            Dictionary with counts of expired and replaced_with pending enhancements

        """
        now = datetime.datetime.now(tz=datetime.UTC)
        repo = self.sql_uow.pending_enhancements
        expired_enhancements = await repo.expire_pending_enhancements_past_expiry(
            now=now,
            statuses=[
                PendingEnhancementStatus.PROCESSING,
            ],
            limit=batch_size,
        )

        if not expired_enhancements:
            logger.info("No stale pending enhancements found")
            return {"expired": 0, "replaced_with": 0}

        logger.info(
            "Found batch of stale pending enhancements",
            count=len(expired_enhancements),
        )

        new_pending_enhancements = (
            await self._enhancement_service.create_retry_pending_enhancements(
                expired_enhancements,
                max_retry_count,
            )
        )

        if new_pending_enhancements:
            logger.info(
                "Created new pending enhancements for retry",
                count=len(new_pending_enhancements),
            )

        return {
            "expired": len(expired_enhancements),
            "replaced_with": len(new_pending_enhancements),
        }

    @sql_unit_of_work
    async def get_enhancement_request(
        self,
        enhancement_request_id: UUID,
        preload: list[EnhancementRequestSQLPreloadable] | None = None,
    ) -> EnhancementRequest:
        """Get a batch enhancement request by request id."""
        return await self.sql_uow.enhancement_requests.get_by_pk(
            enhancement_request_id, preload=preload
        )

    async def _get_robot_enhancement_batch(
        self,
        robot_enhancement_batch_id: UUID,
        preload: list[RobotEnhancementBatchSQLPreloadable] | None = None,
    ) -> RobotEnhancementBatch:
        """Get a robot enhancement batch by batch id."""
        return await self.sql_uow.robot_enhancement_batches.get_by_pk(
            robot_enhancement_batch_id, preload=preload
        )

    @sql_unit_of_work
    async def get_robot_enhancement_batch(
        self,
        robot_enhancement_batch_id: UUID,
        preload: list[RobotEnhancementBatchSQLPreloadable] | None = None,
    ) -> RobotEnhancementBatch:
        """Get a robot enhancement batch by batch id."""
        return await self._get_robot_enhancement_batch(
            robot_enhancement_batch_id, preload=preload
        )

    @sql_unit_of_work
    async def get_enhancement_request_with_calculated_status(
        self,
        enhancement_request_id: UUID,
    ) -> EnhancementRequest:
        """Get an enhancement request with calculated status."""
        return await self.sql_uow.enhancement_requests.get_by_pk(
            enhancement_request_id, preload=["status"]
        )

    async def handle_enhancement_result_entry(
        self,
        enhancement: Enhancement,
        access_control_service: ReferenceAccessControlService,
    ) -> tuple[PendingEnhancementStatus, str]:
        """Handle the import of a single batch enhancement result entry."""
        try:
            # Isolate each entry so one failure doesn't abort the rest of the batch.
            async with self.sql_uow.savepoint():
                await self._add_enhancement(enhancement, access_control_service)
        except SQLNotFoundError:
            return (
                PendingEnhancementStatus.FAILED,
                "Reference does not exist.",
            )
        except DuplicateEnhancementError:
            return (
                PendingEnhancementStatus.DISCARDED,
                "Exact duplicate enhancement already exists on reference.",
            )
        except (InvalidPayloadError, AuthError) as e:
            return (PendingEnhancementStatus.FAILED, e.detail)
        except Exception as e:
            if isinstance(e, SQLIntegrityError) and "uq_enhancement_supersedes" in str(
                e.__cause__
            ):
                return (
                    PendingEnhancementStatus.FAILED,
                    f"Enhancement {enhancement.supersedes} has already been "
                    "superseded.",
                )
            logger.exception(
                "Failed to add enhancement to reference.",
                reference_id=enhancement.reference_id,
                enhancement=enhancement,
            )
            return (
                PendingEnhancementStatus.FAILED,
                "Failed to add enhancement to reference.",
            )

        return (
            PendingEnhancementStatus.COMPLETED,
            "Enhancement added.",
        )

    @sql_unit_of_work
    async def validate_and_import_robot_enhancement_batch_result(
        self,
        robot_enhancement_batch: RobotEnhancementBatch,
        blob_repository: BlobRepository,
        access_control_service: ReferenceAccessControlService,
    ) -> ProcessedResults:
        """
        Validate and import the result of a robot enhancement batch.

        This process:
        - streams the result of the robot enhancement batch line-by-line
        - adds the enhancement to the database
        - streams the validation result to the blob storage service line-by-line
        - does some final validation of missing references and updates the request

        ``access_control_service`` carries the entitlements of the robot the batch
        belongs to.
        """
        if not robot_enhancement_batch.result_file:
            msg = "Robot enhancement batch has no result file. This should not happen."
            raise RuntimeError(msg)

        pending_enhancements = robot_enhancement_batch.pending_enhancements
        if not pending_enhancements:
            pending_enhancements = await self.sql_uow.pending_enhancements.find(
                robot_enhancement_batch_id=robot_enhancement_batch.id
            )

        # Mutable sets to track imported enhancement IDs and pending enhancement IDs
        results = ProcessedResults(
            imported_enhancement_ids=set(),
            successful_pending_enhancement_ids=set(),
            failed_pending_enhancement_ids=set(),
            discarded_pending_enhancement_ids=set(),
        )

        validation_result_file = await blob_repository.upload_file_to_blob_storage(
            content=FileStream(
                generator=self._enhancement_service.process_robot_enhancement_batch_result(
                    robot_enhancement_batch_id=robot_enhancement_batch.id,
                    blob_repository=blob_repository,
                    result_file=robot_enhancement_batch.result_file,
                    pending_enhancements=pending_enhancements,
                    add_enhancement=functools.partial(
                        self.handle_enhancement_result_entry,
                        access_control_service=access_control_service,
                    ),
                    results=results,
                    access_control_service=access_control_service,
                )
            ),
            path="enhancement_result",
            filename=f"{robot_enhancement_batch.id}_repo.jsonl",
        )

        await self._enhancement_service.add_validation_result_file_to_robot_enhancement_batch(  # noqa: E501
            robot_enhancement_batch.id, validation_result_file
        )

        return results

    @sql_unit_of_work
    async def mark_robot_enhancement_batch_failed(
        self,
        robot_enhancement_batch_id: UUID,
        error: str,
    ) -> RobotEnhancementBatch:
        """Mark a robot enhancement batch as failed and supply error message."""
        return await self._enhancement_service.mark_robot_enhancement_batch_failed(
            robot_enhancement_batch_id, error
        )

    @sql_unit_of_work
    async def update_enhancement_request_status(
        self,
        enhancement_request_id: UUID,
        status: EnhancementRequestStatus,
    ) -> EnhancementRequest:
        """Update a batch enhancement request."""
        return await self._enhancement_service.update_enhancement_request_status(
            enhancement_request_id, status
        )

    @sql_unit_of_work
    async def update_pending_enhancements_status(
        self,
        pending_enhancement_ids: list[UUID],
        status: PendingEnhancementStatus,
    ) -> int:
        """Update pending enhancements status."""
        return await self._enhancement_service.update_pending_enhancements_status(
            pending_enhancement_ids, status
        )

    @sql_unit_of_work
    async def update_pending_enhancements_status_for_robot_enhancement_batch(
        self,
        robot_enhancement_batch_id: UUID,
        status: PendingEnhancementStatus,
    ) -> int:
        """Update pending enhancements status for a robot enhancement batch."""
        pending_enhancements = await self.sql_uow.pending_enhancements.find(
            robot_enhancement_batch_id=robot_enhancement_batch_id
        )

        if pending_enhancements:
            return await self._enhancement_service.update_pending_enhancements_status(
                [pe.id for pe in pending_enhancements], status
            )

        return 0

    @sql_unit_of_work
    @es_unit_of_work
    async def index_references(
        self,
        reference_ids: Iterable[UUID],
    ) -> None:
        """Index references in Elasticsearch."""
        await self._synchronizer.references.bulk_sql_to_es(reference_ids)

    async def _get_reference_changesets_from_enhancements(
        self,
        enhancement_ids: list[UUID],
    ) -> list[ReferenceWithChangeset]:
        """
        Get the reference changeset from an incoming enhancement.

        This is a temporary adapter, to eventually be superseded by direct passing of
        ReferenceWithChangeset from the enhancing process.
        See the note in docstring of detect_robot_automations().
        """
        enhancements = await self.sql_uow.enhancements.get_by_pks(enhancement_ids)
        # Enhancements are always automated against the references they're imported on.
        # In most cases this will be the canonical reference, triggered by automation.
        # Some edge cases exist where enhancements are added to duplicates, and so we
        # automate on the duplicate. See the robot automation procedure docs for more.

        deduplicated_references: list[
            Reference
        ] = await self._get_deduplicated_references(
            [enhancement.reference_id for enhancement in enhancements]
        )
        references_by_id = {r.id: r for r in deduplicated_references}
        return [
            ReferenceWithChangeset(
                **references_by_id[enhancement.reference_id].model_dump(),
                changeset=Reference(
                    id=enhancement.reference_id, enhancements=[enhancement]
                ),
            )
            for enhancement in enhancements
        ]

    async def _detect_robot_automations(
        self,
        reference: ReferenceWithChangeset | None = None,
        enhancement_ids: Iterable[UUID] | None = None,
    ) -> list[RobotAutomationPercolationResult]:
        """Detect and dispatch robot automations for an added reference/enhancement."""
        robot_automations: list[RobotAutomationPercolationResult] = []

        if reference:
            robot_automations.extend(
                await self.es_uow.robot_automations.percolate([reference])
            )
        if enhancement_ids:
            for enhancement_id_chunk in list_chunker(
                list(enhancement_ids),
                settings.es_percolation_chunk_size_override.get(
                    ESPercolationOperation.ROBOT_AUTOMATION,
                    settings.default_es_percolation_chunk_size,
                ),
            ):
                robot_automations.extend(
                    await self.es_uow.robot_automations.percolate(
                        await self._get_reference_changesets_from_enhancements(
                            enhancement_id_chunk
                        )
                    )
                )

        # Merge robot_automations on robot_id
        robot_automations_dict: dict[UUID, set[UUID]] = defaultdict(set)
        for automation in robot_automations:
            robot_automations_dict[automation.robot_id] |= automation.reference_ids

        return [
            RobotAutomationPercolationResult(
                robot_id=robot_id,
                reference_ids=list(reference_ids),
            )
            for robot_id, reference_ids in robot_automations_dict.items()
        ]

    @es_unit_of_work
    @sql_unit_of_work
    async def detect_robot_automations(
        self,
        reference: ReferenceWithChangeset | None = None,
        enhancement_ids: Iterable[UUID] | None = None,
    ) -> list[RobotAutomationPercolationResult]:
        """
        Detect robot automations for a set of references or enhancements.

        NB this is currently in a bit of an asymmetric state. Imports are processed
        per-reference, and enhancement fulfillments are processed per-batch. If/when we
        process enhancements per-reference, then the enhancement_ids parameter and
        translation can be removed in favour of directly passing in a
        ReferenceWithChangeset.
        """
        return await self._detect_robot_automations(
            reference=reference, enhancement_ids=enhancement_ids
        )

    @sql_unit_of_work
    @es_unit_of_work
    async def repopulate_robot_automation_percolation_index(
        self,
    ) -> None:
        """
        Repopulate the robot automation percolation index.

        We assume the scale is small enough that we can do this naively.
        """
        for robot_automation in await self.sql_uow.robot_automations.get_all():
            await self._synchronizer.robot_automations.sql_to_es(robot_automation.id)

    @sql_unit_of_work
    async def get_robot_automations(self) -> list[RobotAutomation]:
        """Get all robot automations."""
        return await self.sql_uow.robot_automations.get_all()

    @sql_unit_of_work
    async def get_robot_automation(self, automation_id: UUID) -> RobotAutomation:
        """Get a robot automation by id."""
        return await self.sql_uow.robot_automations.get_by_pk(automation_id)

    @sql_unit_of_work
    @es_unit_of_work
    async def add_robot_automation(
        self, robot_service: RobotService, automation: RobotAutomation
    ) -> RobotAutomation:
        """Add a robot automation."""
        # Check existence first
        await robot_service.get_robot(automation.robot_id)

        # We do the indexing inside the SQL UoW as the ES indexing actually provides
        # some handy validation against the index itself. This is caught with an API-
        # level exception handler, so we don't need to handle it here.
        await self.sql_uow.robot_automations.add(automation)
        return await self._synchronizer.robot_automations.sql_to_es(automation.id)

    @sql_unit_of_work
    @es_unit_of_work
    async def update_robot_automation(
        self,
        automation: RobotAutomation,
        robot_service: RobotService,
    ) -> RobotAutomation:
        """Update a robot automation."""
        # Check existence first
        await self.sql_uow.robot_automations.get_by_pk(automation.id)
        await robot_service.get_robot(automation.robot_id)

        # We do the indexing inside the SQL UoW as the ES indexing actually provides
        # some handy validation against the index itself. This is caught with an API-
        # level exception handler, so we don't need to handle it here.
        automation = await self.sql_uow.robot_automations.merge(automation)
        return await self._synchronizer.robot_automations.sql_to_es(automation.id)

    @sql_unit_of_work
    async def get_reference_duplicate_decision(
        self,
        reference_duplicate_decision_id: UUID,
    ) -> ReferenceDuplicateDecision:
        """Get a reference duplicate decision by id."""
        return await self.sql_uow.reference_duplicate_decisions.get_by_pk(
            reference_duplicate_decision_id
        )

    async def apply_reference_duplicate_decision_side_effects(
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        *,
        decision_changed: bool,
        reproject: bool = True,
    ) -> ReferenceDuplicateDecision:
        """
        Apply side-effects of a reference duplicate decision.

        This reprojects the deduplicated reference to ES, and triggers any robot
        automations if the decision has changed.
        """
        if reference_duplicate_decision.active_decision:
            if reproject:
                await self._synchronizer.references.sql_to_es(
                    reference_duplicate_decision.reference_id
                )
            if decision_changed:
                reference = await self._get_canonical_reference_with_implied_changeset(
                    reference_duplicate_decision.reference_id
                )
                await self._detect_and_dispatch_robot_automations(
                    reference=reference,
                    source_str=f"DuplicateDecision:{reference_duplicate_decision.id}",
                )
        return reference_duplicate_decision

    @sql_unit_of_work
    @es_unit_of_work
    # Innermost, so the unit-of-work spans do not take the attributes set below.
    @tracer.start_as_current_span("Deduplicate reference")
    async def process_reference_duplicate_decision(
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        *,
        blob_repository: BlobRepository,
    ) -> list[UUID]:
        """
        Process a reference duplicate decision.

        Returns the reference ids to reproject once the decision commits.
        """
        trace_attribute(
            Attributes.REFERENCE_ID, str(reference_duplicate_decision.reference_id)
        )
        trace_attribute(
            Attributes.DEDUPLICATION_CANDIDATE_SEARCH_ENABLED,
            settings.feature_flags.enable_canonical_candidate_search,
        )
        trace_attribute(
            Attributes.DEDUPLICATION_TRUSTED_IDENTIFIER_SHORTCUT_ENABLED,
            bool(settings.trusted_unique_identifier_types),
        )
        trace_attribute(
            Attributes.DEDUPLICATION_DEEP_DEDUPLICATION_ENABLED,
            settings.feature_flags.enable_deep_deduplication,
        )
        if settings.trusted_unique_identifier_types:
            shortcutted_decisions = await self._deduplication_service.shortcut_deduplication_using_identifiers(  # noqa: E501
                reference_duplicate_decision,
                settings.trusted_unique_identifier_types,
            )
            if shortcutted_decisions:
                subject_decision, *side_effect_decisions = shortcutted_decisions
                trace_attribute(
                    Attributes.DEDUPLICATION_ROUTE,
                    DeduplicationRoute.IDENTIFIER_SHORTCUT.value,
                )
                trace_attribute(
                    Attributes.DEDUPLICATION_DETERMINATION,
                    subject_decision.duplicate_determination.value,
                )
                trace_attribute(
                    Attributes.DEDUPLICATION_SIDE_EFFECT_DECISION_COUNT,
                    len(side_effect_decisions),
                )
                for decision in shortcutted_decisions:
                    await self.apply_reference_duplicate_decision_side_effects(
                        decision,
                        decision_changed=True,
                        reproject=False,
                    )
                return [
                    decision.reference_id
                    for decision in shortcutted_decisions
                    if decision.active_decision
                ]

        if not settings.feature_flags.enable_canonical_candidate_search:
            trace_attribute(
                Attributes.DEDUPLICATION_ROUTE, DeduplicationRoute.DISABLED.value
            )
            reference_duplicate_decision.duplicate_determination = (
                DuplicateDetermination.UNSEARCHABLE
            )
            reference_duplicate_decision.detail = (
                "Canonical candidate search is disabled."
            )
        elif settings.feature_flags.enable_automatic_deduplication_decisions:
            trace_attribute(
                Attributes.DEDUPLICATION_ROUTE,
                DeduplicationRoute.AUTOMATIC_DECISION.value,
            )
            reference_duplicate_decision = await self._decide_from_assessment(
                reference_duplicate_decision, blob_repository
            )
            if (
                reference_duplicate_decision.duplicate_determination
                == DuplicateDetermination.UNRESOLVED
            ):
                # Inactive, so there is nothing to map and no side effects.
                await self.sql_uow.reference_duplicate_decisions.merge(
                    reference_duplicate_decision
                )
                trace_attribute(
                    Attributes.DEDUPLICATION_DETERMINATION,
                    DuplicateDetermination.UNRESOLVED.value,
                )
                return []
        else:
            trace_attribute(
                Attributes.DEDUPLICATION_ROUTE,
                DeduplicationRoute.CANDIDATE_SEARCH.value,
            )
            candidate_selection = (
                await self._deduplication_service.select_candidate_canonicals(
                    reference_duplicate_decision.reference_id
                )
            )
            reference_duplicate_decision = (
                await self._deduplication_service.determine_canonical_from_candidates(
                    reference_duplicate_decision,
                    candidate_selection,
                )
            )
        return await self._apply_duplicate_decision(reference_duplicate_decision)

    async def _apply_duplicate_decision(
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        *,
        tolerate_automation_failure: bool = False,
    ) -> list[UUID]:
        """Apply a decision, returning the reference ids to reproject."""
        (
            reference_duplicate_decision,
            decision_changed,
            _,
        ) = await self._deduplication_service.map_duplicate_decision(
            reference_duplicate_decision
        )
        trace_attribute(
            Attributes.DEDUPLICATION_DETERMINATION,
            reference_duplicate_decision.duplicate_determination.value,
        )
        trace_attribute(Attributes.DEDUPLICATION_DECISION_CHANGED, decision_changed)

        try:
            await self.apply_reference_duplicate_decision_side_effects(
                reference_duplicate_decision,
                decision_changed=decision_changed,
                reproject=False,
            )
        except Exception:
            if not tolerate_automation_failure:
                raise
            logger.exception(
                "Robot automations failed, keeping the decision without them.",
                reference_id=str(reference_duplicate_decision.reference_id),
            )
        return (
            [reference_duplicate_decision.reference_id]
            if reference_duplicate_decision.active_decision
            else []
        )

    async def _assess_and_record(
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        blob_repository: BlobRepository,
        purpose: DeduplicationAssessmentPurpose,
    ) -> DeduplicationAssessment:
        """Assess a reference and record the assessment against its decision."""
        assessor = DeduplicationAssessmentService(
            candidate_selector=functools.partial(
                self._deduplication_service.get_deduplication_candidates,
                deep_deduplication=True,
                request_timeout=settings.dedup_scoring.retrieval_timeout_seconds,
            ),
            reference_reader=self.sql_uow.references,
            pair_scorer=DeduperPairScorer(),
        )
        assessment = await assessor.evaluate(reference_duplicate_decision.reference_id)
        recorder = DeduplicationAssessmentRecorder(
            record_store=self.sql_uow.deduplication_assessments,
            payload_writer=BlobAssessmentPayloadWriter(blob_repository=blob_repository),
            recording_config=settings.dedup_assessment_recording,
        )
        # Keyed by the decision id, which links the two.
        await recorder.record(
            assessment,
            purpose=purpose,
            policy_generation=ACTING_POLICY_GENERATION,
            idempotency_key=reference_duplicate_decision.id,
        )
        return assessment

    async def _decide_from_assessment(
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        blob_repository: BlobRepository,
    ) -> ReferenceDuplicateDecision:
        """Decide a reference from a recorded assessment."""
        try:
            # The record commits with the decision, so a retry only runs after a
            # rollback and records afresh.
            assessment = await self._assess_and_record(
                reference_duplicate_decision,
                blob_repository,
                DeduplicationAssessmentPurpose.DEDUPLICATION,
            )
        except CandidateSearchTruncatedError as exc:
            # A retry would hit the same bound.
            reference_duplicate_decision.duplicate_determination = (
                DuplicateDetermination.UNSEARCHABLE
            )
            reference_duplicate_decision.detail = (
                f"Candidate retrieval truncated: {exc}"
            )
            return reference_duplicate_decision
        except DeduplicationInputError as exc:
            reference_duplicate_decision.duplicate_determination = (
                DuplicateDetermination.UNSEARCHABLE
            )
            reference_duplicate_decision.detail = str(exc)
            return reference_duplicate_decision

        result = decide_from_assessment(assessment)
        if (
            result.canonical_reference_id
            and not (
                await self.sql_uow.references.get_by_pk(
                    result.canonical_reference_id, preload=["duplicate_decision"]
                )
            ).is_canonical
        ):
            result = ReferenceDuplicateDeterminationResult(
                duplicate_determination=DuplicateDetermination.UNRESOLVED,
                detail=(
                    f"Unresolved: {DeduplicationUnresolvedReason.NON_CANONICAL_MATCH}"
                ),
            )
        reference_duplicate_decision.duplicate_determination = (
            result.duplicate_determination
        )
        reference_duplicate_decision.canonical_reference_id = (
            result.canonical_reference_id
        )
        reference_duplicate_decision.detail = result.detail
        return reference_duplicate_decision

    @sql_unit_of_work
    @es_unit_of_work
    async def reproject_references(self, reference_ids: list[UUID]) -> None:
        """Reproject references to Elasticsearch."""
        for reference_id in reference_ids:
            await self._synchronizer.references.sql_to_es(reference_id)

    @sql_unit_of_work
    @es_unit_of_work
    async def mark_duplicate_decision_unsearchable(
        self, reference_duplicate_decision_id: UUID, detail: str
    ) -> list[UUID]:
        """
        Mark a decision unsearchable if it is still pending.

        Returns the reference ids to reproject once committed.
        """
        reference_duplicate_decision = (
            await self.sql_uow.reference_duplicate_decisions.get_by_pk(
                reference_duplicate_decision_id
            )
        )
        if (
            reference_duplicate_decision.duplicate_determination
            != DuplicateDetermination.PENDING
        ):
            return []
        reference_duplicate_decision.duplicate_determination = (
            DuplicateDetermination.UNSEARCHABLE
        )
        reference_duplicate_decision.detail = detail
        # Retries often run out because Elasticsearch is down, which automations
        # also need.
        return await self._apply_duplicate_decision(
            reference_duplicate_decision, tolerate_automation_failure=True
        )

    @sql_unit_of_work
    async def claim_and_create_robot_enhancement_batch(
        self,
        robot_id: UUID,
        limit: int,
        lease_duration: datetime.timedelta,
        blob_repository: BlobRepository,
        access_control_service: ReferenceAccessControlService,
    ) -> RobotEnhancementBatch | None:
        """
        Atomically claim pending enhancements and create a robot enhancement batch.

        Returns None if no pending enhancements are available.
        """
        pending_enhancements = (
            await self.sql_uow.pending_enhancements.find_available_for_robot(
                robot_id=robot_id,
                limit=limit,
            )
        )

        if not pending_enhancements:
            return None

        # There is a restriction in EnhancementService._categorize_enhancements
        # that reference IDs are unique per batch. The below adapter is a band-aid to
        # enforce that restriction here. Any pending enhancements beyond the first for a
        # given reference ID are filtered out, and hence not accepted, and can be picked
        # up in a future batch.
        # See https://github.com/destiny-evidence/destiny-repository/issues/353.
        pending_enhancements = list(
            {pe.reference_id: pe for pe in reversed(pending_enhancements)}.values()
        )

        robot_enhancement_batch = RobotEnhancementBatch(robot_id=robot_id)

        await self.sql_uow.robot_enhancement_batches.add(robot_enhancement_batch)

        pending_enhancement_ids = [pe.id for pe in pending_enhancements]
        if pending_enhancement_ids:
            await self.sql_uow.pending_enhancements.bulk_update(
                pks=pending_enhancement_ids,
                status=PendingEnhancementStatus.PROCESSING,
                robot_enhancement_batch_id=robot_enhancement_batch.id,
                expires_at=apply_positive_timedelta(lease_duration),
            )

        reference_data_file = await self.stream_references_to_blob(
            reference_ids=[pe.reference_id for pe in pending_enhancements],
            export_format=ExportFormat.JSONL,
            access_control_service=access_control_service,
            blob_repository=blob_repository,
            path="robot_enhancement_batch_reference_data",
            filename=f"{robot_enhancement_batch.id}.jsonl",
            chunk_size=settings.upload_file_chunk_size_override.get(
                UploadFile.ROBOT_ENHANCEMENT_REFERENCE_DATA,
                settings.default_upload_file_chunk_size,
            ),
        )

        return await self._enhancement_service.build_robot_enhancement_batch(
            blob_repository=blob_repository,
            robot_enhancement_batch=robot_enhancement_batch,
            reference_data_file=reference_data_file,
        )

    @sql_unit_of_work
    async def renew_robot_enhancement_batch_lease(
        self,
        robot_enhancement_batch_id: UUID,
        lease_duration: datetime.timedelta,
    ) -> tuple[int, datetime.datetime]:
        """Renew a robot enhancement batch lease."""
        await self.sql_uow.robot_enhancement_batches.verify_pk_existence(
            [robot_enhancement_batch_id]
        )
        expiry = apply_positive_timedelta(lease_duration)
        updated = await self.sql_uow.pending_enhancements.bulk_update_by_filter(
            filter_conditions={
                "robot_enhancement_batch_id": robot_enhancement_batch_id,
                # If a robot lets a pending enhancement expire, it must use a
                # new robot enhancement batch to re-process it.
                "status": PendingEnhancementStatus.PROCESSING,
            },
            expires_at=expiry,
        )
        return updated, expiry

    @sql_unit_of_work
    async def register_pending_invoke_api_decisions(
        self,
        reference_ids: ReferenceIds,
    ) -> list[ReferenceDuplicateDecision]:
        """Register system decisions created through the invoke API."""
        return await self.sql_uow.reference_duplicate_decisions.add_bulk(
            [
                ReferenceDuplicateDecision(
                    reference_id=reference_id,
                    decision_authority=DuplicateDecisionAuthority.SYSTEM,
                    decision_trigger=DuplicateDecisionTrigger.INVOKE_API,
                    duplicate_determination=DuplicateDetermination.PENDING,
                )
                for reference_id in reference_ids.reference_ids
            ]
        )

    async def invoke_deduplication_for_references(
        self,
        reference_ids: ReferenceIds,
    ) -> None:
        """Invoke deduplication for a list of references."""
        reference_duplicate_decisions = (
            await self.register_pending_invoke_api_decisions(
                reference_ids,
            )
        )
        for decision in reference_duplicate_decisions:
            await queue_task_with_trace(
                ("app.domain.references.tasks", "process_reference_duplicate_decision"),
                reference_duplicate_decision_id=decision.id,
                priority=TaskPriority.LOW,
                otel_enabled=settings.otel_enabled,
            )

    @es_unit_of_work
    async def search_references(
        self,
        query: SearchQuery,
        *,
        page_size: int,
        page: int = 1,
        sort: list[str] | None = None,
    ) -> ESSearchResult:
        """Search for references matching the given query specification."""
        return await self._search_service.search(
            query,
            page=page,
            page_size=page_size,
            sort=sort,
        )

    @es_unit_of_work
    async def aggregate_facets(
        self,
        query: SearchQuery,
        facets: Sequence[FacetType],
        vocabulary_uri: str | None = None,
        axes: Sequence[str] | None = None,
        *,
        include_totals: bool = False,
    ) -> FacetResult:
        """Count occurrences per facet across references matching the query."""
        return await self._search_service.aggregate_facets(
            query, facets, vocabulary_uri, axes, include_totals=include_totals
        )

    @es_unit_of_work
    async def aggregate_cross_facet(
        self,
        query: SearchQuery,
        axes: tuple[str, str],
        vocabulary_uri: str | None = None,
    ) -> CrossFacetResult:
        """Cross-tabulate two axes across references matching the query."""
        return await self._search_service.aggregate_cross_facet(
            query, axes, vocabulary_uri
        )

    @tracer.start_as_current_span("Detect and dispatch robot automations")
    async def _detect_and_dispatch_robot_automations(
        self,
        reference: ReferenceWithChangeset | None = None,
        enhancement_ids: Iterable[UUID] | None = None,
        source_str: str | None = None,
        skip_robot_id: UUID | None = None,
    ) -> None:
        """
        Request default enhancements for a set of references.

        Technically this is a task distributor, not a task - may live in a higher layer
        later in life.

        NB this is in a transient state, see comments in
        ReferenceService.detect_robot_automations.
        """
        robot_automations = await self._detect_robot_automations(
            reference=reference,
            enhancement_ids=enhancement_ids,
        )
        trace_attribute(Attributes.ROBOT_AUTOMATION_MATCH_COUNT, len(robot_automations))
        pending_enhancement_count = 0
        for robot_automation in robot_automations:
            if robot_automation.robot_id == skip_robot_id:
                logger.warning(
                    "Detected robot automation loop, skipping."
                    " This is likely a problem in the percolation query.",
                    robot_id=str(robot_automation.robot_id),
                    source=source_str,
                )
                continue
            await self._create_pending_enhancements(
                robot_id=robot_automation.robot_id,
                reference_ids=robot_automation.reference_ids,
                source=source_str,
            )
            pending_enhancement_count += len(robot_automation.reference_ids)

        trace_attribute(
            Attributes.ROBOT_AUTOMATION_PENDING_ENHANCEMENT_COUNT,
            pending_enhancement_count,
        )
        if robot_automations:
            logger.info(
                "Dispatched robot automations.",
                match_count=len(robot_automations),
                pending_enhancement_count=pending_enhancement_count,
                source=source_str,
            )

    @sql_unit_of_work
    @es_unit_of_work
    async def detect_and_dispatch_robot_automations(
        self,
        reference: ReferenceWithChangeset | None = None,
        enhancement_ids: Iterable[UUID] | None = None,
        source_str: str | None = None,
        skip_robot_id: UUID | None = None,
    ) -> None:
        """Detect and dispatch robot automations for an added reference/enhancement."""
        await self._detect_and_dispatch_robot_automations(
            reference=reference,
            enhancement_ids=enhancement_ids,
            source_str=source_str,
            skip_robot_id=skip_robot_id,
        )

    @sql_unit_of_work
    @es_unit_of_work
    async def make_duplicate_decisions(
        self,
        duplicate_decisions: list[ReferenceDuplicateDecision],
    ) -> list[ReferenceDuplicateDecision]:
        """
        Make duplicate decisions for a list of reference duplicate decisions.

        Decisions are processed in the order provided. If a duplicate decision
        references a canonical that is declared in the same request, the canonical
        must appear first.
        """
        results: list[ReferenceDuplicateDecision] = []
        for duplicate_decision in duplicate_decisions:
            (
                reference_duplicate_decision,
                decision_changed,
                old_decision,
            ) = await self._deduplication_service.map_duplicate_decision(
                duplicate_decision, allow_destructive_decision=True
            )
            await self.apply_reference_duplicate_decision_side_effects(
                reference_duplicate_decision,
                decision_changed=decision_changed,
            )
            if (
                old_decision
                and old_decision.canonical_reference_id
                and reference_duplicate_decision.canonical_reference_id
                != old_decision.canonical_reference_id
            ):
                # We forcibly moved this duplicate, either to be a duplicate of a
                # different canonical, or to be canonical itself. Re-apply any
                # side effects for the old canonical reference, to allow it to
                # retrigger any automations and recalculate enhancements without
                # the old duplicate's data.
                old_canonical = await self.sql_uow.references.get_by_pk(
                    old_decision.canonical_reference_id,
                    preload=["duplicate_decision"],
                )
                if old_canonical.duplicate_decision:
                    await self.apply_reference_duplicate_decision_side_effects(
                        old_canonical.duplicate_decision,
                        decision_changed=True,
                    )
            results.append(reference_duplicate_decision)
        return results
