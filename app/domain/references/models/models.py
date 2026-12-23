"""Models associated with references."""

import datetime
import json
from collections.abc import Iterable
from enum import StrEnum, auto
from typing import Annotated, Any, Literal, Self
from uuid import UUID

import destiny_sdk

# Explicitly import these models for easy importing in the rest of the codebase
# This allows us to abstract them later if we need (as has already happened with
# EnhancementContent!)
from destiny_sdk.enhancements import EnhancementType
from destiny_sdk.identifiers import ExternalIdentifier, ExternalIdentifierType
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    JsonValue,
    PositiveInt,
    StringConstraints,
    TypeAdapter,
    computed_field,
    field_serializer,
    field_validator,
    model_validator,
)

from app.core.telemetry.logger import get_logger
from app.domain.base import (
    DomainBaseModel,
    ProjectedBaseModel,
    SQLAttributeMixin,
    SQLTimestampMixin,
    StateMachineMixin,
)
from app.domain.references.services.world_bank_income_groups import WBIncomeGroupID
from app.domain.references.services.world_bank_regions import WBRegionID
from app.persistence.blob.models import BlobStorageFile
from app.persistence.es.persistence import ESFacetBucket, ESSearchTotal
from app.utils.time_and_date import apply_positive_timedelta

logger = get_logger(__name__)

ExternalIdentifierAdapter: TypeAdapter[ExternalIdentifier] = TypeAdapter(
    ExternalIdentifier,
)


class EnhancementRequestStatus(StrEnum):
    """The status of an enhancement request."""

    RECEIVED = auto()
    """Enhancement request has been received by the repo."""
    ACCEPTED = auto()
    """Enhancement request has been accepted by the robot."""
    PROCESSING = auto()
    """Enhancement request is being processed by the robot."""
    REJECTED = auto()
    """Enhancement request has been rejected by the robot."""
    PARTIAL_FAILED = auto()
    """Some enhancements failed to create."""
    FAILED = auto()
    """All enhancements failed to create."""
    IMPORTING = auto()
    """Enhancements have been received by the repo and are being imported."""
    INDEXING = auto()
    """Enhancements have been imported and are being indexed."""
    INDEXING_FAILED = auto()
    """Enhancements have been imported but indexing failed."""
    COMPLETED = auto()
    """All enhancements have been created."""


class ExportStatus(StateMachineMixin, StrEnum):
    """The status of an export job."""

    PENDING = auto()
    """Export job has been queued."""
    RUNNING = auto()
    """Export job is being processed."""
    COMPLETED = auto()
    """Export job has completed and the file is available."""
    FAILED = auto()
    """Export job failed before producing a file."""

    @classmethod
    def transitions(cls) -> dict["ExportStatus", set["ExportStatus"]]:
        """
        Define the allowed state transitions for exports.

        A running export can be claimed again by a redelivered task.
        """
        return {
            cls.PENDING: {cls.RUNNING, cls.FAILED},
            cls.RUNNING: {cls.RUNNING, cls.COMPLETED, cls.FAILED},
            cls.COMPLETED: set(),
            cls.FAILED: set(),
        }


# Retained for backward compatibility; export status is not search-specific.
SearchExportStatus = ExportStatus


class EnhancementRequestSearchStatus(StrEnum):
    """Progress of the search phase of a search-based enhancement request."""

    PENDING = auto()
    """Search has been queued."""
    SEARCHING = auto()
    """The search is being scanned and enhancements requested."""
    COMPLETED = auto()
    """All matching references have had enhancements requested."""
    FAILED = auto()
    """Search failed before all enhancements were requested."""


class ExportFormat(StrEnum):
    """The serialization format of a reference export."""

    JSONL = auto()
    """JSON Lines: one reference per line."""
    RIS = auto()
    """RIS: tagged citation format consumed by reference managers."""

    @property
    def extension(self) -> str:
        """The file extension for this format."""
        return self.value


class Visibility(StrEnum):
    """
    The visibility of a data element in the repository.

    This is used to manage whether information should be publicly available or
    restricted (generally due to copyright constraints from publishers).

    TODO: Implement data governance layer to manage this.
    """

    PUBLIC = auto()
    """Visible to the general public without authentication."""
    RESTRICTED = auto()
    """Requires authentication to be visible."""
    HIDDEN = auto()
    """Is not visible, but may be passed to data mining processes."""


class DeduplicationRoute(StrEnum):
    """How deduplication resolved a reference."""

    IDENTIFIER_SHORTCUT = auto()
    """A configured trusted identifier type matched, so Elasticsearch was never
    consulted."""
    CANDIDATE_SEARCH = auto()
    """Candidates were retrieved but not deduplicated."""
    DISABLED = auto()
    """Candidate search is switched off in this environment."""
    AUTOMATIC_DECISION = auto()
    """Candidates were retrieved and deduplicated."""


class DeduplicationUnresolvedReason(StrEnum):
    """Why an automatic decision was left unresolved."""

    MULTIPLE_CLEARING = auto()
    """More than one candidate matched."""
    UNSCORABLE_CANDIDATE = auto()
    """A candidate could not be scored."""
    NON_CANONICAL_MATCH = auto()
    """The only match is not canonical."""


class DeepDeduplicationOutcome(StrEnum):
    """How a deep deduplication shadow assessment ended."""

    COMPLETED = auto()
    """The assessment was recorded. No decision is taken from it."""
    FAILED = auto()
    """The assessment raised; the caller logs it and the decision proceeds anyway."""
    TRUNCATED = auto()
    """Elasticsearch stopped the search at the document cap or server-side
    timeout, so no complete candidate set exists for this reference."""
    UNSEARCHABLE = auto()
    """The reference's own data could not be searched or scored."""


class IdentifierCandidateOutcome(StrEnum):
    """How the best identifier-surfaced candidate fared against the rest."""

    NONE = auto()
    """No candidate was surfaced by an identifier match."""
    TOP = auto()
    """An identifier-surfaced candidate scored highest."""
    BEATEN = auto()
    """A candidate no identifier surfaced outscored every one an identifier did."""
    UNSCORED = auto()
    """Every identifier-surfaced candidate was unscorable."""


class OpenAlexRelation(StrEnum):
    """How the top-scoring candidate's OpenAlex ID relates to the incoming one."""

    ABSENT = auto()
    """One side, or both, has no OpenAlex ID."""
    SAME = auto()
    DIFFERENT = auto()
    """The top-scoring candidate has a different OpenAlex ID."""


class DuplicateDetermination(StrEnum):
    """
    The determination of whether a reference is a duplicate.

    This encodes both a status and a determination.
    """

    PENDING = auto()
    """The duplicate status is still being determined."""
    NOMINATED = auto()
    """
    Candidate canonicals have been identified for the reference and it is being
    further deduplicated.
    """
    DUPLICATE = auto()
    """[TERMINAL] The reference is a duplicate of another reference."""
    EXACT_DUPLICATE = auto()
    """
    [TERMINAL] The reference is an identical subset of another reference and has been
    removed. This is rare and generally occurs in repeated imports.
    """
    CANONICAL = auto()
    """[TERMINAL] The reference is not a duplicate of another reference."""
    UNRESOLVED = auto()
    """Deduplication ran but could not reach a decision."""
    UNSEARCHABLE = auto()
    """[TERMINAL] Deduplication could not be run for this reference."""
    DECOUPLED = auto()
    """
    A decision has been made, but needs further attention. This could
    be due to a change in the canonical mapping, or a reference with existing
    duplicates being marked as a duplicate.
    """

    @classmethod
    def get_terminal_states(cls) -> set["DuplicateDetermination"]:
        """Return the set of terminal DuplicateDetermination states."""
        return {
            cls.DUPLICATE,
            cls.EXACT_DUPLICATE,
            cls.CANONICAL,
            cls.UNSEARCHABLE,
        }


class DuplicateDecisionAuthority(StrEnum):
    """Who had authority for a duplicate decision."""

    UNCLASSIFIED = auto()
    """The authority of a historical decision has not been established."""
    PERSON = auto()
    """A person made the decision."""
    SYSTEM = auto()
    """The repository made the decision automatically."""


class DuplicateDecisionTrigger(StrEnum):
    """The event that caused a duplicate decision to be created."""

    UNCLASSIFIED = auto()
    """The trigger for a historical decision has not been established."""
    MANUAL_API = auto()
    """The manual duplicate-decision API created the decision."""
    IMPORT = auto()
    """Reference import processing created the decision."""
    ENHANCEMENT = auto()
    """Reserved. No path creates enhancement-triggered decisions yet."""
    INVOKE_API = auto()
    """The duplicate-decisions invoke API created the decision."""


