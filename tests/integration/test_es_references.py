# ruff: noqa: E501. These lines are just gonna be long.
"""Integration tests for references in Elasticsearch."""

from collections.abc import AsyncGenerator
from uuid import uuid7

import destiny_sdk
import pytest
from destiny_sdk.enhancements import (
    AuthorPosition,
    Authorship,
    EnhancementType,
)
from elasticsearch import AsyncElasticsearch

from app.core.config import DedupCandidateScoringConfig
from app.core.exceptions import CandidateSearchTruncatedError, ESNotFoundError
from app.domain.references.models.es import (
    RobotAutomationRuleFields,
    RobotAutomationRulePercolationDocument,
)
from app.domain.references.models.models import (
    Enhancement,
    LinkedDataProjection,
    Reference,
    ReferenceSearchProjection,
    ReferenceWithChangeset,
    RetrievalPolicyName,
    RobotAutomation,
)
from app.domain.references.models.projections import (
    ReferenceSearchFieldsProjection,
    RobotAutomationRuleFieldsProjection,
)
from app.domain.references.models.retrieval_policy import resolve_retrieval_policy
from app.domain.references.repository import (
    ReferenceESRepository,
    RobotAutomationESRepository,
)
from app.domain.references.services.deduplication_service import (
    build_candidate_canonical_search_query,
)
from app.utils.time_and_date import utc_now
from tests.factories import (
    AbstractContentEnhancementFactory,
    AnnotationEnhancementFactory,
    BooleanAnnotationFactory,
    EnhancementFactory,
    LinkedDataEnhancementFactory,
    ReferenceFactory,
    to_indexable,
)


@pytest.fixture
async def es_reference_repository(
    es_client: AsyncElasticsearch,
) -> ReferenceESRepository:
    """Fixture to create an Elasticsearch reference repository."""
    return ReferenceESRepository(
        client=es_client,
    )


@pytest.fixture
async def es_robot_automation_repository(
    es_client: AsyncElasticsearch,
) -> RobotAutomationESRepository:
    """Fixture to create an Elasticsearch robot automation repository."""
    return RobotAutomationESRepository(
        client=es_client,
    )


@pytest.fixture
async def reference() -> Reference:
    """Fixture to create a sample reference."""
    return Reference(
        id=(r := uuid7()),
        visibility="public",
        identifiers=[
            {
                "id": uuid7(),
                "reference_id": r,
                "identifier": {
                    "identifier_type": "pm_id",
                    "identifier": 123,
                },
            },
            {
                "id": uuid7(),
                "reference_id": r,
                "identifier": {
                    "identifier_type": "doi",
                    "identifier": "10.1000/xyz123",
                },
            },
            {
                "id": uuid7(),
                "reference_id": r,
                "identifier": {
                    "identifier_type": "eric",
                    "identifier": "ED3925083",
                },
            },
            {
                "id": uuid7(),
                "reference_id": r,
                "identifier": {
                    "identifier_type": "other",
                    "other_identifier_name": "isbn",
                    "identifier": "978-3-16-148410-0",
                },
            },
        ],
        enhancements=[
            {
                "id": uuid7(),
                "reference_id": r,
                "created_at": utc_now(),
                "content": {
                    "enhancement_type": "annotation",
                    "annotations": [
                        {
                            "annotation_type": "boolean",
                            "scheme": "openalex:topic",
                            "label": "test_label",
                            "value": True,
                            "score": 0.95,
                            "data": {"foo": "bar"},
                        }
                    ],
                },
                "source": "test_source",
                "visibility": "public",
            },
            {
                "id": uuid7(),
                "reference_id": r,
                "created_at": utc_now(),
                "content": {
                    "enhancement_type": "location",
                    "locations": [
                        {
                            "landing_page_url": "https://example.com",
                        }
                    ],
                },
                "source": "test_source",
                "visibility": "public",
            },
            {
                "id": uuid7(),
                "reference_id": r,
                "created_at": utc_now(),
                "content": {
                    "enhancement_type": "bibliographic",
                    "title": " Sample reference Title with whitespace and a funny charactér ",
                    "authorship": [
                        {
                            "display_name": "bMiddle author",
                            "position": destiny_sdk.enhancements.AuthorPosition.MIDDLE,
                        },
                        {
                            "display_name": "aMiddlé author",
                            "position": destiny_sdk.enhancements.AuthorPosition.MIDDLE,
                        },
                        {
                            "display_name": "Last author",
                            "position": destiny_sdk.enhancements.AuthorPosition.LAST,
                        },
                        {
                            "display_name": "First author ",
                            "position": destiny_sdk.enhancements.AuthorPosition.FIRST,
                        },
                    ],
                    "publication_year": 2023,
                },
                "source": "test_source",
                "visibility": "public",
            },
            {
                "id": uuid7(),
                "reference_id": r,
                "created_at": utc_now(),
                "content": {
                    "enhancement_type": "raw",
                    "source_export_date": utc_now(),
                    "description": "nonsense",
                    "data": {"some": "data"},
                    "metadata": {},
                },
                "source": "test_source",
                "visibility": "public",
            },
        ],
        duplicate_decision={
            "reference_id": r,
            "duplicate_determination": "canonical",
            "active_decision": True,
        },
    )


