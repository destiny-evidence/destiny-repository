"""Objects used to interface with Elasticsearch implementations."""

import datetime
from typing import Any, Self
from uuid import UUID

from elasticsearch.dsl import (
    AsyncDocument,
    Boolean,
    Date,
    InnerDoc,
    Integer,
    Keyword,
    MetaField,
    Nested,
    Object,
    Percolator,
    ScaledFloat,
    Text,
    mapped_field,
)

from app.domain.references.models.models import (
    DuplicateDetermination,
    Enhancement,
    EnhancementType,
    ExternalIdentifierAdapter,
    ExternalIdentifierType,
    LinkedDataProjection,
    LinkedExternalIdentifier,
    Reference,
    ReferenceSearchFields,
    ReferenceSearchProjection,
    ReferenceWithChangeset,
    RobotAutomation,
    Visibility,
)
from app.domain.references.models.models import (
    RobotAutomationRuleFields as DomainRobotAutomationRuleFields,
)
from app.persistence.es.persistence import GenericESPersistence, GenericNestedDocument

EXCLUDED_ENHANCEMENT_TYPES = {
    EnhancementType.RAW,
    EnhancementType.REFERENCE_ASSOCIATION,
    EnhancementType.LINKED_DATA,
}

# Fields excluded from ES indexing. These are not useful for candidate generation
# and are only needed for classification stage which uses PostgreSQL.
EXCLUDED_ENHANCEMENT_CONTENT_FIELDS = {"pagination"}


class ExternalIdentifierDocument(GenericNestedDocument):
    """Persistence model for external identifiers in Elasticsearch."""

    reference_id: UUID = mapped_field(Keyword(required=True))
    identifier: str = mapped_field(Keyword(required=True))
    identifier_type: ExternalIdentifierType = mapped_field(Keyword(required=True))
    other_identifier_name: str | None = mapped_field(Keyword())

    @classmethod
    def from_domain(cls, domain_obj: LinkedExternalIdentifier) -> Self:
        """Create a persistence model from a domain ExternalIdentifier object."""
        return cls(
            reference_id=domain_obj.reference_id,
            identifier_type=domain_obj.identifier.identifier_type,
            identifier=str(domain_obj.identifier.identifier),
            other_identifier_name=getattr(
                domain_obj.identifier, "other_identifier_name", None
            ),
        )

    def to_domain(self, reference_id: UUID) -> LinkedExternalIdentifier:
        """Convert the persistence model into a Domain ExternalIdentifier object."""
        return LinkedExternalIdentifier(
            reference_id=self.reference_id or reference_id,
            identifier=ExternalIdentifierAdapter.validate_python(
                {
                    "identifier": self.identifier,
                    "identifier_type": self.identifier_type,
                    "other_identifier_name": self.other_identifier_name,
                }
            ),
        )


class AnnotationDocument(GenericNestedDocument):
    """Persistence model for useful annotation fields in Elasticsearch."""

    scheme: str = mapped_field(Keyword())
    label: str = mapped_field(Keyword())
    annotation_type: str = mapped_field(Keyword())
    value: bool | None = mapped_field(Boolean(required=False))


class EnhancementContentDocument(GenericNestedDocument):
    """
    Persistence model for enhancement content in Elasticsearch.

    Only the fields defined here are indexed, so only they can be queried.
    """

    enhancement_type: EnhancementType = mapped_field(Keyword(required=True, index=True))
    annotations: list[AnnotationDocument] | None = mapped_field(
        Nested(AnnotationDocument, required=False)
    )

    def clean(self) -> None:
        """
        Automatically called when saving a document.

        We utilise to provide a final barrier to prevent RAW enhancements being indexed.
        """
        if self.enhancement_type in EXCLUDED_ENHANCEMENT_TYPES:
            msg = (
                "Attempted to create elasticsearch document for excluded enhancement "
                f"type {self.enhancement_type}. "
                "This should never happen."
            )
            raise RuntimeError(msg)

    class Meta:
        """Guessed types can conflict across references and fail a percolation."""

        dynamic = MetaField(False)  # noqa: FBT003