class Reference(
    DomainBaseModel,
    ProjectedBaseModel,  # References can self-project to the same structure
    SQLAttributeMixin,
):
    """Core reference model with database attributes included."""

    visibility: Visibility = Field(
        default=Visibility.PUBLIC,
        description="The level of visibility of the reference",
    )
    identifiers: list["LinkedExternalIdentifier"] | None = Field(
        default=None,
        description="A list of `LinkedExternalIdentifiers` for the Reference",
    )
    enhancements: list["Enhancement"] | None = Field(
        default=None,
        description="A list of enhancements for the reference",
    )

    duplicate_decision: "ReferenceDuplicateDecision | None" = Field(
        default=None,
        description="The current active duplicate decision for this reference. If None,"
        " either duplicate_decision has not been preloaded or the duplicate status"
        " is pending.",
    )

    canonical_reference: "Reference | None" = Field(
        default=None,
        description="The canonical reference that this reference is a duplicate of",
    )
    duplicate_references: list["Reference"] | None = Field(
        default=None,
        description="A list of references that this reference duplicates",
    )

    @property
    def is_canonical(self) -> bool | None:
        """
        Pessimistically check if this reference is the canonical version.

        Returns None if no duplicate decision is present, either due to not being
        preloaded or still pending.
        """
        if not self.duplicate_decision:
            return None
        return (
            self.duplicate_decision.duplicate_determination
            == DuplicateDetermination.CANONICAL
        )

    @property
    def is_canonical_like(self) -> bool:
        """
        Optimistically check if this reference is the canonical version.

        Only returns False if the reference is a determined duplicate. Pending,
        unresolved and not-preloaded duplicate decisions are treated as canonical-like.
        """
        if not self.duplicate_decision:
            return True
        return (
            self.duplicate_decision.duplicate_determination
            != DuplicateDetermination.DUPLICATE
        )

    @property
    def has_duplicates(self) -> bool | None:
        """
        Whether this reference has any duplicate references pointing to it.

        Will return None if duplicate references are not preloaded.
        """
        if self.duplicate_references is None:
            return None
        return bool(self.duplicate_references)

    def is_superset(
        self,
        reference: "Reference",
    ) -> bool:
        """
        Check if this Reference is a superset of the given Reference.

        This compares enhancements, identifiers and visibility, removing
        persistence differences (eg database ids), to verify if the content
        is identical. If the given Reference has *anything* unique, this will
        return False.

        :param reference: The reference to compare against.
        :type reference: Reference
        :return: True if the given Reference is a subset of this Reference, else False.
        :rtype: bool
        """

        def _supersets(
            superset: list[Enhancement] | list[LinkedExternalIdentifier] | None,
            subset: list[Enhancement] | list[LinkedExternalIdentifier] | None,
        ) -> bool:
            """Return True if superset contains all elements of subset."""
            return {obj.hash_data() for obj in (superset or [])} >= {
                obj.hash_data() for obj in (subset or [])
            }

        # Find anything in the reference that is not in self
        return (
            reference.visibility == self.visibility
            and _supersets(self.enhancements, reference.enhancements)
            and _supersets(self.identifiers, reference.identifiers)
        )


class LinkedExternalIdentifier(DomainBaseModel, SQLAttributeMixin):
    """External identifier model with database attributes included."""

    identifier: destiny_sdk.identifiers.ExternalIdentifier = Field(
        description="The identifier itself.", discriminator="identifier_type"
    )
    reference_id: UUID = Field(
        description="The ID of the reference this identifier identifies."
    )
    reference: Reference | None = Field(
        default=None,
        description="The reference this identifier identifies.",
    )

    def hash_data(self) -> int:
        """Contentwise hash of the identifier, excluding relationships."""
        return hash(self.identifier.model_dump_json(exclude_none=True))


class GenericExternalIdentifier(DomainBaseModel):
    """
    Generic external identifier model for all subtypes.

    The identifier is casted to a string for all inheriters.
    """

    identifier: str = Field(
        description="The identifier itself.",
    )
    identifier_type: ExternalIdentifierType | None = Field(
        description="The type of the identifier. If None, identifier is a database id.",
    )
    other_identifier_name: str | None = Field(
        default=None,
        description="The name of the other identifier.",
    )

    @classmethod
    def from_specific(
        cls,
        external_identifier: ExternalIdentifier,
    ) -> Self:
        """Create a generic external identifier from a specific implementation."""
        return cls(
            identifier=str(external_identifier.identifier),
            identifier_type=external_identifier.identifier_type,
            other_identifier_name=external_identifier.other_identifier_name
            if hasattr(external_identifier, "other_identifier_name")
            else None,
        )


class IdentifierLookup(GenericExternalIdentifier):
    """
    Model to search for an external identifier, always in its canonical form.

    A typed identifier must be valid for its declared type.
    """

    @model_validator(mode="after")
    def canonicalize_identifier(self) -> Self:
        """Put a typed identifier in the form its type is stored in."""
        if self.identifier_type is not None:
            specific = ExternalIdentifierAdapter.validate_python(self.model_dump())
            self.identifier = str(specific.identifier)
        return self


class FullTextEnhancement(DomainBaseModel):
    """
    An enhancement for storing a link to the full text and its metadata.

    We separate this from the SDK model as it contains a file pointer, not
    the URL to the file itself.
    """

    enhancement_type: Literal[EnhancementType.FULL_TEXT] = EnhancementType.FULL_TEXT
    blob: BlobStorageFile = Field(
        description="Blob storage pointer to the full text file.",
    )
    byte_size: int | None = Field(
        default=None,
        description=(
            "Size of the file in bytes. "
            "If provided on import, will be used to validate the file size. "
            "Will always be present on enhancements from the repository."
        ),
    )
    sha256_checksum: str | None = Field(
        default=None,
        description=(
            "SHA256 checksum of the file. "
            "If provided on import, will be used to verify the integrity of the file. "
            "Will always be present on enhancements from the repository."
        ),
    )
    mime_type: str = Field(
        default="application/pdf",
        description="The MIME type of the file.",
    )
    version: destiny_sdk.enhancements.DriverVersion | None = Field(
        default=None,
        description=(
            "The version (according to the DRIVER versioning scheme) of this full text."
        ),
    )
    is_oa: bool | None = Field(
        default=None,
        description=(
            "If this full text is Open Access. "
            "May be left as null if this is unknown."
        ),
    )
    license: str | None = Field(
        default=None,
        description="The publishing license for this full text.",
        examples=[
            "apache-2-0",
            "cc-by",
            "cc-by-nc",
            "cc-by-nc-nd",
            "cc-by-nc-sa",
            "cc-by-nd",
            "cc-by-sa",
            "gpl-v2",
            "gpl-v3",
            "isc",
            "mit",
            "other-oa",
            "public-domain",
        ],
    )
    source: str | None = Field(
        default=None,
        description="The source from which this full text was obtained.",
    )
    source_url: HttpUrl | None = Field(
        default=None,
        description="The URL of the source from which this full text was obtained.",
    )
    retrieved_at: datetime.datetime | None = Field(
        default=None,
        description="The timestamp when this full text was retrieved.",
    )

    @property
    def fingerprint(self) -> str:
        """
        The unique fingerprint of this full text enhancement.

        Excludes retrieved_at and blob location.
        """
        return json.dumps(
            self.model_dump(
                mode="json",
                exclude={"retrieved_at", "blob"},
                exclude_none=True,
            ),
            sort_keys=True,
        )


EnhancementContent = Annotated[
    destiny_sdk.enhancements.BibliographicMetadataEnhancement
    | destiny_sdk.enhancements.AbstractContentEnhancement
    | destiny_sdk.enhancements.AnnotationEnhancement
    | destiny_sdk.enhancements.LocationEnhancement
    | destiny_sdk.enhancements.ReferenceAssociationEnhancement
    | destiny_sdk.enhancements.LinkedDataEnhancement
    # Domain defines its own FullTextEnhancement
    | FullTextEnhancement
    | destiny_sdk.enhancements.RawEnhancement
    | destiny_sdk.enhancements.TombstoneEnhancement,
    Field(discriminator="enhancement_type"),
]