@pytest.fixture
async def abstract_robot_automation() -> RobotAutomation:
    """
    Fixture to create a sample abstract robot automation.

    This query matches on references that have had a DOI identifier added and
    do not have an abstract enhancement.
    """
    return RobotAutomation(
        robot_id=uuid7(),
        query={
            "bool": {
                "must": [
                    {
                        "nested": {
                            "path": "changeset.identifiers",
                            "query": {
                                "term": {"changeset.identifiers.identifier_type": "doi"}
                            },
                        }
                    }
                ],
                "must_not": [
                    {
                        "nested": {
                            "path": "reference.enhancements",
                            "query": {
                                "term": {
                                    "reference.enhancements.content.enhancement_type": "abstract"
                                }
                            },
                        }
                    }
                ],
            }
        },
    )


@pytest.fixture
async def in_out_robot_automation() -> RobotAutomation:
    """
    Fixture to create a sample in-out robot automation.

    This query matches on changesets that add an abstract enhancement.
    """
    return RobotAutomation(
        robot_id=uuid7(),
        query={
            "bool": {
                "must": [
                    {
                        "nested": {
                            "path": "changeset.enhancements",
                            "query": {
                                "term": {
                                    "changeset.enhancements.content.enhancement_type": "abstract"
                                }
                            },
                        }
                    },
                ],
            }
        },
    )


@pytest.fixture
async def taxonomy_robot_automation() -> RobotAutomation:
    """
    Fixture to create a sample taxonomy robot automation.

    This query matches on changesets that add a positive in/out annotation enhancement.
    """
    return RobotAutomation(
        robot_id=uuid7(),
        query={
            "bool": {
                "must": [
                    {
                        "nested": {
                            "path": "changeset.enhancements.content.annotations",
                            "query": {
                                "bool": {
                                    "must": [
                                        {
                                            "term": {
                                                "changeset.enhancements.content.annotations.label": "in_destiny_domain"
                                            }
                                        },
                                        {
                                            "term": {
                                                "changeset.enhancements.content.annotations.annotation_type": "boolean"
                                            }
                                        },
                                        {
                                            "term": {
                                                "changeset.enhancements.content.annotations.value": True
                                            }
                                        },
                                    ]
                                }
                            },
                        }
                    },
                ],
            }
        },
    )


async def test_es_repository_cycle(
    es_reference_repository: ReferenceESRepository, reference: Reference
):
    """Test saving and getting a reference by primary key from Elasticsearch."""
    content = reference.enhancements[2].content  # type: ignore[index]
    assert isinstance(
        content, destiny_sdk.enhancements.BibliographicMetadataEnhancement
    )
    bibliographic_enhancement = content

    await es_reference_repository.add(to_indexable(reference))

    es_reference = await es_reference_repository.get_by_pk(reference.id)
    assert es_reference.id == reference.id
    assert es_reference.visibility == "public"

    # Check the ES projections themselves
    client = es_reference_repository._client  # noqa: SLF001
    await client.indices.refresh(
        index=es_reference_repository._persistence_cls.Index.name,  # noqa: SLF001
    )
    raw_es_reference = (
        await client.get(
            index=es_reference_repository._persistence_cls.Index.name,  # noqa: SLF001
            id=str(reference.id),
        )
    )["_source"]

    # Identifiers are stored in PostgreSQL only, not ES

    assert (
        raw_es_reference["publication_year"]
        == bibliographic_enhancement.publication_year  # type: ignore  # noqa: PGH003
    )
    assert (
        raw_es_reference["title"]
        == "Sample reference Title with whitespace and a funny charactér"
    )
    assert raw_es_reference["authors"] == [
        "First author",
        "aMiddlé author",
        "bMiddle author",
        "Last author",
    ]


async def test_es_repository_not_found(
    es_reference_repository: ReferenceESRepository,
):
    """Test that getting a non-existent reference raises an error."""
    with pytest.raises(ESNotFoundError):
        await es_reference_repository.get_by_pk(uuid7())


