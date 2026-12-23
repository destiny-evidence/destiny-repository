"""Unit tests for the projection functions in the references module."""

from datetime import UTC, date, datetime, timedelta
from math import isclose
from random import shuffle
from uuid import uuid7

import destiny_sdk
import pytest
from destiny_sdk.enhancements import PublicationVenueType

from app.core.exceptions import ProjectionError
from app.domain.references.models.models import (
    Enhancement,
    EnhancementType,
    ExternalIdentifierType,
    LinkedDataProjection,
    LinkedExternalIdentifier,
    Reference,
    RobotAutomationRuleFields,
    Visibility,
)
from app.domain.references.models.projections import (
    DeduplicatedReferenceProjection,
    ReferenceRisProjection,
    ReferenceSearchFieldsProjection,
    RobotAutomationRuleFieldsProjection,
)
from app.domain.references.models.ris import RisType
from tests.factories import (
    AbstractContentEnhancementFactory,
    AnnotationEnhancementFactory,
    AuthorshipFactory,
    BibliographicMetadataEnhancementFactory,
    BooleanAnnotationFactory,
    DOIIdentifierFactory,
    EnhancementFactory,
    ERICIdentifierFactory,
    LinkedDataEnhancementFactory,
    LinkedExternalIdentifierFactory,
    LocationEnhancementFactory,
    LocationFactory,
    OpenAlexIdentifierFactory,
    OtherIdentifierFactory,
    PaginationFactory,
    ProquestIdentifierFactory,
    PublicationVenueFactory,
    PubMedIdentifierFactory,
    RawEnhancementFactory,
    ReferenceFactory,
    ScoreAnnotationFactory,
    URLIdentifierFactory,
)


@pytest.fixture
def sample_authorship():
    """Create sample authorship data."""
    return [
        AuthorshipFactory.build(
            display_name="John Smith",
            orcid="0000-0000-0000-0001",
            position=destiny_sdk.enhancements.AuthorPosition.FIRST,
        ),
        AuthorshipFactory.build(
            display_name="Alice Johnson",
            orcid="0000-0000-0000-0002",
            position=destiny_sdk.enhancements.AuthorPosition.MIDDLE,
        ),
        AuthorshipFactory.build(
            display_name="Bob Williams",
            orcid=None,
            position=destiny_sdk.enhancements.AuthorPosition.LAST,
        ),
    ]


@pytest.fixture
def bibliographic_enhancement(sample_authorship):
    """Create a bibliographic enhancement."""
    bibliographic_content = BibliographicMetadataEnhancementFactory.build(
        title="Sample Research Paper",
        authorship=sample_authorship,
        publication_date=datetime(year=2023, month=4, day=2, tzinfo=UTC),
    )

    return EnhancementFactory.build(
        content=bibliographic_content, created_at=datetime.now(tz=UTC)
    )


@pytest.fixture
def abstract_enhancement():
    """Create an abstract enhancement."""
    abstract_content = AbstractContentEnhancementFactory.build(
        abstract="This is a sample abstract for testing purposes.",
    )

    return EnhancementFactory.build(
        content=abstract_content, source="test_source", created_at=datetime.now(tz=UTC)
    )


@pytest.fixture
def destiny_inclusion_annotation_enhancement():
    """Create an enhancement with a destiny inclusion annotation."""
    annotation = BooleanAnnotationFactory.build(
        scheme="inclusion:destiny", value=True, score=0.8
    )
    return EnhancementFactory.build(
        content=AnnotationEnhancementFactory.build(annotations=[annotation]),
        created_at=datetime.now(tz=UTC),
    )


@pytest.fixture
def taxonomy_annotation_enhancement():
    """Create an enhancement with a taxonomy annotation."""
    annotations = BooleanAnnotationFactory.build_batch(
        size=10, scheme="taxonomy:science"
    )
    return EnhancementFactory.build(
        content=AnnotationEnhancementFactory.build(annotations=annotations),
        created_at=datetime.now(tz=UTC),
    )


@pytest.fixture
def doi_identifier():
    """Create a DOI identifier."""
    return LinkedExternalIdentifierFactory.build(
        identifier=DOIIdentifierFactory.build(identifier="10.1000/abc123")
    )


@pytest.fixture
def eric_identifier():
    """Create an ERIC identifier"""
    return LinkedExternalIdentifierFactory.build(
        identifier=ERICIdentifierFactory.build(identifier="ED325323")
    )


@pytest.fixture
def pubmed_identifier():
    """Create a PubMed identifier."""
    return LinkedExternalIdentifierFactory.build(
        identifier=PubMedIdentifierFactory.build(identifier=12345678)
    )


@pytest.fixture
def openalex_identifier():
    """Create an OpenAlex identifier."""
    return LinkedExternalIdentifierFactory.build(
        identifier=OpenAlexIdentifierFactory.build(identifier="W1234567890")
    )


@pytest.fixture
def other_identifier():
    """Create an other identifier."""
    return LinkedExternalIdentifierFactory.build(
        identifier=OtherIdentifierFactory.build(
            identifier="978-0123456789",
            other_identifier_name="ISBN",
        )
    )


@pytest.fixture
def reference_with_enhancements(bibliographic_enhancement, abstract_enhancement):
    """Create a reference with enhancements."""
    ref_id = uuid7()

    bibliographic_enhancement.reference_id = ref_id
    abstract_enhancement.reference_id = ref_id

    return ReferenceFactory.build(
        id=ref_id,
        enhancements=[bibliographic_enhancement, abstract_enhancement],
        identifiers=[],
    )


@pytest.fixture
def reference_with_annotations(
    destiny_inclusion_annotation_enhancement,
    taxonomy_annotation_enhancement,
):
    """Create a reference with annotation enhancements."""
    ref_id = uuid7()

    destiny_inclusion_annotation_enhancement.reference_id = ref_id
    taxonomy_annotation_enhancement.reference_id = ref_id

    return ReferenceFactory.build(
        id=ref_id,
        enhancements=[
            destiny_inclusion_annotation_enhancement,
            taxonomy_annotation_enhancement,
        ],
        identifiers=[],
    )