class Enhancement(DomainBaseModel, SQLTimestampMixin):
    """Core enhancement model with database attributes included."""

    source: str = Field(
        description="The enhancement source for tracking provenance.",
    )
    visibility: Visibility = Field(
        description="The level of visibility of the enhancement"
    )
    robot_version: str | None = Field(
        default=None,
        description="The version of the robot that generated the content.",
    )
    derived_from: list[UUID] | None = Field(
        default=None,
        description="List of enhancement IDs that this enhancement was derived from.",
    )
    supersedes: UUID | None = Field(
        default=None,
        description="The ID of the enhancement in the same chain that this one "
        "replaces. None for the root of a chain.",
    )
    root_id: UUID | None = Field(
        default=None,
        description="The ID of the root enhancement of this enhancement's "
        "supersession chain. Equal to the enhancement's own ID for a root.",
    )
    content: EnhancementContent = Field(
        discriminator="enhancement_type",
        description="The content of the enhancement.",
    )
    reference_id: UUID = Field(
        description="The ID of the reference this enhancement is associated with."
    )

    reference: Reference | None = Field(
        None,
        description="The reference this enhancement is associated with.",
    )

    @model_validator(mode="after")
    def _default_root_id_for_root(self) -> Self:
        """Set a chain root's root_id to its own id."""
        if self.root_id is None and self.supersedes is None:
            self.root_id = self.id
        return self

    def hash_data(self) -> int:
        """
        Contentwise hash of the enhancement.

        Excludes relationships and timestamps.
        """
        if hasattr(self.content, "fingerprint"):
            content_fingerprint = self.content.fingerprint
        else:
            content_fingerprint = json.dumps(
                self.content.model_dump(mode="json", exclude_none=True), sort_keys=True
            )

        json_repr = self.model_dump(
            mode="json",
            include={"source", "visibility", "robot_version", "derived_from"},
            exclude_none=True,
        ) | {"content": content_fingerprint}
        return hash(json.dumps(json_repr, sort_keys=True))


class EnhancementRequest(DomainBaseModel, ProjectedBaseModel, SQLAttributeMixin):
    """Request to add enhancements to a list of references."""

    reference_ids: list[UUID] = Field(
        description="The IDs of the references these enhancements are associated with."
    )
    robot_id: UUID = Field(description="The robot to request the enhancement from.")
    request_status: EnhancementRequestStatus = Field(
        default=EnhancementRequestStatus.RECEIVED,
        description="The status of the request to create an enhancement.",
    )
    source: str | None = Field(
        default=None,
        description="The source of the batch enhancement request.",
    )
    search: "SearchQuery | None" = Field(
        default=None,
        description=(
            "The search this request was created from, if any. Mutually exclusive "
            "with an explicit `reference_ids` list."
        ),
    )
    search_status: EnhancementRequestSearchStatus | None = Field(
        default=None,
        description=(
            "Progress of scanning the search and requesting enhancements; "
            "None for id-list requests."
        ),
    )
    n_matched: int | None = Field(
        default=None,
        description="References matched by `search`, known once the search starts.",
    )
    enhancement_parameters: dict | None = Field(
        default=None,
        description="Additional optional parameters to pass through to the robot.",
    )
    error: str | None = Field(
        default=None,
        description="""
Procedural error affecting all references encountered during the enhancement process.
Errors for individual references are provided <TBC>.
""",
    )
    reference_data_file: BlobStorageFile | None = Field(
        default=None,
        description="The file containing the reference data for the robot.",
    )
    result_file: BlobStorageFile | None = Field(
        default=None,
        description="The file containing the result data from the robot.",
    )
    validation_result_file: BlobStorageFile | None = Field(
        default=None,
        description="The file containing the validation result data from the robot.",
    )
    pending_enhancements: list["PendingEnhancement"] | None = Field(
        default=None,
        description="List of pending enhancements for the request.",
    )

    @property
    def n_references(self) -> int:
        """The number of references in the request."""
        return len(self.reference_ids)

    @model_validator(mode="after")
    def _validate_search_xor_reference_ids(self) -> Self:
        """Require a request to be search-based or an explicit id list, never both."""
        if self.search is not None:
            if self.reference_ids:
                msg = "A search-based enhancement request cannot list reference_ids."
                raise ValueError(msg)
        elif self.search_status is not None or self.n_matched is not None:
            msg = "search_status and n_matched require a search."
            raise ValueError(msg)
        return self


class Export(DomainBaseModel, SQLAttributeMixin):
    """A queued job that produces a downloadable file of references."""

    export_format: ExportFormat = Field(
        default=ExportFormat.JSONL,
        description="The serialization format of the produced file.",
    )
    result_file: BlobStorageFile | None = Field(
        default=None,
        description="The file produced by the job, once completed.",
    )
    n_references: int | None = Field(
        default=None,
        description="The number of references requested for export.",
    )
    error: str | None = Field(
        default=None,
        description="Error message, if the job failed.",
    )


class ReferenceExport(Export):
    """A queued job that produces a file of an explicit list of references."""

    status: ExportStatus = Field(
        default=ExportStatus.PENDING,
        description="The current status of the export job.",
    )
    reference_ids: list[UUID] | None = Field(
        default=None,
        description="The references to export.",
    )
    search_export_id: UUID | None = Field(
        default=None,
        description="The search export this is a chunk of, if any.",
    )
    chunk_index: int | None = Field(
        default=None,
        description="The position of this chunk within its search export.",
    )