async def test_es_repository_update_existing(
    es_reference_repository: ReferenceESRepository, reference: Reference
):
    """Test updating an existing reference in Elasticsearch."""
    await es_reference_repository.add(to_indexable(reference))
    await test_es_repository_cycle(es_reference_repository, reference)

    # Modify the reference
    reference = reference.model_copy(
        update={"visibility": "restricted", "enhancements": []}
    )
    await es_reference_repository.add(to_indexable(reference))
    updated_reference = await es_reference_repository.get_by_pk(reference.id)

    assert updated_reference.id == reference.id
    assert updated_reference.visibility == "restricted"


async def test_add_bulk(
    es_reference_repository: ReferenceESRepository, reference: Reference
):
    """Test bulk adding multiple references."""
    ref_ids = []

    async def yield_reference() -> AsyncGenerator[ReferenceSearchProjection, None]:
        for _ in range(5):
            ref_ids.append(uuid7())
            yield to_indexable(
                reference.model_copy(update={"visibility": "public", "id": ref_ids[-1]})
            )

    await es_reference_repository.add_bulk(yield_reference())

    for ref_id in ref_ids:
        retrieved_ref = await es_reference_repository.get_by_pk(ref_id)
        assert retrieved_ref.visibility == "public"


async def test_robot_automation_percolation(
    es_robot_automation_repository: RobotAutomationESRepository,
    reference: Reference,
    abstract_robot_automation: RobotAutomation,
    in_out_robot_automation: RobotAutomation,
    taxonomy_robot_automation: RobotAutomation,
):
    """Test robot automation percolation."""
    # Seed repository
    await es_robot_automation_repository.add(abstract_robot_automation)
    await es_robot_automation_repository.add(in_out_robot_automation)
    await es_robot_automation_repository.add(taxonomy_robot_automation)

    # Build a bunch of reference/enhancement variants
    abstract_enhancement = Enhancement(
        id=uuid7(),
        reference_id=uuid7(),
        content={
            "enhancement_type": "abstract",
            "abstract": "This is a test abstract.",
            "process": "closed_api",
        },
        source="test_source",
        visibility="public",
    )
    positive_in_out_annotation_enhancement = Enhancement(
        id=uuid7(),
        reference_id=uuid7(),
        content={
            "enhancement_type": "annotation",
            "annotations": [
                {
                    "annotation_type": "boolean",
                    "scheme": "dummy-scheme",
                    "label": "in_destiny_domain",
                    "value": True,
                }
            ],
        },
        source="test_source",
        visibility="public",
    )
    negative_in_out_annotation_enhancement = Enhancement(
        id=uuid7(),
        reference_id=uuid7(),
        content={
            "enhancement_type": "annotation",
            "annotations": [
                {
                    "annotation_type": "boolean",
                    "scheme": "dummy-scheme",
                    "label": "in_destiny_domain",
                    "value": False,
                }
            ],
        },
        source="test_source",
        visibility="public",
    )
    reference_no_abstract = reference.model_copy()
    reference_with_abstract = reference.model_copy(
        update={
            "id": uuid7(),
            "enhancements": [*reference.enhancements, abstract_enhancement],  # type: ignore[misc]
        }
    )
    reference_no_abstract_no_doi = reference_no_abstract.model_copy(
        update={
            "id": uuid7(),
            "identifiers": [
                identifier
                for identifier in (reference_no_abstract.identifiers or [])
                if identifier.identifier.identifier_type != "doi"
            ],
        }
    )
    # Add the abstract enhancement to the reference with no abstract
    reference_no_abstract_in_domain = reference.model_copy(
        update={
            "id": uuid7(),
            "enhancements": [
                *reference.enhancements,
                positive_in_out_annotation_enhancement,
            ],  # type: ignore[misc]
        }
    )
    reference_with_abstract_in_domain = reference_with_abstract.model_copy(
        update={
            "id": uuid7(),
            "enhancements": [
                *reference_with_abstract.enhancements,
                positive_in_out_annotation_enhancement,
            ],  # type: ignore[misc]
        }
    )
    reference_with_abstract_out_of_domain = reference_with_abstract.model_copy(
        update={
            "id": uuid7(),
            "enhancements": [
                *reference_with_abstract.enhancements,
                negative_in_out_annotation_enhancement,
            ],  # type: ignore[misc]
        }
    )

    percolatable_documents: list[ReferenceWithChangeset] = [
        ReferenceWithChangeset(
            **reference_no_abstract.model_dump(), changeset=reference_no_abstract
        ),
        ReferenceWithChangeset(
            **reference_with_abstract.model_dump(),
            changeset=reference_with_abstract,
        ),
        ReferenceWithChangeset(
            **reference_no_abstract_no_doi.model_dump(),
            changeset=reference_no_abstract_no_doi,
        ),
        ReferenceWithChangeset(
            **reference_no_abstract_in_domain.model_dump(),
            changeset=reference_no_abstract_in_domain,
        ),
        ReferenceWithChangeset(
            **reference_with_abstract_in_domain.model_dump(),
            changeset=reference_with_abstract_in_domain,
        ),
        ReferenceWithChangeset(
            **reference_with_abstract_out_of_domain.model_dump(),
            changeset=reference_with_abstract_out_of_domain,
        ),
        ReferenceWithChangeset(
            id=abstract_enhancement.reference_id,
            changeset=Reference(enhancements=[abstract_enhancement]),
        ),
        ReferenceWithChangeset(
            id=positive_in_out_annotation_enhancement.reference_id,
            enhancements=[abstract_enhancement],
            changeset=Reference(enhancements=[positive_in_out_annotation_enhancement]),
        ),
        ReferenceWithChangeset(
            id=negative_in_out_annotation_enhancement.reference_id,
            enhancements=[abstract_enhancement],
            changeset=Reference(enhancements=[negative_in_out_annotation_enhancement]),
        ),
    ]

    # This is needed when running in quick succession to ensure the index is ready
    # for percolation.
    await es_robot_automation_repository._client.indices.refresh(  # noqa: SLF001
        index=es_robot_automation_repository._persistence_cls.Index.name,  # noqa: SLF001
    )

    results = await es_robot_automation_repository.percolate(
        percolatable_documents,
    )

    assert {result.robot_id for result in results} == {
        abstract_robot_automation.robot_id,
        in_out_robot_automation.robot_id,
        taxonomy_robot_automation.robot_id,
    }

    # Check each robot automation
    for result in results:
        if result.robot_id == abstract_robot_automation.robot_id:
            # Everything with a DOI and no abstract
            assert result.reference_ids == {
                reference_no_abstract.id,
                reference_no_abstract_in_domain.id,
            }
        elif result.robot_id == in_out_robot_automation.robot_id:
            # Everything with an abstract in the changeset
            assert result.reference_ids == {
                reference_with_abstract.id,
                reference_with_abstract_in_domain.id,
                reference_with_abstract_out_of_domain.id,
                abstract_enhancement.reference_id,
            }
        elif result.robot_id == taxonomy_robot_automation.robot_id:
            # Everything with a positive in/out annotation
            assert result.reference_ids == {
                reference_no_abstract_in_domain.id,
                reference_with_abstract_in_domain.id,
                positive_in_out_annotation_enhancement.reference_id,
            }
        else:
            msg = f"Unexpected robot ID: {result.robot_id}"
            raise ValueError(msg)