class EnhancementDocument(GenericNestedDocument):
    """Persistence model for enhancements in Elasticsearch."""

    id: UUID = mapped_field(Keyword(required=True, index=True))
    reference_id: UUID = mapped_field(Keyword(required=True))
    visibility: Visibility = mapped_field(Keyword(required=True))
    source: str = mapped_field(Keyword(required=True))
    robot_version: str | None = mapped_field(Keyword())

    # We'd like to make this required after we've done a repair
    created_at: datetime.datetime | None = mapped_field(
        Date(required=False, default_timezone=datetime.UTC)
    )

    content: EnhancementContentDocument = mapped_field(
        Object(EnhancementContentDocument, required=True)
    )

    @classmethod
    def from_domain(cls, domain_obj: Enhancement) -> Self:
        """Create a persistence model from a domain model."""
        return cls(
            id=domain_obj.id,
            reference_id=domain_obj.reference_id,
            visibility=domain_obj.visibility,
            source=domain_obj.source,
            robot_version=domain_obj.robot_version,
            created_at=domain_obj.created_at,
            content=EnhancementContentDocument(
                **domain_obj.content.model_dump(
                    mode="json", exclude=EXCLUDED_ENHANCEMENT_CONTENT_FIELDS
                )
            ),
        )

    def to_domain(self, reference_id: UUID) -> Enhancement:
        """Create a domain model from this persistence model."""
        return Enhancement(
            id=self.id,
            reference_id=self.reference_id or reference_id,
            visibility=self.visibility,
            source=self.source,
            enhancement_type=self.content.enhancement_type,
            robot_version=self.robot_version,
            created_at=self.created_at,
            content=self.content.to_dict(),
        )


class ReferenceDomainMixin(InnerDoc):
    """Mapping of Reference domain model to Elasticsearch document."""

    visibility: Visibility = mapped_field(Keyword(required=True))
    identifiers: list[ExternalIdentifierDocument] = mapped_field(
        Nested(ExternalIdentifierDocument)
    )
    enhancements: list[EnhancementDocument] = mapped_field(Nested(EnhancementDocument))
    # Active duplicate determination, if any. This will only ever present a terminal
    # state or None
    duplicate_determination: DuplicateDetermination | None = mapped_field(
        Keyword(required=False),
    )

    @classmethod
    def from_domain(cls, reference: Reference) -> Self:
        """Create a ReferenceDomainMixin from a Reference domain model."""
        return cls(
            visibility=reference.visibility,
            identifiers=[
                ExternalIdentifierDocument.from_domain(identifier)
                for identifier in reference.identifiers or []
            ],
            enhancements=[
                EnhancementDocument.from_domain(enhancement)
                for enhancement in reference.enhancements or []
                # Don't index excluded enhancements
                if enhancement.content.enhancement_type
                not in EXCLUDED_ENHANCEMENT_TYPES
            ],
            duplicate_determination=reference.duplicate_decision.duplicate_determination
            if reference.duplicate_decision
            else None,
        )

    def to_domain(self) -> Reference:
        """Create a domain model from a ReferenceDomainMixin."""
        # Passing in reference_id for back-compatibility with existing data
        # Once all references have been re-indexed, this can be removed
        reference_id = UUID(self.meta.id)
        return Reference(
            id=reference_id,
            visibility=self.visibility,
            identifiers=[
                identifier.to_domain(reference_id) for identifier in self.identifiers
            ],
            enhancements=[
                enhancement.to_domain(reference_id) for enhancement in self.enhancements
            ],
        )