class SearchExport(Export):
    """A queued job that produces a file of references matching a search."""

    query: "SearchQuery" = Field(
        description="The search specification this export resolves.",
    )
    sort: list[str] | None = Field(
        default=None,
        description="Sort fields, in the same form `/references/search/` accepts.",
    )
    chunks: list[ReferenceExport] | None = Field(
        default=None,
        description="The chunks of this export, in order.",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> ExportStatus:
        """The status of the export, derived from its chunks."""
        if self.error is not None:
            return ExportStatus.FAILED
        if self.chunks is None:
            msg = "Search export chunks must be preloaded to derive status."
            raise ValueError(msg)
        chunk_statuses = {chunk.status for chunk in self.chunks}
        if ExportStatus.FAILED in chunk_statuses:
            return ExportStatus.FAILED
        if not chunk_statuses:
            return ExportStatus.PENDING
        if chunk_statuses & {ExportStatus.PENDING, ExportStatus.RUNNING}:
            return ExportStatus.RUNNING
        return ExportStatus.COMPLETED

    @field_serializer("error")
    def _serialize_error(self, error: str | None) -> str | None:
        if error is None and any(
            chunk.status == ExportStatus.FAILED for chunk in self.chunks or []
        ):
            return "One or more chunks failed; see chunks for details."
        return error


class RobotResultValidationEntry(DomainBaseModel):
    """A single entry in the validation result file for a enhancement request."""

    reference_id: UUID | None = Field(
        default=None,
        description=(
            "The ID of the reference which was enhanced. "
            "If this is empty, the EnhancementResultEntry could not be parsed."
        ),
    )
    error: str | None = Field(
        default=None,
        description=(
            "Error encountered during the enhancement process for this reference. "
            "If this is empty, the enhancement was successfully created."
        ),
    )


class RobotAutomation(DomainBaseModel, SQLAttributeMixin):
    """
    Automation model for a robot.

    This is used as a source of truth for an Elasticsearch index that percolates
    references or enhancements against the queries. If a query matches, a request
    is sent to the specified robot to perform the enhancement.
    """

    robot_id: UUID = Field(
        description="The ID of the robot that will be used to enhance the reference."
    )
    query: dict[str, Any] = Field(
        description="The query that will be used to match references against."
    )


class RobotAutomationPercolationResult(BaseModel):
    """Result of a percolation query against RobotAutomations."""

    robot_id: UUID
    reference_ids: set[UUID]


class CandidateCanonicalSearchFields(ProjectedBaseModel):
    """
    Fields used for candidate canonical selection.

    The retrieval policy is interpreted by
    :func:`app.domain.references.services.deduplication_service.build_candidate_canonical_search_query`.
    """

    publication_year: int | None = Field(
        default=None,
        description="The publication year of the reference.",
    )
    authors: list[str] = Field(
        default_factory=list, description="The authors of the reference."
    )
    title: str | None = Field(
        default=None,
        description="The title of the reference.",
    )

    @property
    def is_searchable(self) -> bool:
        """Whether the projection has the fields required to search for candidates."""
        return all((self.publication_year, self.authors, self.title))


class YearDecayConfig(BaseModel):
    """Immutable, versioned publication-year decay parameters (no query origin)."""

    model_config = ConfigDict(frozen=True)

    offset: int = Field(default=1, ge=0)
    scale: int = Field(default=9, gt=0)
    decay: float = Field(default=0.5, gt=0, lt=1)
    weight: float = Field(default=0.10, ge=0)


class YearDecay(YearDecayConfig):
    """Resolved decay spec carried on a candidate query; origin is required."""

    origin: int

    @property
    def max_boost(self) -> float:
        """Cap on the summed function score; stays pinned to the bonus weight."""
        return 1.0 + self.weight


class CandidateCanonicalSearchQuery(BaseModel):
    """Service-owned candidate query specification for Elasticsearch translation."""

    model_config = ConfigDict(frozen=True)

    title: str
    title_fuzziness: str
    title_boost: float
    title_operator: Literal["or"]
    title_minimum_should_match: str
    author_terms: tuple[str, ...]
    author_tie_breaker: float
    publication_year_range: tuple[int, int] | None
    publication_year_decay: YearDecay | None = None
    duplicate_determination: DuplicateDetermination
    excluded_reference_id: UUID | None


class ReferenceSearchFields(ProjectedBaseModel):
    """
    Projection representing fields used for searching references.

    This model is a projection of
    :class:`app.domain.references.models.models.Reference`.

    This is injected into the root of Elasticsearch Reference documents for easy
    searching.
    """

    abstract: str | None = Field(
        default=None, description="The abstract of the reference."
    )

    authors: list[str] = Field(
        default_factory=list, description="The authors of the reference."
    )

    publication_date: datetime.date | None = Field(
        default=None,
        description="The publication date of the reference.",
    )

    publication_year: int | None = Field(
        default=None,
        description="The publication year of the reference.",
    )

    title: str | None = Field(
        default=None,
        description="The title of the reference.",
    )

    annotations: list[str] = Field(
        default_factory=list,
        description=(
            "List of true annotations on the reference."
            "Each annotation is in the format `<scheme>/<label>`."
        ),
    )

    evaluated_schemes: list[str] = Field(
        default_factory=list,
        description=(
            "List of annotation schemes that have been evaluated on the reference."
        ),
    )

    destiny_inclusion_score: float | None = Field(
        default=None,
        description=(
            "The inclusion score on the destiny domain inclusion annotation, "
            "if evaluated."
        ),
    )

    linked_data_contents: list[destiny_sdk.enhancements.LinkedDataEnhancement] = Field(
        default_factory=list,
        exclude=True,
        description=(
            "The content of every LINKED_DATA enhancement on the reference, before "
            "projection into searchable concepts and labels."
        ),
    )

    def to_canonical_candidate_search_fields(self) -> CandidateCanonicalSearchFields:
        """Return fields needed for candidate canonical selection."""
        return CandidateCanonicalSearchFields(
            publication_year=self.publication_year,
            authors=self.authors,
            title=self.title,
        )

    @classmethod
    def _normalise_string(cls, value: str) -> str:
        """Normalise string fields by stripping whitespace."""
        return value.strip()

    @field_validator("abstract", "title", mode="after")
    @classmethod
    def normalise_string_validator(cls, value: str | None) -> str | None:
        """Normalise string fields by stripping whitespace."""
        if not value:
            return value
        return cls._normalise_string(value)

    @field_validator(
        "authors",
        "annotations",
        "evaluated_schemes",
        mode="after",
    )
    @classmethod
    def normalise_string_list_validator(cls, value: list[str]) -> list[str]:
        """Normalise string list fields by stripping whitespace."""
        return [cls._normalise_string(v) for v in value if v]


class RobotAutomationRuleFields(ReferenceSearchFields):
    """Search fields of a reference, extended with those only automation rules use."""

    enhancement_types: list[EnhancementType] = Field(
        default_factory=list,
        description="The enhancement types present on the reference, except raw.",
    )

    identifier_types: list[ExternalIdentifierType] = Field(
        default_factory=list,
        description="The identifier types present on the reference.",
    )

    linked_data_vocabularies: list[str] = Field(
        default_factory=list,
        description="The vocabulary URIs of the reference's linked data enhancements.",
    )


class RetrievalPolicyName(StrEnum):
    """
    Named, versioned candidate-retrieval policies for the Candidate Selection API.

    Each value fixes a full retrieval regime (query shape, year strategy,
    identifier union) under a stable name so recall@K stays comparable across
    runs. A name's semantics never change; a new regime gets a new name.
    """

    CURRENT_FUZZY_V1 = "current_fuzzy_v1"
    """Control: fuzzy title/author match with a hard +/-1 publication-year
    window; requires publication year as input. Mirrors the baseline gate."""
    NO_YEAR_FILTER_V1 = "no_year_filter_v1"
    """Drops the year filter from the query, but still requires publication year
    as input."""
    NO_YEAR_FILTER_YEAR_OPTIONAL_V1 = "no_year_filter_year_optional_v1"
    """Drops the year filter and makes publication year optional as input."""
    SOFT_YEAR_DECAY_V1 = "soft_year_decay_v1"
    """Bounded soft year decay: no hard year filter; a native Elasticsearch
    exponential proximity bonus adds at most 10% to the title/author score.
    Requires publication year as input."""
    SOFT_YEAR_DECAY_YEAR_OPTIONAL_V1 = "soft_year_decay_year_optional_v1"
    """soft_year_decay_v1 but publication year is optional as input; yearless
    records search on title/authors with no decay bonus."""
    SOFT_YEAR_DECAY_NONFUZZY_PROBE_V1 = "soft_year_decay_nonfuzzy_probe_v1"
    """Evaluation-only probe: soft_year_decay_v1 with zero edit-distance title
    matching. Used to measure the recall and latency impact of disabling fuzzy
    title matching for this query shape. Not for production nomination."""
    CANDIDATE_SELECTION_V1 = "candidate_selection_v1"
    """First production policy: soft year decay and non-fuzzy title matching;
    requires publication year and unions exact identifier candidates."""
    CANDIDATE_SELECTION_V2 = "candidate_selection_v2"
    """candidate_selection_v1 with a bounded title clause: every word must match
    for titles of up to two words, 75% up to five, 50% beyond; English stopwords
    and repeated words are dropped from the query text so they cannot satisfy the
    threshold on their own."""


class CandidateIdentifier(GenericExternalIdentifier):
    """
    An external identifier used as candidate-search input and match provenance.

    Narrows :class:`GenericExternalIdentifier` to require an explicit type;
    candidate search does not accept database-id (untyped) lookups.
    """

    identifier_type: ExternalIdentifierType = Field(
        description="The type of the identifier, e.g. doi, pm_id, open_alex."
    )


class CandidateSelectionInput(BaseModel):
    """
    The reference to find candidates for.

    Provide exactly one of a stored ``reference_id`` (projected into search
    fields server-side) or an inline set of candidate-search fields.
    """

    reference_id: UUID | None = Field(
        default=None,
        description="A stored reference to hydrate and project into search fields.",
    )
    title: str | None = Field(default=None, description="The title to search on.")
    authors: list[str] = Field(
        default_factory=list, description="The authors to search on."
    )
    publication_year: int | None = Field(
        default=None, description="The publication year to search on."
    )
    identifiers: list[CandidateIdentifier] = Field(
        default_factory=list,
        description="Identifiers to union with the Elasticsearch candidates.",
    )
    excluded_reference_id: UUID | None = Field(
        default=None,
        description="Reference ID to exclude from inline candidate selection.",
    )

    @model_validator(mode="after")
    def validate_exactly_one_input_mode(self) -> Self:
        """Require exactly one of reference_id or inline candidate-search fields."""
        if self.reference_id is not None and self.excluded_reference_id is not None:
            msg = (
                "excluded_reference_id applies to inline input; the reference_id "
                "mode already excludes its own reference."
            )
            raise ValueError(msg)
        has_reference_id = self.reference_id is not None
        has_inline = bool(
            self.title or self.authors or self.publication_year or self.identifiers
        )
        if has_reference_id == has_inline:
            msg = (
                "Provide exactly one of reference_id or inline candidate-search "
                "fields, not both or neither."
            )
            raise ValueError(msg)
        return self


class CandidateSelectionRequest(BaseModel):
    """A request for candidate canonical references, for dedup evaluation."""

    model_config = ConfigDict(extra="forbid")

    input: CandidateSelectionInput = Field(
        description="The reference to find candidates for."
    )
    retrieval_policy: RetrievalPolicyName | None = Field(
        default=None,
        description=(
            "Named, server-side retrieval policy fixing the full candidate regime "
            "(query shape, year strategy, identifier union). Defaults to the "
            "server's configured candidate-selection policy."
        ),
    )
    k: int | None = Field(
        default=None,
        ge=1,
        le=1000,
        description=(
            "Number of candidates to retrieve. Defaults to the configured value."
        ),
    )
    hydrate: bool = Field(
        default=True,
        description="Include hydrated bibliographic fields on each candidate.",
    )
    track_total_hits: bool = Field(
        default=True,
        description=(
            "Exact total-hit count (true, past the ES 10k cap) or the Elasticsearch "
            "default lower bound (false, as on the nomination path)."
        ),
    )


class CandidateElasticsearchRoute(BaseModel):
    """Provenance for a candidate surfaced by the Elasticsearch query."""

    type: Literal["elasticsearch"] = "elasticsearch"
    policy: str = Field(description="The retrieval policy that surfaced the candidate.")
    rank: int = Field(description="Rank within the Elasticsearch results (1-based).")
    score: float = Field(description="The Elasticsearch relevance score.")


class CandidateIdentifierRoute(BaseModel):
    """Provenance for a candidate surfaced by an exact identifier match."""

    type: Literal["identifier"] = "identifier"
    matched_identifiers: list[CandidateIdentifier] = Field(
        description="The input identifiers that matched this candidate."
    )


CandidateRoute = Annotated[
    CandidateElasticsearchRoute | CandidateIdentifierRoute,
    Field(discriminator="type"),
]


class CandidateReference(ProjectedBaseModel):
    """Hydrated bibliographic fields of a candidate reference."""

    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    publication_year: int | None = None
    identifiers: list[CandidateIdentifier] = Field(default_factory=list)


class Candidate(BaseModel):
    """A candidate canonical reference with route provenance."""

    reference_id: UUID
    rank: int = Field(description="Overall rank across all routes (1-based).")
    routes: list[CandidateRoute] = Field(
        description="How this candidate was surfaced (ES and/or identifier)."
    )
    reference: CandidateReference | None = Field(
        default=None,
        description="Hydrated bibliographic fields; omitted when hydrate is false.",
    )


class InputSearchability(BaseModel):
    """Whether the input meets the Elasticsearch bibliographic searchability gate."""

    searchable: bool = Field(
        description=(
            "Whether the input meets the Elasticsearch searchability gate (title, "
            "authors, and publication year unless the selected retrieval policy "
            "makes it optional). Exact identifier matching runs regardless, so "
            "candidates may be present even when this is false."
        )
    )
    reason: str = Field(description="Explanation of the searchability decision.")


class CandidateSelectionDiagnostics(BaseModel):
    """Retrieval diagnostics for evaluation."""

    es_took_ms: int | None = None
    es_total_hits: int | None = None
    es_returned: int = 0
    identifier_returned: int = 0
    candidate_count: int = 0
    truncated: bool = False
    kth_es_score: float | None = None
    lowest_es_score: float | None = None


class CandidateSelectionResult(BaseModel):
    """Ranked candidates and diagnostics for a candidate-selection request."""

    retrieval_policy: RetrievalPolicyName
    k_requested: int
    input_searchability: InputSearchability
    diagnostics: CandidateSelectionDiagnostics
    candidates: list[Candidate] = Field(default_factory=list)


class DeduplicationFieldStatus(StrEnum):
    """
    Whether one field could be compared across a reference pair, and if not, why.

    Deliberately says nothing about the comparison's outcome. Comparators are fuzzy,
    so any match/mismatch verdict here would either restate the score or bake a
    threshold into evidence. The score and the normalised values carry that.
    """

    COMPARED = auto()
    """Both values were present, so the comparator ran and returned a score."""
    MISSING_INCOMING = auto()
    """Only the incoming value is missing."""
    MISSING_CANDIDATE = auto()
    """Only the candidate value is missing."""
    MISSING_BOTH = auto()
    """Both values are missing."""


class DeduplicationFieldComparison(BaseModel):
    """Compared values, availability and score for one Deduper field."""

    incoming_value: JsonValue | None = None
    candidate_value: JsonValue | None = None
    # The form the scorer compared, which is what explains the score: raw values
    # can differ while their normalised forms match.
    normalised_incoming_value: str | None = None
    normalised_candidate_value: str | None = None
    status: DeduplicationFieldStatus
    score: float | None = None


class DeduplicationPairResult(BaseModel):
    """Structured evidence returned by a Deduper adapter for one pair."""

    probability: float | None = Field(default=None, ge=0, le=1)
    field_comparisons: dict[str, DeduplicationFieldComparison] = Field(
        default_factory=dict
    )
    early_stop_reason: str | None = None
    doi_mismatch_adjusted: bool = False
    suggested_label: str | None = None
    unscorable_reason: str | None = None

    @model_validator(mode="after")
    def validate_scoring_state(self) -> Self:
        """Require either a probability or an unscorable reason."""
        if (self.probability is None) == (self.unscorable_reason is None):
            msg = "Exactly one of probability or unscorable_reason is required"
            raise ValueError(msg)
        return self


class DeduperMetadata(BaseModel):
    """Identity and effective configuration of one loaded Deduper."""

    package_version: str
    configuration_hash: str
    threshold: float = Field(ge=0, le=1)
    effective_configuration: dict[str, JsonValue] = Field(default_factory=dict)


class PairCheck(StrEnum):
    """A rule that vetoes a pair the Deduper scored at or above its threshold."""

    TITLES_DIFFER = auto()
    """
    The titles differ once case, encoding, markup, punctuation and spacing are
    ignored.
    """
    AUTHORS_DISAGREE = auto()
    """
    No author on one side matches one on the other and every pair could be
    compared, or a side has no authors.
    """
    SHORT_TITLE_DOIS_DIFFER = auto()
    """Either title has four words or fewer under two DOIs, as generic titles do."""


class ScoredDeduplicationCandidate(BaseModel):
    """One retrieved candidate and the Deduper evidence for its pair."""

    candidate: Candidate
    pair_result: DeduplicationPairResult
    clears_threshold: bool | None
    failed_pair_checks: list[PairCheck] = Field(default_factory=list)


class DeduplicationAssessmentOutcome(StrEnum):
    """Reference-level proposal produced from all threshold-clearing pairs."""

    PROPOSE_CANONICAL = auto()
    """Every pair scored below threshold and the input was searchable."""
    PROPOSE_DUPLICATE = auto()
    """Every pair was scored and exactly one candidate cleared the threshold."""
    NO_PROPOSAL = auto()
    """The input was unsearchable, scoring was incomplete, or matches conflicted."""


class DeduplicationAssessment(BaseModel):
    """Read-only candidate retrieval and pair-scoring result for one reference."""

    incoming_reference_id: UUID
    candidate_selection: CandidateSelectionResult
    deduper: DeduperMetadata
    scored_candidates: list[ScoredDeduplicationCandidate] = Field(default_factory=list)
    outcome: DeduplicationAssessmentOutcome
    proposed_duplicate_of_id: UUID | None = None
    threshold_clearing_candidate_ids: list[UUID] = Field(default_factory=list)
    unscorable_candidate_ids: list[UUID] = Field(default_factory=list)

    def best_scores(self) -> tuple[float | None, float | None]:
        """Return the best score and the best score that did not win."""
        probabilities = [
            scored.pair_result.probability
            for scored in self.scored_candidates
            if scored.pair_result.probability is not None
        ]
        # With no proposal every score is non-winning, so this collapses to the top
        # score and one field carries the margin in both cases.
        non_winning = [
            scored.pair_result.probability
            for scored in self.scored_candidates
            if scored.pair_result.probability is not None
            and scored.candidate.reference_id != self.proposed_duplicate_of_id
        ]
        return max(probabilities, default=None), max(non_winning, default=None)


# The enhancement types the Deduper compares. Abstracts are excluded because its
# scoring weights are configured without them, so sending one is wasted payload.
SCORED_ENHANCEMENT_TYPES = (EnhancementType.BIBLIOGRAPHIC,)


class DeduplicationPaper(ProjectedBaseModel):
    """
    The record shape the Deduper scores, built here rather than by the toolkit.

    Fields sharing a name with the toolkit's ``Paper`` keep its type, and ``venue`` is
    its ``journal``; ``Paper`` ignores the rest.
    """

    doi: destiny_sdk.identifiers.DOIIdentifier | None = None
    openalex_id: destiny_sdk.identifiers.OpenAlexIdentifier | None = None
    pubmed_id: destiny_sdk.identifiers.PubMedIdentifier | None = None
    title: str | None = None
    authors: list[destiny_sdk.enhancements.Authorship] | None = None
    year: int | None = None
    venue: str | None = Field(
        default=None,
        description="The venue's name, which may be a repository rather than a "
        "journal.",
    )
    venue_type: destiny_sdk.enhancements.PublicationVenueType | None = Field(
        default=None,
        description="What kind of venue `venue` names, so a repository can be told "
        "apart.",
    )
    issn: str | None = Field(default=None, description="The venue's linking ISSN.")
    publisher: str | None = None
    pages: str | None = None
    volume: str | None = None
    issue: str | None = None

    @model_validator(mode="after")
    def validate_not_empty(self) -> Self:
        """Reject an empty paper, which is the toolkit's own rejection too."""
        if all(value is None for value in self.model_dump().values()):
            msg = "A deduplication paper needs at least one populated field"
            raise ValueError(msg)
        return self


class AssessmentCandidateSummary(BaseModel):
    """
    One candidate as persisted on an assessment record.

    Deliberately narrower than :class:`ScoredDeduplicationCandidate`: compared values
    and per-field scores stay in the blob payload, which is where the evidence lives.
    """

    reference_id: UUID
    rank: int
    routes: list[CandidateRoute]
    probability: float | None = None
    clears_threshold: bool | None = None
    unscorable_reason: str | None = None
    early_stop_reason: str | None = None
    doi_mismatch_adjusted: bool = False
    suggested_label: str | None = None
    failed_pair_checks: list[PairCheck] = Field(default_factory=list)
    field_availability: dict[str, DeduplicationFieldStatus] = Field(
        default_factory=dict,
        description="Fields that could not be compared, and which side was absent. "
        "Compared fields are omitted.",
    )

    @field_validator("field_availability")
    @classmethod
    def validate_field_availability(
        cls, field_availability: dict[str, DeduplicationFieldStatus]
    ) -> dict[str, DeduplicationFieldStatus]:
        """Reject compared fields, which belong in the payload."""
        if DeduplicationFieldStatus.COMPARED in field_availability.values():
            msg = "Field availability cannot contain COMPARED fields"
            raise ValueError(msg)
        return field_availability

    @classmethod
    def from_scored_candidate(cls, scored: ScoredDeduplicationCandidate) -> Self:
        """Reduce a scored candidate to what the record persists."""
        return cls(
            reference_id=scored.candidate.reference_id,
            rank=scored.candidate.rank,
            routes=scored.candidate.routes,
            probability=scored.pair_result.probability,
            clears_threshold=scored.clears_threshold,
            unscorable_reason=scored.pair_result.unscorable_reason,
            early_stop_reason=scored.pair_result.early_stop_reason,
            doi_mismatch_adjusted=scored.pair_result.doi_mismatch_adjusted,
            suggested_label=scored.pair_result.suggested_label,
            failed_pair_checks=scored.failed_pair_checks,
            field_availability={
                field: comparison.status
                for field, comparison in scored.pair_result.field_comparisons.items()
                if comparison.status != DeduplicationFieldStatus.COMPARED
            },
        )


class DeduplicationAssessmentPurpose(StrEnum):
    """Why an assessment was run, fixed when it is recorded."""

    DEDUPLICATION = auto()
    """Normal path; the record may later be applied as a duplicate decision."""
    PERFORMANCE_SHADOW = auto()
    """Measurement only; never applied, because applying needs a fresh assessment."""


class AssessmentPayloadState(StrEnum):
    """Whether the full evidence payload for an assessment was stored."""

    NOT_RETAINED = auto()
    """Nothing came near the threshold and every candidate scored, so none was kept."""
    STORED = auto()
    """The payload was written and its location is on the record."""
    FAILED = auto()
    """The payload was worth keeping but could not be written."""


class DeduplicationAssessmentRecord(DomainBaseModel, SQLAttributeMixin):
    """Durable summary of one assessment, whether or not it becomes a decision."""

    idempotency_key: UUID = Field(
        description="The delivery this record was written for. Identifies the "
        "attempt, not the reference, so a redelivery resolves to the same record.",
    )
    incoming_reference_id: UUID = Field(
        description="The assessed reference. Not a foreign key: supplied records "
        "under evaluation need not be held.",
    )
    purpose: DeduplicationAssessmentPurpose
    policy_generation: str = Field(
        description="The acting-policy generation this assessment was run under. "
        "The cohort assessments are grouped and listed by, not an execution identity.",
    )
    retrieval_policy: RetrievalPolicyName
    k: int = Field(description="The configured candidate count requested.")
    candidate_count: int = Field(description="Candidates actually returned.")
    es_route_ran: bool
    input_searchability_reason: str | None = Field(
        default=None,
        description="Why the input did or did not meet the searchability gate, so the "
        "record explains its own retrieval without it being run again.",
    )
    deduper_version: str
    deduper_config_hash: str
    threshold: float = Field(ge=0, le=1)
    outcome: DeduplicationAssessmentOutcome
    proposed_duplicate_of_id: UUID | None = None
    best_score: float | None = Field(
        default=None, description="Highest probability across all scored pairs."
    )
    best_non_winning_score: float | None = Field(
        default=None,
        description="Runner-up behind a proposal, or the top score where none cleared.",
    )
    scored_candidates: list[AssessmentCandidateSummary] = Field(default_factory=list)
    payload_state: AssessmentPayloadState
    payload_blob_url: str | None = None
    payload_reason: str | None = Field(
        default=None, description="Why the payload is absent when it was wanted."
    )
    payload_sampled: bool = Field(
        default=False,
        description="Whether this record is in the evidence sample. Independent of "
        "whether the payload was kept, so the sampled set stays uniform.",
    )
    payload_bytes: int | None = Field(
        default=None,
        ge=0,
        description="Size of the stored payload, so retention can be narrowed on "
        "measured cost rather than estimate.",
    )


class LinkedDataProjection(ProjectedBaseModel):
    """Result of projecting a LinkedDataEnhancement into flat searchable fields."""

    concepts: set[str] = Field(default_factory=set)
    labels: set[str] = Field(default_factory=set)
    evaluated_properties: set[str] = Field(default_factory=set)
    countries: set[str] = Field(default_factory=set)
    country_wb_regions: set[str] = Field(default_factory=set)
    country_wb_income_groups: set[str] = Field(default_factory=set)

    @classmethod
    def union(cls, projections: Iterable[Self]) -> Self:
        """Combine projections by taking the union of each field."""
        merged = cls()
        for projection in projections:
            merged.concepts |= projection.concepts
            merged.labels |= projection.labels
            merged.evaluated_properties |= projection.evaluated_properties
            merged.countries |= projection.countries
            merged.country_wb_regions |= projection.country_wb_regions
            merged.country_wb_income_groups |= projection.country_wb_income_groups
        return merged


class ReferenceSearchProjection(SQLAttributeMixin):
    """
    Pre-computed projection of a Reference for ES indexing.

    Contains only the fields that ES indexes, constructed by the synchronizer
    from a Reference and its projections. Inherits SQLAttributeMixin for the
    id field and to satisfy the GenericDomainModelType bound required by the
    ES persistence layer.
    """

    visibility: Visibility = Field(
        description="The level of visibility of the reference.",
    )
    duplicate_determination: DuplicateDetermination | None = Field(
        default=None,
        description="The duplicate determination, if any.",
    )
    search_fields: ReferenceSearchFields = Field(
        description="Pre-computed search fields for Elasticsearch indexing.",
    )
    linked_data_projection: LinkedDataProjection | None = Field(
        default=None,
        description="Pre-computed linked data projection, if any.",
    )


class ReferenceDuplicateDeterminationResult(BaseModel):
    """Model representing the result of a duplicate determination."""

    duplicate_determination: Literal[
        DuplicateDetermination.CANONICAL,
        DuplicateDetermination.DUPLICATE,
        DuplicateDetermination.UNRESOLVED,
        DuplicateDetermination.UNSEARCHABLE,
    ]
    canonical_reference_id: UUID | None = Field(
        default=None,
        description="The ID of the determined canonical reference.",
    )
    detail: str | None = Field(
        default=None,
        description="Optional detail about the determination process, particularly"
        " where the determination is UNRESOLVED or UNSEARCHABLE.",
    )

    @model_validator(mode="after")
    def check_canonical_reference_id_populated_iff_duplicate(self) -> Self:
        """Assert that canonical must exist if and only if decision is duplicate."""
        if (self.canonical_reference_id is not None) != (
            self.duplicate_determination == DuplicateDetermination.DUPLICATE
        ):
            msg = (
                "canonical_reference_id must be populated if and only if "
                "duplicate_determination is DUPLICATE"
            )
            raise ValueError(msg)

        return self


class ReferenceDuplicateDecision(DomainBaseModel, SQLAttributeMixin):
    """Model representing a decision on whether a reference is a duplicate."""

    reference_id: UUID = Field(description="The ID of the reference being evaluated.")
    decision_authority: DuplicateDecisionAuthority = Field(
        default=DuplicateDecisionAuthority.UNCLASSIFIED,
        description="Whether a person or the system made the decision.",
    )
    decision_trigger: DuplicateDecisionTrigger = Field(
        default=DuplicateDecisionTrigger.UNCLASSIFIED,
        description="The event that caused the decision.",
    )
    enhancement_id: UUID | None = Field(
        default=None,
        description=(
            "The ID of the enhancement that triggered this duplicate decision, if any."
        ),
    )
    active_decision: bool = Field(
        default=False,
        description="Whether this is the active decision for the reference.",
    )
    candidate_canonical_ids: list[UUID] = Field(
        default_factory=list,
        description="A list of candidate canonical IDs for the reference.",
    )
    duplicate_determination: DuplicateDetermination = Field(
        default=DuplicateDetermination.PENDING,
        description="The duplicate status of the reference.",
    )
    canonical_reference_id: UUID | None = Field(
        default=None,
        description="The ID of the canonical reference this reference duplicates.",
    )
    detail: str | None = Field(
        default=None,
        description="Optional additional detail about the decision.",
    )

    @model_validator(mode="after")
    def check_provenance_is_classified_together(self) -> Self:
        """Require authority and trigger to be classified together."""
        authority_unclassified = (
            self.decision_authority == DuplicateDecisionAuthority.UNCLASSIFIED
        )
        trigger_unclassified = (
            self.decision_trigger == DuplicateDecisionTrigger.UNCLASSIFIED
        )
        if authority_unclassified != trigger_unclassified:
            msg = "decision_authority and decision_trigger must be classified together"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def check_canonical_reference_id_populated_iff_duplicate(self) -> Self:
        """Assert that canonical must exist if and only if decision is duplicate."""
        if self.duplicate_determination == DuplicateDetermination.DECOUPLED:
            # Allow ambiguous state for decoupled decisions as they are complex,
            # requiring human intervention.
            return self
        if (self.canonical_reference_id is not None) != (
            self.duplicate_determination
            in (
                DuplicateDetermination.DUPLICATE,
                DuplicateDetermination.EXACT_DUPLICATE,
            )
        ):
            msg = (
                "canonical_reference_id must be populated if and only if "
                "duplicate_determination is DUPLICATE, EXACT_DUPLICATE"
                " or DECOUPLED"
            )
            raise ValueError(msg)

        return self

    @model_validator(mode="after")
    def check_active_decision_is_terminal(self) -> Self:
        """Assert that active decisions are only set for terminal states."""
        if (
            self.active_decision
            and self.duplicate_determination
            not in DuplicateDetermination.get_terminal_states()
        ):
            msg = (
                "Decision can only be active if terminal: "
                f"{self.duplicate_determination}"
            )
            raise ValueError(msg)

        return self


class ReferenceWithChangeset(Reference):
    """Reference model with a changeset included."""

    changeset: Reference = Field(
        description=(
            "The changeset that was applied to the reference. This is purely additive."
        )
    )


class PendingEnhancementStatus(StateMachineMixin, StrEnum):
    """
    The status of a pending enhancement.

    **Allowed values**:
    - `pending`: Enhancement is waiting to be processed.
    - `processing`: Enhancement is currently being processed.
    - `importing`: Enhancement is currently being imported.
    - `indexing`: Enhancement is currently being indexed.
    - `indexing_failed`: Enhancement indexing has failed.
    - `discarded`: Enhancement has been discarded as an exact duplicate.
    - `completed`: Enhancement has been processed successfully.
    - `failed`: Enhancement processing has failed.
    - `expired`: Enhancement lease has expired during processing.
    """

    PENDING = auto()
    PROCESSING = auto()
    IMPORTING = auto()
    INDEXING = auto()
    INDEXING_FAILED = auto()
    DISCARDED = auto()
    COMPLETED = auto()
    FAILED = auto()
    EXPIRED = auto()

    @classmethod
    def transitions(
        cls,
    ) -> dict["PendingEnhancementStatus", set["PendingEnhancementStatus"]]:
        """
        Define the allowed state transitions for pending enhancements.

        Returns a mapping of current status to set of allowed next statuses.
        Empty set means the status is terminal (no transitions allowed).

        .. mermaid::

            stateDiagram-v2
                PENDING --> PROCESSING
                PROCESSING --> IMPORTING
                PROCESSING --> EXPIRED
                PROCESSING --> FAILED
                IMPORTING --> INDEXING
                IMPORTING --> DISCARDED
                IMPORTING --> FAILED
                INDEXING --> COMPLETED
                INDEXING --> INDEXING_FAILED
        """
        return {
            cls.PENDING: {cls.PROCESSING},
            cls.PROCESSING: {cls.IMPORTING, cls.EXPIRED, cls.FAILED},
            cls.IMPORTING: {cls.INDEXING, cls.DISCARDED, cls.FAILED},
            cls.INDEXING: {cls.COMPLETED, cls.INDEXING_FAILED},
            cls.EXPIRED: set(),
            cls.DISCARDED: set(),
            cls.FAILED: set(),
            cls.COMPLETED: set(),
            cls.INDEXING_FAILED: set(),
        }


class PendingEnhancement(DomainBaseModel, SQLAttributeMixin):
    """A pending enhancement."""

    reference_id: UUID = Field(
        ...,
        description="The ID of the reference to be enhanced.",
    )
    robot_id: UUID = Field(
        ...,
        description="The ID of the robot that will perform the enhancement.",
    )
    enhancement_request_id: UUID | None = Field(
        default=None,
        description=(
            "The ID of the batch enhancement request that this pending enhancement"
            " belongs to."
        ),
    )
    robot_enhancement_batch_id: UUID | None = Field(
        default=None,
        description=(
            "The ID of the robot enhancement batch that this pending enhancement"
            " belongs to."
        ),
    )
    status: PendingEnhancementStatus = Field(
        default=PendingEnhancementStatus.PENDING,
        description="The status of the pending enhancement.",
    )
    source: str | None = Field(
        default=None,
        description=(
            "The source of the pending enhancement for provenance tracking, "
            "if not an enhancement request."
        ),
    )
    expires_at: datetime.datetime = Field(
        # TODO (Adam): remove after fulfilling #338  # noqa: TD003
        # This provides back-compatibility.
        # (Some unit tests will need updating to provide a value)
        default=datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC),
        description="The datetime at which the pending enhancement expires.",
    )
    retry_of: UUID | None = Field(
        default=None,
        description=(
            "The ID of the pending enhancement that this is a retry of, if any."
        ),
    )

    @field_validator("expires_at", mode="before")
    @classmethod
    def set_expires_at(
        cls, val: datetime.datetime | datetime.timedelta
    ) -> datetime.datetime:
        """Allow setting expires_at as a timedelta from now on instantiation."""
        if isinstance(val, datetime.timedelta):
            return apply_positive_timedelta(val)

        return val

    @model_validator(mode="after")
    def check_enhancement_request_or_source_present(self) -> Self:
        """Ensure either enhancement request ID or source is present."""
        if not (self.enhancement_request_id or self.source):
            msg = "Either enhancement_request_id or source must be present."
            raise ValueError(msg)

        return self