def _annotation_with_data(data: dict) -> dict:
    return {
        "enhancement_type": "annotation",
        "annotations": [
            {
                "annotation_type": "boolean",
                "scheme": "test",
                "label": "test",
                "value": True,
                "data": data,
            }
        ],
    }


@pytest.mark.parametrize(
    ("first_content", "second_content"),
    [
        pytest.param(
            {"enhancement_type": "bibliographic", "title": "Heat and health"},
            {"enhancement_type": "bibliographic", "title": "1911-04-06"},
            id="date-like-title",
        ),
        pytest.param(
            _annotation_with_data({"score": 1}),
            _annotation_with_data({"score": "high"}),
            id="number-and-string-annotation-data",
        ),
    ],
)
async def test_percolation_succeeds_when_unmapped_content_types_differ(
    es_robot_automation_repository: RobotAutomationESRepository,
    in_out_robot_automation: RobotAutomation,
    first_content: dict,
    second_content: dict,
):
    """Content no automation can query must not fail a multi-reference percolation."""
    await es_robot_automation_repository.add(in_out_robot_automation)
    await es_robot_automation_repository._client.indices.refresh(  # noqa: SLF001
        index=es_robot_automation_repository._persistence_cls.Index.name,  # noqa: SLF001
    )

    percolatable_documents = []
    for content in (first_content, second_content):
        reference_id = uuid7()
        abstract_enhancement = Enhancement(
            id=uuid7(),
            reference_id=reference_id,
            content={
                "enhancement_type": "abstract",
                "abstract": "This is a test abstract.",
                "process": "closed_api",
            },
            source="test_source",
            visibility="public",
        )
        conflicting_enhancement = Enhancement(
            id=uuid7(),
            reference_id=reference_id,
            content=content,
            source="test_source",
            visibility="public",
        )
        percolatable_documents.append(
            ReferenceWithChangeset(
                id=reference_id,
                enhancements=[conflicting_enhancement, abstract_enhancement],
                changeset=Reference(
                    id=reference_id,
                    enhancements=[conflicting_enhancement, abstract_enhancement],
                ),
            )
        )

    results = await es_robot_automation_repository.percolate(percolatable_documents)

    assert [(result.robot_id, result.reference_ids) for result in results] == [
        (
            in_out_robot_automation.robot_id,
            {document.id for document in percolatable_documents},
        )
    ]