@pytest.fixture
def complete_reference(
    doi_identifier,
    eric_identifier,
    pubmed_identifier,
    openalex_identifier,
    other_identifier,
    bibliographic_enhancement,
    abstract_enhancement,
    destiny_inclusion_annotation_enhancement,
    taxonomy_annotation_enhancement,
):
    """Create a reference with both enhancements and identifiers."""
    ref_id = uuid7()

    # Update the identifier IDs to match
    doi_identifier.reference_id = ref_id
    eric_identifier.reference_id = ref_id
    pubmed_identifier.reference_id = ref_id
    openalex_identifier.reference_id = ref_id
    other_identifier.reference_id = ref_id

    # Update enhancement reference IDs to match
    bibliographic_enhancement.reference_id = ref_id
    abstract_enhancement.reference_id = ref_id
    destiny_inclusion_annotation_enhancement.reference_id = ref_id
    taxonomy_annotation_enhancement.reference_id = ref_id
    doi_identifier.reference_id = ref_id
    pubmed_identifier.reference_id = ref_id

    # Add a raw enhancement
    raw_enhancement = EnhancementFactory.build(
        reference_id=ref_id, content=RawEnhancementFactory.build()
    )

    return ReferenceFactory.build(
        id=ref_id,
        enhancements=[
            bibliographic_enhancement,
            abstract_enhancement,
            destiny_inclusion_annotation_enhancement,
            taxonomy_annotation_enhancement,
            raw_enhancement,
        ],
        identifiers=[
            doi_identifier,
            eric_identifier,
            pubmed_identifier,
            openalex_identifier,
            other_identifier,
        ],
    )