class RobotEnhancementBatch(DomainBaseModel, SQLAttributeMixin):
    """A batch of references to be enhanced by a robot."""

    robot_id: UUID = Field(
        ...,
        description="The ID of the robot that will perform the enhancement.",
    )
    reference_data_file: BlobStorageFile | None = Field(
        None,
        description="The file containing the references to be enhanced.",
    )
    result_file: BlobStorageFile | None = Field(
        None,
        description="The file containing the enhancement results.",
    )
    validation_result_file: BlobStorageFile | None = Field(
        default=None,
        description="The file containing validation result data from the repository.",
    )
    error: str | None = Field(
        default=None,
        description="Error encountered during the enhancement batch process.",
    )
    pending_enhancements: list[PendingEnhancement] | None = Field(
        default=None,
        description="The pending enhancements in this batch.",
    )


class ReferenceIds(BaseModel):
    """Model representing a list of reference IDs."""

    reference_ids: list[UUID] = Field(
        ...,
        description="A list of reference IDs.",
    )


class PublicationYearRange(BaseModel):
    """A range of publication years for filtering search results."""

    start: PositiveInt | None = Field(
        None,
        description="Start year (inclusive)",
    )
    end: PositiveInt | None = Field(
        None,
        description="End year (inclusive)",
    )

    @model_validator(mode="after")
    def validate_end_ge_start(self) -> Self:
        """Validate that end year is greater than or equal to start year."""
        if self.start and self.end and self.end < self.start:
            msg = "End year must be greater than or equal to start year."
            raise ValueError(msg)
        return self