async def test_canonical_candidate_search(
    es_reference_repository: ReferenceESRepository, reference: Reference
):
    """Test searching for candidate canonical references by fingerprint."""
    # Create two similar references that should match the fingerprint
    matching_ref1 = reference.model_copy(update={"id": uuid7()})

    # Similar reference with slight variations
    matching_ref2 = reference.model_copy(
        update={
            "id": uuid7(),
            "enhancements": [
                enhancement.model_copy(
                    update={
                        "id": uuid7(),
                        "reference_id": uuid7(),
                        "content": (
                            enhancement.content.model_copy(
                                update={
                                    "title": "Sample Reference Title with Whitespace",
                                }
                            )
                            if enhancement.content.enhancement_type
                            == EnhancementType.BIBLIOGRAPHIC
                            else enhancement.content
                        ),
                    }
                )
                for enhancement in (reference.enhancements or [])
            ],
        }
    )

    # Create a completely different reference that should not match
    non_matching_ref = reference.model_copy(
        update={
            "id": uuid7(),
            "enhancements": [
                enhancement.model_copy(
                    update={
                        "id": uuid7(),
                        "reference_id": uuid7(),
                        "content": (
                            enhancement.content.model_copy(
                                update={
                                    "title": "Completely Different Paper Title",
                                    "authorship": [
                                        Authorship(
                                            display_name="Different Author",
                                            position=AuthorPosition.FIRST,
                                        )
                                    ],
                                    "publication_year": 2020,
                                }
                            )
                            if enhancement.content.enhancement_type
                            == EnhancementType.BIBLIOGRAPHIC
                            else enhancement.content
                        ),
                    }
                )
                for enhancement in (reference.enhancements or [])
            ],
        }
    )

    # Add all references to the repository
    await es_reference_repository.add(to_indexable(matching_ref1))
    await es_reference_repository.add(to_indexable(matching_ref2))
    await es_reference_repository.add(to_indexable(non_matching_ref))

    await es_reference_repository._client.indices.refresh(  # noqa: SLF001
        index=es_reference_repository._persistence_cls.Index.name  # noqa: SLF001
    )

    matching_search_fields = (
        ReferenceSearchFieldsProjection.get_canonical_candidate_search_fields(
            matching_ref1
        )
    )

    # Test the search_for_candidate_canonicals method
    matching_query = build_candidate_canonical_search_query(
        matching_search_fields,
        scoring_config=DedupCandidateScoringConfig(),
        policy=resolve_retrieval_policy(RetrievalPolicyName.CURRENT_FUZZY_V1),
        reference_id=matching_ref1.id,
    )
    results = await es_reference_repository.search_for_candidate_canonicals(
        matching_query,
        k=100,
    )

    assert {hit.id for hit in results.hits} == {matching_ref2.id}
    assert results.total.value == 1
    assert results.took_ms >= 0

    non_matching_search_fields = (
        ReferenceSearchFieldsProjection.get_canonical_candidate_search_fields(
            non_matching_ref
        )
    )

    non_matching_query = build_candidate_canonical_search_query(
        non_matching_search_fields,
        scoring_config=DedupCandidateScoringConfig(),
        policy=resolve_retrieval_policy(RetrievalPolicyName.CURRENT_FUZZY_V1),
        reference_id=non_matching_ref.id,
    )
    results = await es_reference_repository.search_for_candidate_canonicals(
        non_matching_query,
        k=100,
    )
    assert not results.hits


def _reference_with_drifted_biblio(
    reference: Reference, ref_id: object, year: int
) -> Reference:
    """Copy the fixture reference with a shared drifted title/author and a set year."""
    return reference.model_copy(
        update={
            "id": ref_id,
            "enhancements": [
                enhancement.model_copy(
                    update={
                        "id": uuid7(),
                        "reference_id": ref_id,
                        "content": (
                            enhancement.content.model_copy(
                                update={
                                    "title": "Shared Drifted Title",
                                    "authorship": [
                                        Authorship(
                                            display_name="Jane Smith",
                                            position=AuthorPosition.FIRST,
                                        )
                                    ],
                                    "publication_year": year,
                                }
                            )
                            if enhancement.content.enhancement_type
                            == EnhancementType.BIBLIOGRAPHIC
                            else enhancement.content
                        ),
                    }
                )
                for enhancement in (reference.enhancements or [])
            ],
        }
    )