class TestReferenceSearchFieldsProjection:
    """Test the ReferenceSearchFieldsProjection class."""

    def test_reference_sorting_prioritises_canonical(
        self, bibliographic_enhancement, sample_authorship
    ):
        """Test that we prioritise canonical enhancements"""
        reference_id = uuid7()

        canonical_bibliography = EnhancementFactory.build(
            reference_id=reference_id,
            content=BibliographicMetadataEnhancementFactory.build(
                title="We get this title, this enhancement is on canonical reference",
                authorship=sample_authorship,
                publication_date=datetime(year=2021, month=2, day=17, tzinfo=UTC),
            ),
        )

        reference = ReferenceFactory.build(
            id=reference_id,
            enhancements=[bibliographic_enhancement, canonical_bibliography],
        )

        reference_proj = ReferenceSearchFieldsProjection.get_from_reference(reference)
        assert reference_proj.title == canonical_bibliography.content.title
        assert (
            reference_proj.publication_date
            == canonical_bibliography.content.publication_date
        )
        assert (
            reference_proj.publication_year
            == canonical_bibliography.content.publication_year
        )

    def test_reference_sorting_prioritises_created_date(
        self, bibliographic_enhancement, sample_authorship
    ):
        """Test that we prioritize the created date of the enhancements"""
        reference_id = uuid7()

        most_recent_bibliography = EnhancementFactory.build(
            # Created the day after the the other bibliographic enhancement
            created_at=bibliographic_enhancement.created_at + timedelta(days=1),
            content=BibliographicMetadataEnhancementFactory.build(
                title="We get this title, it's the most recent enhancement",
                authorship=sample_authorship,
                publication_date=datetime(year=2021, month=2, day=17, tzinfo=UTC),
            ),
        )

        reference = ReferenceFactory.build(
            id=reference_id,
            enhancements=[most_recent_bibliography, bibliographic_enhancement],
        )

        reference_proj = ReferenceSearchFieldsProjection.get_from_reference(reference)
        assert reference_proj.title == most_recent_bibliography.content.title

    def test_reference_sorting_prioritizes_canonical_over_most_recent(
        self, bibliographic_enhancement, sample_authorship
    ):
        """
        Test prioritisation rule order.

        When an enhancement on a duplicate reference is more recent than an
        enhancement on the canonical reference, we still use the enhancement
        on the canonical reference.
        """
        reference_id = uuid7()
        bibliographic_enhancement.reference_id = reference_id

        most_recent_bibliography = EnhancementFactory.build(
            content=BibliographicMetadataEnhancementFactory.build(
                title="We don't get this title, there's a canonical bibliography.",
                authorship=sample_authorship,
                publication_date=datetime(year=2021, month=2, day=17, tzinfo=UTC),
            ),
            # Created more recently than the other bibliographic enhancement
            created_at=bibliographic_enhancement.created_at + timedelta(days=1),
        )

        reference = ReferenceFactory.build(
            id=reference_id,
            enhancements=[bibliographic_enhancement, most_recent_bibliography],
        )

        reference_proj = ReferenceSearchFieldsProjection.get_from_reference(reference)
        assert reference_proj.title == bibliographic_enhancement.content.title
        assert (
            reference_proj.publication_date
            == bibliographic_enhancement.content.publication_date
        )

    def test_reference_sorting_the_uber_refrence(
        self,
        bibliographic_enhancement: Enhancement,
        abstract_enhancement: Enhancement,
        taxonomy_annotation_enhancement: Enhancement,
        destiny_inclusion_annotation_enhancement: Enhancement,
        sample_authorship,
    ):
        """
        Big sort test on projecting a reference with the following enhancements

        * A canonical bibliography
        * A more recent canonical bibliography
        * A canonical abstract
        * A more recent canonical abstract
        * A taxonomy annotation
        * A more recent taxonomy annotation
        * A destiny inclusion annotation
        * A more recent destiny inclusion annotation
        * A duplicate bibliography that is the most recent
        * A duplicate reference abstract that is the most recent

        This test also shuffles the enhancements before adding them to the reference.
        """
        canonical_reference_id = uuid7()

        # Make our two pre-generated enhancements canonical
        bibliographic_enhancement.reference_id = canonical_reference_id
        abstract_enhancement.reference_id = canonical_reference_id

        assert bibliographic_enhancement.created_at
        assert abstract_enhancement.created_at
        assert taxonomy_annotation_enhancement.created_at
        assert destiny_inclusion_annotation_enhancement.created_at

        most_recent_canonical_bibliography = EnhancementFactory.build(
            reference_id=canonical_reference_id,
            content=BibliographicMetadataEnhancementFactory.build(
                title="We should get this title, most recent canonical bibliography",
                authorship=sample_authorship,
            ),
            # Created more recently than the other canonical bibliographic enhancement
            created_at=bibliographic_enhancement.created_at + timedelta(days=1),
        )

        most_recent_bibliography_duplicate_reference = EnhancementFactory.build(
            content=BibliographicMetadataEnhancementFactory.build(
                title="We should not get this title, it's a duplicate",
            ),
            # Created more recently than all other bibliographies
            created_at=(
                most_recent_canonical_bibliography.created_at + timedelta(days=1)
            ),
        )

        most_recent_taxonomy_annotation = EnhancementFactory.build(
            # Same source, so this supersedes the older taxonomy annotation
            source=taxonomy_annotation_enhancement.source,
            content=AnnotationEnhancementFactory.build(
                annotations=[
                    BooleanAnnotationFactory.build(
                        scheme="taxonomy:science", label="label!", value=True
                    ),
                    BooleanAnnotationFactory.build(
                        scheme="taxonomy:science", label="foobar", value=False
                    ),
                ]
            ),
            created_at=taxonomy_annotation_enhancement.created_at + timedelta(days=1),
        )

        most_recent_destiny_inclusion_annotation = EnhancementFactory.build(
            source=destiny_inclusion_annotation_enhancement.source,
            content=AnnotationEnhancementFactory.build(
                annotations=[
                    BooleanAnnotationFactory.build(
                        scheme="inclusion:destiny", value=False, score=0.8
                    )
                ]
            ),
            created_at=destiny_inclusion_annotation_enhancement.created_at
            + timedelta(days=1),
        )

        most_recent_canonical_abstract = EnhancementFactory.build(
            reference_id=canonical_reference_id,
            content=AbstractContentEnhancementFactory.build(
                abstract="We should get this abstract, most recent canonical abstract."
            ),
            # Created more recently than the other canonical abstract enhancement
            created_at=abstract_enhancement.created_at + timedelta(days=1),
        )

        most_recent_abstract_duplicate_reference = EnhancementFactory.build(
            content=AbstractContentEnhancementFactory.build(
                abstract="We should not get this abstract, it's from a duplicate"
            ),
            # Created more recently than all other abstracts
            created_at=most_recent_canonical_abstract.created_at + timedelta(days=1),
        )

        enhancements = [
            bibliographic_enhancement,
            most_recent_canonical_bibliography,
            most_recent_bibliography_duplicate_reference,
            abstract_enhancement,
            most_recent_canonical_abstract,
            most_recent_abstract_duplicate_reference,
            taxonomy_annotation_enhancement,
            most_recent_taxonomy_annotation,
            destiny_inclusion_annotation_enhancement,
            most_recent_destiny_inclusion_annotation,
        ]

        shuffle(enhancements)

        uber_reference = ReferenceFactory.build(
            id=canonical_reference_id, enhancements=enhancements
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(uber_reference)

        assert result.abstract == most_recent_canonical_abstract.content.abstract
        # Assert on expected authors from sample_authors
        assert result.authors[0] == "John Smith"  # Whitespace stripped
        assert result.authors[1] == "Alice Johnson"  # Middle author
        assert result.authors[2] == "Bob Williams"  # Last author

        assert result.publication_year == (
            most_recent_canonical_bibliography.content.publication_year
        )

        assert result.publication_date == (
            most_recent_canonical_bibliography.content.publication_date
        )

        assert result.title == most_recent_canonical_bibliography.content.title

        assert result.annotations == ["taxonomy:science/label!"]
        assert set(result.evaluated_schemes) == {
            "taxonomy:science",
            "inclusion:destiny",
        }
        assert result.destiny_inclusion_score
        assert isclose(result.destiny_inclusion_score, 0.2)

    def test_get_from_reference_hydrate_missing_bibliography_information(
        self, sample_authorship
    ):
        """Test that we hydrate missing data from lower prioritiy references."""
        enhancement_with_title = EnhancementFactory.build(
            source="hydration_source1",
            content=BibliographicMetadataEnhancementFactory.build(
                title="Hydration Title",  # This should be used
                authorship=[],
                publication_date=None,
            ),
            created_at=datetime(year=2021, month=2, day=17, tzinfo=UTC),
        )

        enhancement_with_authors = EnhancementFactory.build(
            source="hydration_source2",
            content=BibliographicMetadataEnhancementFactory.build(
                title=None,
                authorship=sample_authorship,
                publication_date=None,
            ),
            # Enhancement is created 1 year after the enhancement with title
            created_at=enhancement_with_title.created_at + timedelta(days=365),
        )

        enhancement_with_publication_date = EnhancementFactory.build(
            source="hydration_source3",
            content=BibliographicMetadataEnhancementFactory.build(
                title=None,
                authorship=[],
                publication_date=datetime(year=1985, month=3, day=11, tzinfo=UTC),
            ),
            # Enhancement is created 1 year before the enhancement with title
            created_at=enhancement_with_title.created_at - timedelta(days=365),
        )

        reference = Reference(
            id=uuid7(),
            visibility=Visibility.PUBLIC,
            enhancements=[
                enhancement_with_title,
                enhancement_with_authors,
                enhancement_with_publication_date,
            ],
            identifiers=[],
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(reference)
        assert result.title == enhancement_with_title.content.title
        assert result.publication_year == (
            enhancement_with_publication_date.content.publication_year
        )
        assert len(result.authors) == len(enhancement_with_authors.content.authorship)

    def test_get_from_reference_handles_whitespace_and_author_ordering(self):
        """
        Test that we strip whitespace from authors, titles, and abstracts.

        Also test that authors are returned with correct positions
        """
        canonical_reference_id = uuid7()

        authorship_with_whitespace = [
            AuthorshipFactory.build(
                display_name="  John Smith  ",
                orcid="0000-0000-0000-0001",
                position=destiny_sdk.enhancements.AuthorPosition.FIRST,
            ),
            AuthorshipFactory.build(
                display_name="Alice Johnson",
                orcid="0000-0000-0000-0002",
                position=destiny_sdk.enhancements.AuthorPosition.MIDDLE,
            ),
            AuthorshipFactory.build(
                display_name="Bob Williams",
                position=destiny_sdk.enhancements.AuthorPosition.LAST,
            ),
        ]

        biblio_enhancement_with_whitespace = EnhancementFactory.build(
            source="test_source",
            reference_id=canonical_reference_id,
            content=BibliographicMetadataEnhancementFactory.build(
                title="  Sample Research Paper  ",
                authorship=authorship_with_whitespace,
                publication_date=datetime(year=2023, month=4, day=2, tzinfo=UTC),
            ),
        )

        abstract_enhancement_with_whitespace = EnhancementFactory.build(
            source="test_source",
            reference_id=canonical_reference_id,
            content=AbstractContentEnhancementFactory.build(
                abstract="   Sample Reserch Abstract   "
            ),
        )

        reference_with_whitespace = ReferenceFactory.build(
            id=canonical_reference_id,
            enhancements=[
                biblio_enhancement_with_whitespace,
                abstract_enhancement_with_whitespace,
            ],
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(
            reference_with_whitespace
        )
        assert result.title == "Sample Research Paper"  # Whitespace stripped
        assert result.publication_year == (
            biblio_enhancement_with_whitespace.content.publication_year
        )
        assert result.abstract == "Sample Reserch Abstract"  # Whitespace stripped
        assert len(result.authors) == 3
        # Check author ordering: first, middle (sorted by name), last
        assert result.authors[0] == "John Smith"  # Whitespace stripped
        assert result.authors[1] == "Alice Johnson"  # Middle author
        assert result.authors[2] == "Bob Williams"  # Last author

    def test_get_from_reference_publication_date_fallback(self):
        """Test we get year from publication date if publication year not provided."""
        enhancement_without_publication_year = EnhancementFactory.build(
            source="fallback_source",
            # Can't use factory here as we're explicitly setting missing values
            content=destiny_sdk.enhancements.BibliographicMetadataEnhancement(
                enhancement_type=EnhancementType.BIBLIOGRAPHIC,
                title="Date Fallback Paper",
                publication_date=date(2022, 8, 10),
                publication_year=None,
            ),
        )
        assert not enhancement_without_publication_year.content.publication_year

        reference = Reference(
            enhancements=[enhancement_without_publication_year],
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(reference)
        assert result.publication_year == 2022  # From publication_date

    def test_get_from_reference_prioritises_annotations_by_source_and_scheme(self):
        """A source's later annotation of a scheme supersedes its earlier one."""
        reference_id = uuid7()

        annotation_enhancement_1 = EnhancementFactory.build(
            reference_id=reference_id,
            content=AnnotationEnhancementFactory.build(
                annotations=[
                    BooleanAnnotationFactory.build(
                        scheme="scheme1", label="label1", value=True
                    ),
                    BooleanAnnotationFactory.build(
                        scheme="scheme1", label="label2", value=True
                    ),
                    BooleanAnnotationFactory.build(
                        scheme="scheme2", label="label3", value=True
                    ),
                ]
            ),
            created_at=datetime(year=2021, month=2, day=17, tzinfo=UTC),
        )

        annotation_enhancement_2 = EnhancementFactory.build(
            reference_id=reference_id,
            # Same source, so this supersedes scheme1 from the first enhancement
            source=annotation_enhancement_1.source,
            content=AnnotationEnhancementFactory.build(
                annotations=[
                    BooleanAnnotationFactory.build(
                        scheme="scheme1", label="label1", value=False, score=0.9
                    ),
                ]
            ),
            # Created 1 day after the first annotation enhancement
            created_at=annotation_enhancement_1.created_at + timedelta(days=1),
        )

        reference = ReferenceFactory.build(
            id=reference_id,
            enhancements=[annotation_enhancement_1, annotation_enhancement_2],
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(reference)
        # scheme1 comes wholly from the later enhancement, which marked label1
        # false and dropped label2, so only scheme2/label3 survives.
        assert set(result.annotations) == {"scheme2/label3"}
        assert set(result.evaluated_schemes) == {"scheme1", "scheme2"}

    def test_get_from_reference_keeps_a_scheme_split_across_sources(self):
        """
        Two sources writing one scheme both project.

        A scheme is not necessarily wholly represented in a single enhancement -
        one robot may annotate part of it and another the rest. Keying only on
        scheme dropped whichever enhancement sorted earlier.
        """
        reference_id = uuid7()

        prefilter = EnhancementFactory.build(
            reference_id=reference_id,
            source="prefilter robot",
            content=AnnotationEnhancementFactory.build(
                annotations=[
                    BooleanAnnotationFactory.build(
                        scheme="domain-inclusion", label="prefilter", value=True
                    ),
                ]
            ),
            created_at=datetime(year=2021, month=2, day=17, tzinfo=UTC),
        )

        llm = EnhancementFactory.build(
            reference_id=reference_id,
            source="llm robot",
            content=AnnotationEnhancementFactory.build(
                annotations=[
                    BooleanAnnotationFactory.build(
                        scheme="domain-inclusion", label="high-recall", value=True
                    ),
                    BooleanAnnotationFactory.build(
                        scheme="domain-inclusion", label="high-precision", value=False
                    ),
                ]
            ),
            # Created after the prefilter, so it sorts last and previously won
            created_at=prefilter.created_at + timedelta(days=1),
        )

        reference = ReferenceFactory.build(
            id=reference_id, enhancements=[prefilter, llm]
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(reference)

        assert set(result.annotations) == {
            "domain-inclusion/prefilter",
            "domain-inclusion/high-recall",
        }
        assert set(result.evaluated_schemes) == {"domain-inclusion"}

    def test_get_from_reference_empty_enhancements(self):
        """Test extracting reference search feilds with empty enhancements"""
        # Can't use factories here as we're explicity setting missing values
        # And the post generation will replace them.
        reference_empty = Reference(
            id=uuid7(),
            visibility=Visibility.PUBLIC,
            enhancements=[],
            identifiers=[],
        )

        result_empty = ReferenceSearchFieldsProjection.get_from_reference(
            reference_empty
        )
        assert result_empty.title is None
        assert result_empty.publication_year is None
        assert result_empty.authors == []
        assert result_empty.abstract is None

    def test_get_from_reference_none_enhancements(self):
        """Test extracting reference search fields with None enhancements."""
        # Can't use factories here as we're explicity setting missing values
        # And the post generation will replace them.
        reference_none = Reference(
            id=uuid7(),
            visibility=Visibility.PUBLIC,
            enhancements=None,
            identifiers=[],
        )

        result_none = ReferenceSearchFieldsProjection.get_from_reference(reference_none)
        assert result_none.title is None
        assert result_none.publication_year is None
        assert result_none.authors == []
        assert result_none.abstract is None

    def test_positive_boolean_annotations(self):
        annotations_by_scheme = {
            "scheme1": [
                BooleanAnnotationFactory.build(
                    scheme="scheme1", label="label1", value=True
                ),
                BooleanAnnotationFactory.build(
                    scheme="scheme1", label="label2", value=False
                ),
            ],
            "scheme2": [
                BooleanAnnotationFactory.build(
                    scheme="scheme2", label="label3", value=True
                ),
                ScoreAnnotationFactory.build(
                    scheme="scheme2", label="label4", score=0.55
                ),
            ],
        }

        result = ReferenceSearchFieldsProjection._ReferenceSearchFieldsProjection__positive_boolean_annotations(  # noqa: E501, SLF001
            annotations_by_scheme
        )
        assert result == {"scheme1/label1", "scheme2/label3"}

    @pytest.mark.parametrize(
        ("annotation", "expected"),
        [
            (
                BooleanAnnotationFactory.build(
                    value=True,
                    score=0.7,
                    data={"inclusion_score": 0.42},
                ),
                0.42,
            ),
            (BooleanAnnotationFactory.build(value=True, score=0.8), 0.8),
            (BooleanAnnotationFactory.build(value=False, score=0.2), 0.8),
            (ScoreAnnotationFactory.build(score=0.55), 0.55),
            (BooleanAnnotationFactory.build(value=True, score=None), None),
        ],
    )
    def test_positive_annotation_score(self, annotation, expected):
        result = ReferenceSearchFieldsProjection._ReferenceSearchFieldsProjection__positive_annotation_score(  # noqa: E501, SLF001
            annotation
        )
        assert result == expected


class TestRobotAutomationRuleFieldsProjection:
    """Test the RobotAutomationRuleFieldsProjection class."""

    def test_extends_search_fields(self, complete_reference):
        complete_reference.enhancements.append(
            EnhancementFactory.build(
                reference_id=complete_reference.id,
                content=LinkedDataEnhancementFactory.build(),
            )
        )
        search_fields = ReferenceSearchFieldsProjection.get_from_reference(
            complete_reference
        )

        result = RobotAutomationRuleFieldsProjection.get_from_reference(
            complete_reference
        )

        assert search_fields.title
        assert search_fields.linked_data_contents
        assert dict(search_fields).items() <= dict(result).items()

    def test_collects_distinct_types_and_vocabularies(self):
        vocabularies = [
            "https://vocab.example.org/a/v1",
            "https://vocab.example.org/a/v1",
            "https://vocab.example.org/b/v1",
        ]
        reference = ReferenceFactory.build(
            identifiers=[
                LinkedExternalIdentifierFactory.build(identifier=identifier)
                for identifier in (
                    DOIIdentifierFactory.build(),
                    OtherIdentifierFactory.build(),
                    OtherIdentifierFactory.build(),
                )
            ],
            enhancements=[
                EnhancementFactory.build(
                    content=AbstractContentEnhancementFactory.build()
                ),
                *(
                    EnhancementFactory.build(
                        content=LinkedDataEnhancementFactory.build(vocabulary_uri=uri)
                    )
                    for uri in vocabularies
                ),
            ],
        )

        result = RobotAutomationRuleFieldsProjection.get_from_reference(reference)

        assert sorted(result.enhancement_types) == ["abstract", "linked_data"]
        assert sorted(result.identifier_types) == ["doi", "other"]
        assert sorted(result.linked_data_vocabularies) == vocabularies[1:]

    def test_raw_enhancement_does_not_change_projection(self, abstract_enhancement):
        reference = ReferenceFactory.build(enhancements=[abstract_enhancement])
        with_raw = reference.model_copy(
            update={
                "enhancements": [
                    abstract_enhancement,
                    EnhancementFactory.build(content=RawEnhancementFactory.build()),
                ]
            }
        )

        before = RobotAutomationRuleFieldsProjection.get_from_reference(reference)
        after = RobotAutomationRuleFieldsProjection.get_from_reference(with_raw)

        assert before.enhancement_types == ["abstract"]
        assert after == before

    @pytest.mark.parametrize("missing", [None, []])
    def test_reference_without_identifiers_or_enhancements(self, missing):
        reference = Reference(
            visibility=Visibility.PUBLIC, identifiers=missing, enhancements=missing
        )

        result = RobotAutomationRuleFieldsProjection.get_from_reference(reference)

        assert result == RobotAutomationRuleFields()


class TestLinkedDataProjection:
    """Test linked data projection via ReferenceSearchFieldsProjection."""

    @pytest.fixture
    def linked_data_enhancement(self) -> Enhancement:
        return EnhancementFactory.build(
            content=LinkedDataEnhancementFactory.build(
                data={
                    "@context": "https://vocab.esea.education/context/v1.jsonld",
                    "@type": "Investigation",
                    "documentType": {
                        "@type": "DocumentTypeCodingAnnotation",
                        "codedValue": {"@id": "esea:C00008"},
                        "status": "evrepo:coded",
                    },
                },
            ),
        )

    def test_reference_with_linked_data_enhancement(self, linked_data_enhancement):
        reference_id = uuid7()
        linked_data_enhancement.reference_id = reference_id

        reference = ReferenceFactory.build(
            id=reference_id,
            enhancements=[linked_data_enhancement],
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(reference)

        assert result.linked_data_contents == [linked_data_enhancement.content]

    def test_reference_without_linked_data(self):
        reference = ReferenceFactory.build(
            id=uuid7(),
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(),
                ),
            ],
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(reference)

        assert result.linked_data_contents == []

    def test_all_linked_data_enhancements_collected(self):
        reference_id = uuid7()

        older = EnhancementFactory.build(
            reference_id=reference_id,
            content=LinkedDataEnhancementFactory.build(
                data={
                    "@context": "https://vocab.esea.education/context/v1.jsonld",
                    "@type": "Investigation",
                    "documentType": {
                        "@type": "DocumentTypeCodingAnnotation",
                        "codedValue": {"@id": "esea:C00008"},
                        "status": "evrepo:coded",
                    },
                },
            ),
        )

        assert older.created_at
        newer = EnhancementFactory.build(
            reference_id=reference_id,
            created_at=older.created_at + timedelta(days=1),
            content=LinkedDataEnhancementFactory.build(
                data={
                    "@context": "https://vocab.esea.education/context/v1.jsonld",
                    "@type": "Investigation",
                    "hasFinding": [
                        {
                            "@type": "Finding",
                            "hasContext": {
                                "@type": "Context",
                                "educationLevel": [
                                    {
                                        "@type": "EducationLevelCodingAnnotation",
                                        "codedValue": {"@id": "esea:C00002"},
                                        "status": "evrepo:coded",
                                    }
                                ],
                            },
                        }
                    ],
                },
            ),
        )

        from_duplicate = EnhancementFactory.build(
            reference_id=uuid7(),
            content=LinkedDataEnhancementFactory.build(
                data={
                    "@context": "https://vocab.esea.education/context/v1.jsonld",
                    "@type": "Investigation",
                    "documentType": {
                        "@type": "DocumentTypeCodingAnnotation",
                        "codedValue": {"@id": "esea:C00009"},
                        "status": "evrepo:coded",
                    },
                },
            ),
        )

        reference = ReferenceFactory.build(
            id=reference_id,
            enhancements=[older, newer],
            duplicate_references=[
                ReferenceFactory.build(
                    id=from_duplicate.reference_id,
                    enhancements=[from_duplicate],
                    duplicate_references=[],
                )
            ],
        )

        result = ReferenceSearchFieldsProjection.get_from_reference(
            DeduplicatedReferenceProjection.get_from_reference(reference)
        )

        assert len(result.linked_data_contents) == 3
        for content in (older.content, newer.content, from_duplicate.content):
            assert content in result.linked_data_contents


class TestLinkedDataProjectionUnion:
    """Test LinkedDataProjection.union."""

    def test_union_merges_and_deduplicates_each_field(self):
        first = LinkedDataProjection(
            concepts={"c1", "c2"},
            labels={"Label 1", "Label 2"},
            evaluated_properties={"p1"},
            countries={"GB"},
            country_wb_regions={"ECS"},
            country_wb_income_groups={"HIC"},
        )
        second = LinkedDataProjection(
            concepts={"c2", "c3"},
            labels={"Label 2", "Label 3"},
            evaluated_properties={"p2"},
            countries={"GB", "KE"},
            country_wb_regions={"ECS", "SSF"},
            country_wb_income_groups={"HIC", "LMC"},
        )

        result = LinkedDataProjection.union([first, second])

        assert result.concepts == {"c1", "c2", "c3"}
        assert result.labels == {"Label 1", "Label 2", "Label 3"}
        assert result.evaluated_properties == {"p1", "p2"}
        assert result.countries == {"GB", "KE"}
        assert result.country_wb_regions == {"ECS", "SSF"}
        assert result.country_wb_income_groups == {"HIC", "LMC"}

    def test_union_of_nothing_is_empty(self):
        assert LinkedDataProjection.union([]) == LinkedDataProjection()

    def test_union_does_not_mutate_inputs(self):
        first = LinkedDataProjection(concepts={"c1"})
        second = LinkedDataProjection(concepts={"c2"})

        LinkedDataProjection.union([first, second])

        assert first.concepts == {"c1"}
        assert second.concepts == {"c2"}


class TestDeduplicatedReferenceProjection:
    """Test the DeduplicatedReferenceProjection class."""

    def test_get_from_reference_no_duplicates(self, complete_reference):
        """Test deduplication with no duplicate references."""
        complete_reference.duplicate_references = []

        result = DeduplicatedReferenceProjection.get_from_reference(complete_reference)

        # Should be identical to original except duplicate_references should be None
        assert result.id == complete_reference.id
        assert result.visibility == complete_reference.visibility
        assert len(result.enhancements) == len(complete_reference.enhancements)
        assert len(result.identifiers) == len(complete_reference.identifiers)
        assert result.duplicate_references is None

    def test_get_from_reference_with_duplicates(self, complete_reference):
        """Test deduplication with duplicate references."""
        # Create duplicate reference
        duplicate_enhancement = Enhancement(
            id=uuid7(),
            source="duplicate_source",
            visibility=Visibility.PUBLIC,
            content=destiny_sdk.enhancements.BibliographicMetadataEnhancement(
                enhancement_type=EnhancementType.BIBLIOGRAPHIC,
                title="Duplicate Title",
            ),
            reference_id=uuid7(),
            created_at=datetime.now(tz=UTC),
        )

        duplicate_identifier = LinkedExternalIdentifier(
            id=uuid7(),
            identifier=destiny_sdk.identifiers.DOIIdentifier(
                identifier="10.1000/duplicate",
                identifier_type=ExternalIdentifierType.DOI,
            ),
            reference_id=uuid7(),
        )

        duplicate_reference = Reference(
            id=uuid7(),
            visibility=Visibility.PUBLIC,
            enhancements=[duplicate_enhancement],
            identifiers=[duplicate_identifier],
            duplicate_references=[],  # No nested duplicates
        )

        complete_reference.duplicate_references = [duplicate_reference]

        result = DeduplicatedReferenceProjection.get_from_reference(complete_reference)

        # Should have original + duplicate enhancements and identifiers
        assert len(result.enhancements) == len(complete_reference.enhancements) + 1
        assert len(result.identifiers) == len(complete_reference.identifiers) + 1
        assert result.duplicate_references is None

        # Check that duplicate data is included
        enhancement_sources = [e.source for e in result.enhancements]
        assert "test_source" in enhancement_sources
        assert "duplicate_source" in enhancement_sources

        identifier_values = [i.identifier.identifier for i in result.identifiers]
        assert "10.1000/abc123" in identifier_values
        assert "10.1000/duplicate" in identifier_values

    def test_get_from_reference_orders_canonical_then_newest_first(self):
        """The first enhancement is the one the search projection would project."""
        canonical_id, duplicate_id = uuid7(), uuid7()
        now = datetime.now(tz=UTC)

        def abstract(reference_id, age_days):
            return EnhancementFactory.build(
                reference_id=reference_id,
                created_at=now - timedelta(days=age_days),
                content=AbstractContentEnhancementFactory.build(),
            )

        canonical_newer = abstract(canonical_id, 1)
        canonical_older = abstract(canonical_id, 2)
        duplicate_newest = abstract(duplicate_id, 0)
        duplicate_older = abstract(duplicate_id, 3)
        canonical_enhancements = [canonical_older, canonical_newer]
        duplicate_enhancements = [duplicate_older, duplicate_newest]
        shuffle(canonical_enhancements)
        shuffle(duplicate_enhancements)

        reference = ReferenceFactory.build(
            id=canonical_id,
            enhancements=canonical_enhancements,
            duplicate_references=[
                ReferenceFactory.build(
                    id=duplicate_id,
                    enhancements=duplicate_enhancements,
                    duplicate_references=[],
                )
            ],
        )

        result = DeduplicatedReferenceProjection.get_from_reference(reference)

        assert result.enhancements == [
            canonical_newer,
            canonical_older,
            duplicate_newest,
            duplicate_older,
        ]
        assert (
            ReferenceSearchFieldsProjection.get_from_reference(result).abstract
            == result.enhancements[0].content.abstract
        )

    def test_get_from_reference_breaks_created_at_ties_by_highest_id(self):
        """Tied enhancements order by id, so robots and search agree on the winner."""
        reference_id = uuid7()
        created_at = datetime.now(tz=UTC)
        lower, higher = (
            EnhancementFactory.build(
                id=uuid7(),
                reference_id=reference_id,
                created_at=created_at,
                content=AbstractContentEnhancementFactory.build(),
            )
            for _ in range(2)
        )
        reference = ReferenceFactory.build(
            id=reference_id, enhancements=[lower, higher], duplicate_references=[]
        )

        result = DeduplicatedReferenceProjection.get_from_reference(reference)

        assert result.enhancements == [higher, lower]
        assert (
            ReferenceSearchFieldsProjection.get_from_reference(result).abstract
            == higher.content.abstract
        )

    def test_get_from_reference_none_duplicates_raises_error(self, complete_reference):
        """Test that None duplicate_references raises ProjectionError."""
        complete_reference.duplicate_references = None

        with pytest.raises(
            ProjectionError, match="Reference must have duplicates preloaded"
        ):
            DeduplicatedReferenceProjection.get_from_reference(complete_reference)

    def test_get_from_reference_none_enhancements_preserved(self):
        """Test that None enhancements are preserved (not preloaded)."""
        reference = Reference(
            id=uuid7(),
            visibility=Visibility.PUBLIC,
            enhancements=None,  # Not preloaded
            identifiers=[],
            duplicate_references=[],
        )

        result = DeduplicatedReferenceProjection.get_from_reference(reference)

        assert result.enhancements is None

    def test_get_from_reference_none_identifiers_preserved(self):
        """Test that None identifiers are preserved (not preloaded)."""
        reference = Reference(
            id=uuid7(),
            visibility=Visibility.PUBLIC,
            enhancements=[],
            identifiers=None,  # Not preloaded
            duplicate_references=[],
        )

        result = DeduplicatedReferenceProjection.get_from_reference(reference)

        assert result.identifiers is None


def _reference_with_bibliographic(**content_kwargs):
    """A reference with a single bibliographic enhancement and no identifiers."""
    ref_id = uuid7()
    bibliographic = EnhancementFactory.build(
        reference_id=ref_id,
        created_at=datetime.now(tz=UTC),
        content=BibliographicMetadataEnhancementFactory.build(**content_kwargs),
    )
    return ReferenceFactory.build(
        id=ref_id, enhancements=[bibliographic], identifiers=[]
    )


class TestReferenceRisProjection:
    """Test the ReferenceRisProjection class."""

    def test_projects_bibliographic_and_identifier_fields(self):
        """All RIS-relevant fields are projected from enhancements and identifiers."""
        ref_id = uuid7()
        bibliographic = EnhancementFactory.build(
            reference_id=ref_id,
            created_at=datetime.now(tz=UTC),
            content=BibliographicMetadataEnhancementFactory.build(
                title="A Title",
                authorship=[
                    AuthorshipFactory.build(
                        display_name="Jit Mark",
                        position=destiny_sdk.enhancements.AuthorPosition.FIRST,
                    ),
                ],
                publisher="A Publisher",
                publication_date=datetime(2020, 4, 2, tzinfo=UTC),
                pagination=PaginationFactory.build(
                    volume="12", issue="3", first_page="100", last_page="110"
                ),
                publication_venue=PublicationVenueFactory.build(
                    display_name="The Journal",
                    venue_type=PublicationVenueType.JOURNAL,
                    issn=["1234-5678"],
                ),
            ),
        )
        abstract = EnhancementFactory.build(
            reference_id=ref_id,
            created_at=datetime.now(tz=UTC),
            content=AbstractContentEnhancementFactory.build(abstract="An abstract."),
        )
        location = EnhancementFactory.build(
            reference_id=ref_id,
            created_at=datetime.now(tz=UTC),
            content=LocationEnhancementFactory.build(
                locations=[
                    LocationFactory.build(
                        landing_page_url="https://example.org/x",
                        pdf_url="https://example.org/x.pdf",
                    )
                ]
            ),
        )
        reference = ReferenceFactory.build(
            id=ref_id,
            enhancements=[bibliographic, abstract, location],
            identifiers=[
                LinkedExternalIdentifierFactory.build(
                    identifier=DOIIdentifierFactory.build(identifier="10.1000/abc")
                ),
                LinkedExternalIdentifierFactory.build(
                    identifier=PubMedIdentifierFactory.build(identifier=12345678)
                ),
            ],
        )

        result = ReferenceRisProjection.get_from_reference(reference)

        assert result.reference_type == RisType.JOURNAL
        assert result.title == "A Title"
        assert result.authors == ["Jit Mark"]
        assert result.publisher == "A Publisher"
        assert result.publication_year == 2020
        assert result.journal == "The Journal"
        assert result.volume == "12"
        assert result.issue == "3"
        assert result.start_page == "100"
        assert result.end_page == "110"
        assert result.issns == ["1234-5678"]
        assert result.abstract == "An abstract."
        assert result.doi == "10.1000/abc"
        assert result.accession == str(reference.id)
        assert result.database == ReferenceRisProjection.DATABASE_NAME
        assert result.pdf_url == "https://example.org/x.pdf"
        # Location landing page; identifier-derived URLs are covered separately.
        assert "https://example.org/x" in result.urls

    @pytest.mark.parametrize(
        ("venue_type", "expected"),
        [
            (PublicationVenueType.JOURNAL, RisType.JOURNAL),
            (PublicationVenueType.CONFERENCE, RisType.CONFERENCE),
            (PublicationVenueType.REPOSITORY, RisType.GENERIC),
            (PublicationVenueType.BOOK_SERIES, RisType.SERIAL),
            (PublicationVenueType.EBOOK_PLATFORM, RisType.BOOK),
            (PublicationVenueType.OTHER, RisType.GENERIC),
        ],
    )
    def test_venue_type_maps_to_ris_type(self, venue_type, expected):
        """Each publication venue type maps to its RIS type code."""
        reference = _reference_with_bibliographic(
            publication_venue=PublicationVenueFactory.build(venue_type=venue_type),
        )

        result = ReferenceRisProjection.get_from_reference(reference)
        assert result.reference_type == expected

    @pytest.mark.parametrize(
        ("identifier", "expected_url"),
        [
            (
                DOIIdentifierFactory.build(identifier="10.1000/abc"),
                "https://doi.org/10.1000/abc",
            ),
            (
                PubMedIdentifierFactory.build(identifier=12345678),
                "https://pubmed.ncbi.nlm.nih.gov/12345678/",
            ),
            (
                OpenAlexIdentifierFactory.build(identifier="W12345"),
                "https://openalex.org/W12345",
            ),
            (
                ERICIdentifierFactory.build(identifier="ED123456"),
                "https://eric.ed.gov/?id=ED123456",
            ),
            (
                ProquestIdentifierFactory.build(identifier="12345678"),
                "https://www.proquest.com/docview/12345678",
            ),
            (
                URLIdentifierFactory.build(
                    identifier="https://theses.example.edu/handle/1234"
                ),
                "https://theses.example.edu/handle/1234",
            ),
        ],
    )
    def test_resolves_identifier_to_url(self, identifier, expected_url):
        """Each external identifier type resolves to its public URL in UR."""
        reference = ReferenceFactory.build(
            enhancements=[],
            identifiers=[LinkedExternalIdentifierFactory.build(identifier=identifier)],
        )

        result = ReferenceRisProjection.get_from_reference(reference)
        assert expected_url in result.urls

    def test_publisher_falls_back_to_venue_host_organization(self):
        """With no explicit publisher, the venue's host organization fills PB."""
        reference = _reference_with_bibliographic(
            publisher=None,
            publication_venue=PublicationVenueFactory.build(
                host_organization_name="Venue Press"
            ),
        )

        result = ReferenceRisProjection.get_from_reference(reference)
        assert result.publisher == "Venue Press"

    def test_defaults_to_generic_without_venue(self):
        """A missing venue defaults the RIS type to generic, not a guessed journal."""
        reference = _reference_with_bibliographic(publication_venue=None)

        result = ReferenceRisProjection.get_from_reference(reference)
        assert result.reference_type == RisType.GENERIC

    def test_preserves_middle_author_order(self):
        """Middle authors keep their stored order rather than being alphabetized."""
        reference = _reference_with_bibliographic(
            authorship=[
                AuthorshipFactory.build(
                    display_name="Zara First",
                    position=destiny_sdk.enhancements.AuthorPosition.FIRST,
                ),
                AuthorshipFactory.build(
                    display_name="Yusuf Middle",
                    position=destiny_sdk.enhancements.AuthorPosition.MIDDLE,
                ),
                AuthorshipFactory.build(
                    display_name="Abel Middle",
                    position=destiny_sdk.enhancements.AuthorPosition.MIDDLE,
                ),
                AuthorshipFactory.build(
                    display_name="Mona Last",
                    position=destiny_sdk.enhancements.AuthorPosition.LAST,
                ),
            ],
        )

        result = ReferenceRisProjection.get_from_reference(reference)
        assert result.authors == [
            "Zara First",
            "Yusuf Middle",
            "Abel Middle",
            "Mona Last",
        ]

    def test_empty_reference_defaults(self):
        """A reference with no enhancements or identifiers projects safe defaults."""
        reference = Reference(
            id=uuid7(),
            visibility=Visibility.PUBLIC,
            enhancements=[],
            identifiers=[],
        )

        result = ReferenceRisProjection.get_from_reference(reference)
        assert result.reference_type == RisType.GENERIC
        assert result.title is None
        assert result.authors == []
        assert result.doi is None
        assert result.urls == []