class AnnotationFilter(BaseModel):
    """Model representing an annotation filter for searching references."""

    scheme: str = Field(description="The annotation scheme to filter on.")
    label: str | None = Field(
        description="The annotation label to filter on.", default=None
    )
    score: float | None = Field(
        default=None,
        description="Optional score threshold for the annotation filter.",
        ge=0.0,
        le=1.0,
    )


class LinkedDataConceptFilter(BaseModel):
    """
    A set of fully-qualified concept URIs to match on ``linked_data_concepts``.

    Within a single filter, references must carry at least one of the listed URIs
    (logical OR). Multiple filters on a query are ANDed together.
    """

    concept_uris: list[str] = Field(
        min_length=1,
        description="Concept URIs to match. At least one must appear on the reference.",
    )


class LinkedDataCountryFilter(BaseModel):
    """
    A set of ISO 3166-1 alpha-2 codes to match on ``linked_data_countries``.

    OR within a filter; AND between filters.
    """

    country_codes: list[Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]] = (
        Field(
            min_length=1,
            description=(
                "ISO 3166-1 alpha-2 country codes. At least one must appear on the "
                "reference."
            ),
        )
    )


class LinkedDataCountryWBRegionFilter(BaseModel):
    """
    A set of World Bank region IDs to match on ``linked_data_country_wb_regions``.

    OR within a filter; AND between filters.
    """

    region_ids: list[WBRegionID] = Field(
        min_length=1,
        description=(
            "World Bank region IDs. At least one must appear on the reference."
        ),
    )