async def test_no_year_filter_returns_year_drifted_candidate(
    es_reference_repository: ReferenceESRepository, reference: Reference
):
    """NO_FILTER drops the ±1 year gate: a 10-year-drifted duplicate is returned."""
    query_ref = _reference_with_drifted_biblio(reference, uuid7(), 2000)
    drifted_target = _reference_with_drifted_biblio(reference, uuid7(), 2010)

    await es_reference_repository.add(to_indexable(query_ref))
    await es_reference_repository.add(to_indexable(drifted_target))
    await es_reference_repository._client.indices.refresh(  # noqa: SLF001
        index=es_reference_repository._persistence_cls.Index.name  # noqa: SLF001
    )

    search_fields = (
        ReferenceSearchFieldsProjection.get_canonical_candidate_search_fields(query_ref)
    )

    hard_query = build_candidate_canonical_search_query(
        search_fields,
        scoring_config=DedupCandidateScoringConfig(),
        policy=resolve_retrieval_policy(RetrievalPolicyName.CURRENT_FUZZY_V1),
        reference_id=query_ref.id,
    )
    unfiltered_query = build_candidate_canonical_search_query(
        search_fields,
        scoring_config=DedupCandidateScoringConfig(),
        policy=resolve_retrieval_policy(RetrievalPolicyName.NO_YEAR_FILTER_V1),
        reference_id=query_ref.id,
    )
    hard = await es_reference_repository.search_for_candidate_canonicals(
        hard_query,
        k=100,
    )
    unfiltered = await es_reference_repository.search_for_candidate_canonicals(
        unfiltered_query,
        k=100,
    )

    hard_ids = {hit.id for hit in hard.hits}
    unfiltered_ids = {hit.id for hit in unfiltered.hits}
    assert drifted_target.id not in hard_ids
    assert drifted_target.id in unfiltered_ids
    # Tiny index: removing the year gate strictly widens eligibility.
    assert unfiltered.total.value >= hard.total.value


async def test_soft_year_decay_returns_and_reranks_year_drifted_candidate(
    es_reference_repository: ReferenceESRepository, reference: Reference
):
    """SOFT_DECAY preserves recall while preferring closer publication years."""
    query_ref = _reference_with_drifted_biblio(reference, uuid7(), 2000)
    near_target = _reference_with_drifted_biblio(reference, uuid7(), 2001)
    far_target = _reference_with_drifted_biblio(reference, uuid7(), 2010)

    await es_reference_repository.add(to_indexable(query_ref))
    await es_reference_repository.add(to_indexable(near_target))
    await es_reference_repository.add(to_indexable(far_target))
    await es_reference_repository._client.indices.refresh(  # noqa: SLF001
        index=es_reference_repository._persistence_cls.Index.name  # noqa: SLF001
    )

    search_fields = (
        ReferenceSearchFieldsProjection.get_canonical_candidate_search_fields(query_ref)
    )
    no_filter_query = build_candidate_canonical_search_query(
        search_fields,
        scoring_config=DedupCandidateScoringConfig(),
        policy=resolve_retrieval_policy(RetrievalPolicyName.NO_YEAR_FILTER_V1),
        reference_id=query_ref.id,
    )
    soft_query = build_candidate_canonical_search_query(
        search_fields,
        scoring_config=DedupCandidateScoringConfig(),
        policy=resolve_retrieval_policy(RetrievalPolicyName.SOFT_YEAR_DECAY_V1),
        reference_id=query_ref.id,
    )
    no_filter = await es_reference_repository.search_for_candidate_canonicals(
        no_filter_query, k=100
    )
    soft = await es_reference_repository.search_for_candidate_canonicals(
        soft_query, k=100
    )

    soft_ranks = {hit.id: rank for rank, hit in enumerate(soft.hits)}
    # Recall: soft decay filters nothing; the far-year duplicate is still returned.
    assert far_target.id in soft_ranks
    assert near_target.id in soft_ranks
    # Same matching set as no_year_filter_v1: decay only reranks.
    assert soft.total.value == no_filter.total.value
    # Proximity bonus: the near-year duplicate outranks the far-year one.
    assert soft_ranks[near_target.id] < soft_ranks[far_target.id]


def _reference_with_title(reference: Reference, title: str) -> Reference:
    """Copy the fixture reference with a fresh id, a set title and a fixed author."""
    ref_id = uuid7()
    return reference.model_copy(
        update={
            "id": ref_id,
            "enhancements": [
                enhancement.model_copy(
                    update={
                        "id": uuid7(),
                        "reference_id": ref_id,
                        "content": (
                            enhancement.content.model_copy(
                                update={
                                    "title": title,
                                    "authorship": [
                                        Authorship(
                                            display_name="Jane Smith",
                                            position=AuthorPosition.FIRST,
                                        )
                                    ],
                                    "publication_year": 2000,
                                }
                            )
                            if enhancement.content.enhancement_type
                            == EnhancementType.BIBLIOGRAPHIC
                            else enhancement.content
                        ),
                    }
                )
                for enhancement in (reference.enhancements or [])
            ],
        }
    )