class ReferenceSearchFieldsMixin(InnerDoc):
    """
    Mixin to project Reference fields relevant to various search strategies.

    Currently this holds fields for identifying candidate canonicals during
    deduplication and for searching references by query.
    """

    abstract: str | None = mapped_field(Text(required=False), default=None)
    """The abstract of the reference."""

    authors: list[str] | None = mapped_field(
        Text(required=False),
        default=None,
    )
    """
    The authors of the reference.

    These are ordered by:

    - First author
    - Middle authors in alphabetical order
    - Last author
    """

    publication_date: datetime.date | None = mapped_field(
        Date(required=False),
        default=None,
    )
    """The publication date of the reference."""

    publication_year: int | None = mapped_field(
        Integer(required=False),
        default=None,
    )
    """The publication year of the reference."""

    title: str | None = mapped_field(Text(required=False), default=None)
    """The title of the reference."""

    annotations: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """
    Every ``true`` annotation on the reference.

    These are in format ``<scheme>[/<label>]``.

    Examples:

    - ``classification:taxonomy:Outcomes/Stroke``
    - ``classification:taxonomy:Intervention/Climate policy instruments``
    - ``inclusion:destiny`` (No label)

    """

    evaluated_schemes: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """
    Every scheme that has been evaluated for this reference.

    Combining this with ``annotations`` allows you to determine which annotations
    were evaluated as ``false``.

    Examples:

    - ``inclusion:destiny``
    - ``classifier:taxonomy:Outcomes``
    """

    inclusion_destiny: float | None = mapped_field(
        ScaledFloat(
            required=False,
            scaling_factor=10**4,  # 4 digits of precision
        ),
        default=None,
    )
    """
    The destiny inclusion score for this reference.

    This is used to apply custom thresholds for inclusion. If you just want to know if
    the reference was included per the default threshold, check for
    ``inclusion:destiny`` in ``annotations``.
    """

    linked_data_concepts: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """Full concept URIs from LinkedDataEnhancements."""

    linked_data_labels: list[str] | None = mapped_field(
        Text(required=False),
        default=None,
    )
    """SKOS prefLabel values for linked data concepts, for text search."""

    linked_data_evaluated_properties: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """Property URIs for all evaluated linked data dimensions."""

    linked_data_countries: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """ISO country codes from LinkedDataEnhancements, for exact-match filtering."""

    linked_data_country_wb_regions: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """World Bank regions derived from ``linked_data_countries``."""

    linked_data_country_wb_income_groups: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """World Bank income groups derived from ``linked_data_countries``."""

    @classmethod
    def from_projections(
        cls,
        search_fields: ReferenceSearchFields,
        linked_data_projection: LinkedDataProjection | None = None,
    ) -> Self:
        """Create a ReferenceSearchFieldsMixin from pre-computed projections."""
        return cls(
            abstract=search_fields.abstract,
            title=search_fields.title,
            authors=search_fields.authors,
            publication_date=search_fields.publication_date,
            publication_year=search_fields.publication_year,
            annotations=search_fields.annotations,
            evaluated_schemes=search_fields.evaluated_schemes,
            inclusion_destiny=search_fields.destiny_inclusion_score,
            linked_data_concepts=list(linked_data_projection.concepts)
            if linked_data_projection
            else None,
            linked_data_labels=list(linked_data_projection.labels)
            if linked_data_projection
            else None,
            linked_data_evaluated_properties=list(
                linked_data_projection.evaluated_properties
            )
            if linked_data_projection
            else None,
            linked_data_countries=list(linked_data_projection.countries)
            if linked_data_projection
            else None,
            linked_data_country_wb_regions=list(
                linked_data_projection.country_wb_regions
            )
            if linked_data_projection
            else None,
            linked_data_country_wb_income_groups=list(
                linked_data_projection.country_wb_income_groups
            )
            if linked_data_projection
            else None,
        )


class ReferenceDocument(
    GenericESPersistence[ReferenceSearchProjection],
    ReferenceSearchFieldsMixin,
):
    """
    Lean persistence model for references in Elasticsearch.

    This document stores only the fields needed for search operations:
    - visibility and duplicate_determination for filtering
    - search fields (title, abstract, authors, etc.) from ReferenceSearchFieldsMixin

    Full reference data (including identifiers) is stored in PostgreSQL and hydrated
    from there when needed. Identifier lookups are done via PostgreSQL, not ES.
    Nested structures (identifiers, enhancements) are preserved only in the
    RobotAutomationPercolationDocument for percolation queries.
    """

    class Index:
        """Index metadata for the persistence model."""

        name = "reference"

    id: UUID = mapped_field(Keyword(required=True))
    visibility: Visibility = mapped_field(Keyword(required=True))
    duplicate_determination: DuplicateDetermination | None = mapped_field(
        Keyword(required=False),
    )

    @classmethod
    def from_domain(cls, domain_obj: ReferenceSearchProjection) -> Self:
        """Create a persistence model from an ReferenceSearchProjection."""
        return cls(
            # Parent's parent does accept meta, but mypy doesn't like it here.
            meta={"id": domain_obj.id},  # type: ignore[call-arg]
            id=domain_obj.id,
            visibility=domain_obj.visibility,
            duplicate_determination=domain_obj.duplicate_determination,
            **ReferenceSearchFieldsMixin.from_projections(
                domain_obj.search_fields,
                domain_obj.linked_data_projection,
            ).to_dict(),
        )

    def to_domain(self) -> ReferenceSearchProjection:
        """
        Create a minimal domain model from this persistence model.

        Since ES is now search-only, full hydration should be done from PostgreSQL.
        This returns a minimal ReferenceSearchProjection with only the ID, visibility,
        and empty search fields.
        """
        return ReferenceSearchProjection(
            id=self.meta.id,  # Pydantic handles str -> UUID coercion
            visibility=self.visibility,
            search_fields=ReferenceSearchFields(),
        )