class LinkedDataCountryWBIncomeGroupFilter(BaseModel):
    """
    A set of World Bank income group IDs.

    Matched on ``linked_data_country_wb_income_groups``. OR within a filter; AND
    between filters.
    """

    income_group_ids: list[WBIncomeGroupID] = Field(
        min_length=1,
        description=(
            "World Bank income group IDs. At least one must appear on the reference."
        ),
    )


class FacetType(StrEnum):
    """A facet supported by the reference search facets endpoint."""

    CONCEPTS = auto()
    """Counts of references per linked-data concept URI."""
    COUNTRIES = auto()
    """Counts of references per ISO 3166-1 alpha-2 country code."""
    COUNTRY_WB_REGIONS = auto()
    """Counts of references per World Bank region ID."""
    COUNTRY_WB_INCOME_GROUPS = auto()
    """Counts of references per World Bank income group ID."""


class SearchQuery(BaseModel):
    """A specification for searching references."""

    query_string: str = Field(description="The Lucene query string to search with.")
    annotation_filters: list[AnnotationFilter] = Field(
        default_factory=list,
        description="Annotation filters to AND with the query string.",
    )
    publication_year_range: PublicationYearRange | None = Field(
        default=None,
        description="Publication year range to AND with the query string.",
    )
    linked_data_concept_filters: list[LinkedDataConceptFilter] = Field(
        default_factory=list,
        description=(
            "Concept URI filters to AND with the query string. Each filter is an "
            "OR-set of URIs."
        ),
    )
    linked_data_country_filters: list[LinkedDataCountryFilter] = Field(
        default_factory=list,
        description=(
            "Country code filters to AND with the query string. Each filter is an "
            "OR-set of ISO 3166-1 alpha-2 codes."
        ),
    )
    linked_data_country_wb_region_filters: list[LinkedDataCountryWBRegionFilter] = (
        Field(
            default_factory=list,
            description=(
                "World Bank region filters to AND with the query string. Each filter "
                "is an OR-set of region IDs."
            ),
        )
    )
    linked_data_country_wb_income_group_filters: list[
        LinkedDataCountryWBIncomeGroupFilter
    ] = Field(
        default_factory=list,
        description=(
            "World Bank income group filters to AND with the query string. Each "
            "filter is an OR-set of income group IDs."
        ),
    )

    @property
    def term_filters(self) -> dict[FacetType, list[list[str]]]:
        """Each facet's filters as OR-sets of values, ANDed together."""
        return {
            FacetType.CONCEPTS: [
                f.concept_uris for f in self.linked_data_concept_filters
            ],
            FacetType.COUNTRIES: [
                f.country_codes for f in self.linked_data_country_filters
            ],
            FacetType.COUNTRY_WB_REGIONS: [
                list(f.region_ids) for f in self.linked_data_country_wb_region_filters
            ],
            FacetType.COUNTRY_WB_INCOME_GROUPS: [
                list(f.income_group_ids)
                for f in self.linked_data_country_wb_income_group_filters
            ],
        }