@pytest.mark.parametrize(
    ("query_title", "matching", "not_matching"),
    [
        pytest.param(
            "Alpha Beta",
            ["Alpha Beta Omega"],
            ["Alpha Omega"],
            id="two words need both",
        ),
        pytest.param(
            "Alpha Beta Gamma",
            ["Alpha Beta Omega"],
            ["Alpha Omega Psi"],
            id="three words need two",
        ),
        pytest.param(
            "Alpha Beta Gamma Delta",
            ["Alpha Beta Gamma Omega"],
            ["Alpha Beta Omega Psi"],
            id="four words need three",
        ),
        pytest.param(
            "Alpha Beta Gamma Delta Epsilon",
            ["Alpha Beta Gamma Omega"],
            ["Alpha Beta Omega Psi"],
            id="five words need three",
        ),
        pytest.param(
            "Alpha Beta Gamma Delta Epsilon Zeta",
            ["Alpha Beta Gamma Omega"],
            ["Alpha Beta Omega Psi"],
            id="six words need half",
        ),
        pytest.param(
            "March of Dimes",
            ["March of Dimes"],
            ["History of Medicine"],
            id="a stopword cannot satisfy the threshold",
        ),
        pytest.param(
            "in-vitro and in-vivo",
            ["Vitro vivo comparison"],
            ["An in vitro study"],
            id="a hyphenated stopword cannot satisfy the threshold",
        ),
        pytest.param(
            "Mujeres y niños de la plazuela de la Cruz",
            ["Mujeres de la plazuela"],
            ["Historia de la casa"],
            id="a repeated word counts once",
        ),
    ],
)
async def test_candidate_selection_v2_title_threshold(
    es_reference_repository: ReferenceESRepository,
    reference: Reference,
    query_title: str,
    matching: list[str],
    not_matching: list[str],
):
    """The tiered threshold and query normalisation hold against a real index."""
    stored = {
        title: _reference_with_title(reference, title)
        for title in [*matching, *not_matching]
    }
    for stored_reference in stored.values():
        await es_reference_repository.add(to_indexable(stored_reference))
    await es_reference_repository._client.indices.refresh(  # noqa: SLF001
        index=es_reference_repository._persistence_cls.Index.name  # noqa: SLF001
    )

    query_reference = _reference_with_title(reference, query_title)
    policy = resolve_retrieval_policy(RetrievalPolicyName.CANDIDATE_SELECTION_V2)
    fields = ReferenceSearchFieldsProjection.get_canonical_candidate_search_fields(
        query_reference
    )
    terms = await es_reference_repository.analyze_title(
        fields.title or "", filters=policy.title_query_filters
    )
    query = build_candidate_canonical_search_query(
        fields.model_copy(update={"title": " ".join(terms)}),
        scoring_config=DedupCandidateScoringConfig(),
        policy=policy,
        reference_id=query_reference.id,
    )
    results = await es_reference_repository.search_for_candidate_canonicals(
        query, k=100
    )

    returned = {hit.id for hit in results.hits}
    assert returned == {stored[title].id for title in matching}


async def test_the_document_cap_stops_a_search_on_a_real_index(
    es_reference_repository: ReferenceESRepository, reference: Reference
):
    """
    A capped search is refused rather than returned as a candidate set.

    The server-side timeout is only checked between units of work, so a tiny index
    finishes before it can fire; that bound is covered by the unit tests.
    """
    for i in range(5):
        await es_reference_repository.add(
            to_indexable(_reference_with_title(reference, f"Shared title {i}"))
        )
    await es_reference_repository._client.indices.refresh(  # noqa: SLF001
        index=es_reference_repository._persistence_cls.Index.name  # noqa: SLF001
    )

    query_reference = _reference_with_title(reference, "Shared title")
    policy = resolve_retrieval_policy(RetrievalPolicyName.CANDIDATE_SELECTION_V2)
    query = build_candidate_canonical_search_query(
        ReferenceSearchFieldsProjection.get_canonical_candidate_search_fields(
            query_reference
        ),
        scoring_config=DedupCandidateScoringConfig(),
        policy=policy,
        reference_id=query_reference.id,
    )

    with pytest.raises(CandidateSearchTruncatedError) as raised:
        await es_reference_repository.search_for_candidate_canonicals(
            query, k=10, terminate_after=1
        )
    assert raised.value.bound == "terminate_after"

    complete = await es_reference_repository.search_for_candidate_canonicals(
        query, k=10, terminate_after=1_000
    )
    assert len(complete.hits) == 5