class RobotAutomationPercolationDocument(GenericESPersistence[RobotAutomation]):
    """
    Persistence model for robot automation percolation in Elasticsearch.

    This model serves two purposes in order to fully define the index: a persistence
    layer for queries that dictate robot automation, and a percolator layer to convert
    domain models to queryable documents that run against said queries.
    """

    class Index:
        """Index metadata for the persistence model."""

        name = "robot-automation-percolation"

    query: dict[str, Any] | None = mapped_field(
        Percolator(required=False),
    )
    robot_id: UUID | None = mapped_field(
        Keyword(required=False),
    )
    reference: ReferenceDomainMixin | None = mapped_field(
        Object(ReferenceDomainMixin, required=False),
    )
    changeset: ReferenceDomainMixin | None = mapped_field(
        Object(ReferenceDomainMixin, required=False),
    )

    @classmethod
    def from_domain(cls, domain_obj: RobotAutomation) -> Self:
        """Create a percolator query from a domain model."""
        return cls(
            # Parent's parent does accept meta, but mypy doesn't like it here.
            # Ignoring easier than chaining __init__ methods IMO.
            meta={"id": domain_obj.id},  # type: ignore[call-arg]
            query=domain_obj.query,
            robot_id=domain_obj.robot_id,
        )

    def to_domain(self) -> RobotAutomation:
        """Create a domain model from this persistence model."""
        return RobotAutomation(
            id=self.meta.id, robot_id=self.robot_id, query=self.query
        )

    @classmethod
    def percolatable_document_from_domain(
        cls,
        percolatable: ReferenceWithChangeset,
    ) -> Self:
        """
        Create a percolatable document from a domain model.

        :param percolatable: The percolatable document to convert.
        :type percolatable: ReferenceWithChangeset
        :return: The persistence model.
        :rtype: RobotAutomationPercolationDocument
        """
        return cls(
            query=None,
            robot_id=None,
            reference=ReferenceDomainMixin.from_domain(percolatable),
            changeset=ReferenceDomainMixin.from_domain(percolatable.changeset),
        )


class RobotAutomationRuleFields(ReferenceSearchFieldsMixin):
    """Flattened reference fields that robot automation rules match on."""

    enhancement_types: list[EnhancementType] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """Every enhancement type on the reference, except raw."""

    identifier_types: list[ExternalIdentifierType] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """Every identifier type on the reference."""

    linked_data_vocabularies: list[str] | None = mapped_field(
        Keyword(required=False),
        default=None,
    )
    """Vocabulary URIs from LinkedDataEnhancements."""

    @classmethod
    def from_projections(  # type: ignore[override]
        cls,
        search_fields: DomainRobotAutomationRuleFields,
        linked_data_projection: LinkedDataProjection | None = None,
    ) -> Self:
        """Create a RobotAutomationRuleFields from pre-computed projections."""
        document = super().from_projections(search_fields, linked_data_projection)
        document.enhancement_types = search_fields.enhancement_types
        document.identifier_types = search_fields.identifier_types
        document.linked_data_vocabularies = search_fields.linked_data_vocabularies
        return document


class RobotAutomationRulePercolationDocument(AsyncDocument):
    """
    Index definition for percolating reference changes against automation rules.

    A document holds either a compiled rule, or the reference and changeset fields
    that are percolated against the rules.
    """

    class Index:
        """Index metadata for the persistence model."""

        name = "robot-automation-rule-percolation"

    query: dict[str, Any] | None = mapped_field(
        Percolator(required=False),
    )
    robot_id: UUID | None = mapped_field(
        Keyword(required=False),
    )
    reference: RobotAutomationRuleFields | None = mapped_field(
        Object(RobotAutomationRuleFields, required=False),
    )
    added: RobotAutomationRuleFields | None = mapped_field(
        Object(RobotAutomationRuleFields, required=False),
    )
    removed: RobotAutomationRuleFields | None = mapped_field(
        Object(RobotAutomationRuleFields, required=False),
    )