class SiblingGroup(BaseModel):
    """A user-selected subset of a sibling set, for sibling-aware facet aggregation."""

    model_config = ConfigDict(frozen=True)

    selected: tuple[str, ...] = Field(
        description="Values the user selected from this sibling set.",
    )
    siblings_including_selected: frozenset[str] | None = Field(
        description=(
            "Union of the user's selection and their siblings, used as the "
            "``include`` set for the group's facet aggregation. ``None`` signals "
            "universal mode: every value of the field is treated as a sibling, so "
            "the agg uses no ``include`` filter."
        ),
    )


class FacetCounting(BaseModel):
    """How to count one facet."""

    model_config = ConfigDict(frozen=True)

    include: frozenset[str] | None = Field(
        default=None,
        description=(
            "The only terms counted (used as the terms ``include`` set), so other "
            "terms take up none of the bucket limit. ``None`` counts every term."
        ),
    )
    sibling_groups: tuple[SiblingGroup, ...] = Field(
        default=(),
        description="Selections to count sibling-aware. Empty counts plainly.",
    )


class MapAxis(BaseModel):
    """A resolved map axis. References need a value on every axis to be mapped."""

    model_config = ConfigDict(frozen=True)

    token: str = Field(
        description="The original axis request string (literal or scheme URI).",
    )
    facet_type: FacetType = Field(
        description="The facet whose field this axis aggregates on.",
    )
    include: frozenset[str] | None = Field(
        description=(
            "The concept URIs scoping a scheme axis (used as the terms ``include`` "
            "set). ``None`` for other axes, whose field domain is bounded."
        ),
    )
    size: int = Field(
        description="The terms ``size`` to request when cross-tabulating this axis.",
        gt=0,
    )


class CrossFacetCell(BaseModel):
    """A single non-zero cell of a cross-facet matrix."""

    axes: tuple[str, str] = Field(
        description="The cell's value on each axis, in requested axis order.",
    )
    count: int = Field(description="References matching both axis values together.")


class FacetTotals(BaseModel):
    """Reference totals for a set of facet counts."""

    search: ESSearchTotal = Field(
        description="References matching the query string and all filters.",
    )
    mapped: ESSearchTotal | None = Field(
        default=None,
        description=(
            "References with a value on every axis. None if axes are not specified."
        ),
    )


class CrossFacetTotals(FacetTotals):
    """Totals for a cross-facet matrix, where ``mapped`` is always set."""

    mapped: ESSearchTotal = Field(
        description="References with a value on both axes.",
    )


class CrossFacetResult(BaseModel):
    """The cells of a cross-facet matrix and the two totals that bound it."""

    cells: list[CrossFacetCell] = Field(description="The non-zero cells of the matrix.")
    totals: CrossFacetTotals = Field(
        description="The search and mapped totals.",
    )


class FacetResult(BaseModel):
    """Per-facet term counts with their totals."""

    buckets: dict[FacetType, list[ESFacetBucket]] = Field(
        description="Term buckets for each requested facet.",
    )
    totals: FacetTotals | None = Field(
        default=None,
        description="Reference totals for the search, if requested.",
    )


class ReferenceSearchResult(BaseModel):
    """Wrapping class for Elasticsearch search results."""

    references: list[Reference] = Field(
        default_factory=list,
        description="The list of references returned from the search query.",
    )
    total: int = Field(
        description="The total number of results matching the search query.",
    )
    page: int = Field(
        description="The page number of the results.",
    )