V2_FILTERS = ("lowercase", "stop", "unique")


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # Stopwords cannot count towards the threshold.
        ("March of Dimes", ["march", "dimes"]),
        (
            "The Significance of the Transfiguration for Hesychasm",
            ["significance", "transfiguration", "hesychasm"],
        ),
        # Hyphens split as in the index, so a stopword inside a compound goes too.
        ("in-vitro and in-vivo", ["vitro", "vivo"]),
        ("State-of-the-art methods", ["state", "art", "methods"]),
        # Repeated words count once.
        (
            "Mujeres y niños de la plazuela de la Cruz",
            ["mujeres", "y", "niños", "de", "la", "plazuela", "cruz"],
        ),
        ("Water, Water, Everywhere", ["water", "everywhere"]),
        # What the tokenizer keeps whole stays whole.
        ("Kermit's Song", ["kermit's", "song"]),
        ('צה"ל ומשרד הביטחון', ['צה"ל', "ומשרד", "הביטחון"]),
        ("Col·lagen i elastina", ["col·lagen", "i", "elastina"]),
        ("Inter\u00adnational Trade", ["inter\u00adnational", "trade"]),
        ("U.S.A. trade at 1,000 ports", ["u.s.a", "trade", "1,000", "ports"]),
        ("Nanostructured N-doped TiO2", ["nanostructured", "n", "doped", "tio2"]),
        # Nothing left means not searchable by title.
        ("To Be or Not", []),
    ],
)
async def test_v2_title_analysis_matches_the_index_and_is_stable(
    es_reference_repository: ReferenceESRepository, title: str, expected: list[str]
):
    """The cluster normalises the title; re-analysing the result changes nothing."""
    terms = await es_reference_repository.analyze_title(title, filters=V2_FILTERS)
    assert terms == expected
    # The match query re-tokenises what we send, so the terms must survive it.
    again = await es_reference_repository.analyze_title(
        " ".join(terms), filters=V2_FILTERS
    )
    assert again == terms


async def test_robot_automation_rule_percolation(
    es_client: AsyncElasticsearch, reference: Reference
):
    """Test projected references and changesets match rules in the rule index."""
    concept = "https://vocab.example.org/a/C1"
    vocabulary = "https://vocab.example.org/a/v1"
    annotation = "inclusion:destiny/destiny"
    rules = {
        "added_annotation_with_abstract_and_doi": {
            "bool": {
                "filter": [
                    {"term": {"reference.enhancement_types": "abstract"}},
                    {"term": {"reference.identifier_types": "doi"}},
                    {"term": {"added.annotations": annotation}},
                ]
            }
        },
        "added_concept": {"term": {"added.linked_data_concepts": concept}},
        "added_vocabulary": {"term": {"added.linked_data_vocabularies": vocabulary}},
        "removed_abstract_text": {
            "query_string": {"query": "potato", "fields": ["removed.abstract"]}
        },
        "removed_annotation": {"term": {"removed.annotations": annotation}},
    }
    index = RobotAutomationRulePercolationDocument.Index.name
    for rule_id, query in rules.items():
        await es_client.index(index=index, id=rule_id, document={"query": query})
    await es_client.indices.refresh(index=index)

    abstract = EnhancementFactory.build(
        content=AbstractContentEnhancementFactory.build(abstract="About a potato.")
    )
    added = [
        EnhancementFactory.build(
            content=AnnotationEnhancementFactory.build(
                annotations=[
                    BooleanAnnotationFactory.build(
                        scheme="inclusion:destiny", label="destiny", value=True
                    )
                ]
            )
        ),
        EnhancementFactory.build(
            content=LinkedDataEnhancementFactory.build(vocabulary_uri=vocabulary)
        ),
    ]
    linked_data = LinkedDataProjection(concepts={concept})

    def project(
        enhancements: list[Enhancement],
        linked_data_projection: LinkedDataProjection | None = None,
    ) -> RobotAutomationRuleFields:
        return RobotAutomationRuleFields.from_rule_fields(
            RobotAutomationRuleFieldsProjection.get_from_reference(
                ReferenceFactory.build(
                    identifiers=reference.identifiers, enhancements=enhancements
                )
            ),
            linked_data_projection,
        )

    document = RobotAutomationRulePercolationDocument(
        reference=project([abstract, *added], linked_data),
        added=project(added, linked_data),
        removed=project([abstract]),
    )
    results = await es_client.search(
        index=index,
        query={"percolate": {"field": "query", "document": document.to_dict()}},
    )

    assert {hit["_id"] for hit in results["hits"]["hits"]} == rules.keys() - {
        "removed_annotation"
    }
