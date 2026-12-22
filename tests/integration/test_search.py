"""Integration tests for search API with complex query string scenarios."""

from collections.abc import AsyncGenerator, Callable
from typing import TYPE_CHECKING
from uuid import UUID, uuid7

import pytest
from elasticsearch import AsyncElasticsearch
from elasticsearch.helpers import async_bulk
from fastapi import FastAPI, status
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.exception_handlers import (
    es_exception_handler,
    parse_error_exception_handler,
)
from app.core.exceptions import ESQueryError, ParseError
from app.domain.references import routes as references
from app.domain.references.models.es import ReferenceDocument
from app.domain.references.models.models import SearchQuery, Visibility
from app.domain.references.models.sql import Reference as SQLReference
from app.domain.references.repository import (
    ReferenceESRepository,
    ReferenceSQLRepository,
)
from app.domain.references.services.search_service import SearchService
from tests.factories import (
    AbstractContentEnhancementFactory,
    AnnotationEnhancementFactory,
    BibliographicMetadataEnhancementFactory,
    BooleanAnnotationFactory,
    EnhancementFactory,
    ReferenceFactory,
    to_indexable,
)

if TYPE_CHECKING:
    from app.domain.references.models.models import Reference

pytestmark = pytest.mark.usefixtures("session")


def get_bibliographic_content(ref: dict) -> dict:
    """Find bibliographic enhancement content from a reference response."""
    for enh in ref["enhancements"]:
        if enh["content"]["enhancement_type"] == "bibliographic":
            return enh["content"]
    msg = "No bibliographic enhancement found"
    raise ValueError(msg)


@pytest.fixture
def app() -> FastAPI:
    """Create a FastAPI application instance for testing."""
    app = FastAPI(
        exception_handlers={
            ESQueryError: es_exception_handler,
            ParseError: parse_error_exception_handler,
        }
    )
    app.include_router(references.reference_router, prefix="/v1")
    return app


@pytest.fixture
async def client(
    app: FastAPI,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> AsyncGenerator[AsyncClient, None]:
    """Create a test client for the FastAPI application."""
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client


@pytest.fixture
async def search_references(es_client: AsyncElasticsearch, session: AsyncSession):
    """Create and index test references with various metadata and annotations."""
    references = [
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="Machine Learning in Climate Science",
                        publication_year=2023,
                    )
                ),
                EnhancementFactory.build(
                    content=AbstractContentEnhancementFactory.build(
                        abstract=(
                            "This study explores the application of neural networks "
                            "for predicting climate patterns and analyzing "
                            "temperature data."
                        )
                    )
                ),
                EnhancementFactory.build(
                    content=AnnotationEnhancementFactory.build(
                        annotations=[
                            BooleanAnnotationFactory.build(
                                scheme="inclusion:destiny",
                                label="relevant",
                                value=True,
                                score=0.95,
                            )
                        ]
                    )
                ),
            ]
        ),
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="Deep Learning for Medical Diagnosis",
                        publication_year=2022,
                    )
                ),
                EnhancementFactory.build(
                    content=AbstractContentEnhancementFactory.build(
                        abstract=(
                            "We present a comprehensive framework using convolutional "
                            "neural networks to detect diseases from medical imaging."
                        )
                    )
                ),
                EnhancementFactory.build(
                    content=AnnotationEnhancementFactory.build(
                        annotations=[
                            BooleanAnnotationFactory.build(
                                scheme="inclusion:destiny",
                                value=False,
                                score=0.3,
                            ),
                            BooleanAnnotationFactory.build(
                                scheme="classifier:taxonomy",
                                label="Outcomes/Mortality",
                                value=True,
                            ),
                        ]
                    )
                ),
            ]
        ),
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="Climate Change Impact on Agriculture",
                        publication_year=2021,
                    )
                ),
                EnhancementFactory.build(
                    content=AbstractContentEnhancementFactory.build(
                        abstract=(
                            "Analysis of agricultural productivity under changing "
                            "climate conditions with focus on crop yields."
                        )
                    )
                ),
                EnhancementFactory.build(
                    content=AnnotationEnhancementFactory.build(
                        annotations=[
                            BooleanAnnotationFactory.build(
                                scheme="inclusion:destiny",
                                value=True,
                                score=0.88,
                            ),
                            BooleanAnnotationFactory.build(
                                scheme="classifier:taxonomy",
                                label="Outcomes/Economic",
                                value=True,
                            ),
                        ]
                    )
                ),
            ]
        ),
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="Neural Networks in Healthcare",
                        publication_year=2020,
                    )
                )
            ]
        ),
    ]

    # Add extra references for pagination testing
    references.extend(
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title=f"Pagination Test Paper {i}",
                        publication_year=2019,
                    )
                )
            ]
        )
        for i in range(25)
    )

    es_repository = ReferenceESRepository(es_client)
    sql_repository = ReferenceSQLRepository(session)
    for reference in references:
        await es_repository.add(to_indexable(reference))
        await sql_repository.merge(reference)
    await session.commit()
    await es_client.indices.refresh(index="reference")
    return references


@pytest.mark.parametrize(
    ("params", "expected_count", "validation_fn"),
    [
        # Boolean operators
        (
            {"q": "(title:Machine OR title:Deep) AND title:Learning"},
            2,
            lambda refs: all(
                "Learning" in get_bibliographic_content(ref)["title"] for ref in refs
            ),
        ),
        # Wildcard with year filter and sorting
        (
            {
                "q": "title:Climat*",
                "start_year": 2020,
                "end_year": 2023,
                "sort": ["-publication_year"],
            },
            2,
            lambda refs: (
                get_bibliographic_content(refs[0])["publication_year"]
                > get_bibliographic_content(refs[1])["publication_year"]
            ),
        ),
        # Fuzzy matching with NOT
        (
            {"q": "title:Lerning~1 NOT title:Climate"},
            1,
            lambda refs: "Medical" in get_bibliographic_content(refs[0])["title"],
        ),
        # Annotation filter: inclusion true with score threshold and sort by score
        (
            {
                "q": "title:*",
                "annotation": ["inclusion:destiny@0.8"],
                "sort": ["-inclusion_destiny"],
            },
            2,
            lambda refs: (
                get_bibliographic_content(refs[0])["title"]
                == "Machine Learning in Climate Science"
            ),
        ),
        # Annotation filter: specific taxonomy label
        (
            {
                "q": "*",
                "annotation": ["classifier:taxonomy/Outcomes/Economic"],
            },
            1,
            lambda refs: "Climate" in get_bibliographic_content(refs[0])["title"],
        ),
        # Query with year range and annotation filter
        (
            {
                "q": "title:Learning",
                "start_year": 2022,
                "annotation": ["inclusion:destiny@0.9"],
            },
            1,
            lambda refs: "Machine" in get_bibliographic_content(refs[0])["title"],
        ),
        # Combined title and abstract search
        (
            {"q": "title:Climate AND abstract:agricultural"},
            1,
            lambda refs: ("Agriculture" in get_bibliographic_content(refs[0])["title"]),
        ),
    ],
)
async def test_query_string_with_filters(
    client: AsyncClient,
    search_references: list,  # noqa: ARG001
    params: dict,
    expected_count: int,
    validation_fn: Callable,
) -> None:
    """Test query string searches with various filters and annotations."""
    response = await client.get("/v1/references/search/", params=params)

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["total"]["count"] == expected_count
    if expected_count > 0:
        assert validation_fn(data["references"])


async def test_pagination(
    client: AsyncClient,
    search_references: list,  # noqa: ARG001
) -> None:
    """Test pagination with query string search."""
    # Search for pagination test papers (25 total)
    response = await client.get(
        "/v1/references/search/",
        params={"q": "title:Pagination", "page": 1},
    )
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["total"]["count"] == 25
    assert data["page"]["number"] == 1
    assert data["page"]["count"] == 20
    assert data["page"]["max_result_window"] == 10_000

    # Get second page
    response = await client.get(
        "/v1/references/search/",
        params={"q": "title:Pagination", "page": 2},
    )
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["page"]["number"] == 2
    assert data["page"]["count"] == 5
    assert data["page"]["max_result_window"] == 10_000


async def test_pagination_with_page_size(
    client: AsyncClient,
    search_references: list,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paging at a custom size visits every match in the window once."""
    # 25 references match; the last page straddles the window.
    monkeypatch.setattr(SearchService, "MAX_RESULT_WINDOW", 24)
    seen = []
    for page, expected_count in ((1, 10), (2, 10), (3, 4)):
        response = await client.get(
            "/v1/references/search/",
            params={"q": "title:Pagination", "page": page, "page_size": 10},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["page"]["count"] == expected_count
        seen += [reference["id"] for reference in data["references"]]

    assert len(seen) == len(set(seen)) == 24


async def test_exact_search_totals_above_result_window(
    client: AsyncClient,
    es_client: AsyncElasticsearch,
    session: AsyncSession,
) -> None:
    """Search, id and map totals agree above 10,000 while retrieval stays capped."""
    # The corpus must exceed 10,000 to be meaningful: that is Elasticsearch's own
    # counting threshold, which `track_total_hits` lifts, not our result window.
    ids = [uuid7() for _ in range(10_003)]
    await session.execute(
        insert(SQLReference),
        [{"id": id_, "visibility": Visibility.PUBLIC} for id_ in ids],
    )
    await session.commit()
    await async_bulk(
        es_client,
        (
            {
                "_index": ReferenceDocument.Index.name,
                "_id": str(id_),
                "_source": {
                    "id": str(id_),
                    "visibility": Visibility.PUBLIC,
                    "title": "control" if i == 10_002 else "exacttotal",
                    "linked_data_countries": ["US" if i == 10_001 else "KE"],
                    "linked_data_country_wb_regions": ["SSF"],
                },
            }
            for i, id_ in enumerate(ids)
        ),
        refresh=True,
    )

    # Two sentinels sit in that corpus: one titled "control" and one in US. The
    # filtered query must miss both, so an exact total cannot just be the index size.
    for params, expected_total in (
        ({"q": "*"}, 10_003),
        ({"q": "title:exacttotal", "country": "KE"}, 10_001),
    ):
        expected = {"count": expected_total, "is_lower_bound": False}
        for page in (1, 500):
            response = await client.get(
                "/v1/references/search/", params={**params, "page": page}
            )
            assert response.status_code == status.HTTP_200_OK, response.text
            body = response.json()
            assert body["total"] == expected
            assert body["page"] == {
                "number": page,
                "count": 20,
                "max_result_window": 10_000,
            }
            assert len(body["references"]) == 20

        response = await client.get("/v1/references/search/ids/", params=params)
        assert response.status_code == status.HTTP_200_OK, response.text
        assert response.json()["total"] == expected
        assert len(response.json()["reference_ids"]) == 10_000

        response = await client.get(
            "/v1/references/search/cross-facets/",
            params={**params, "axes": ["countries", "country_wb_regions"]},
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        assert response.json()["totals"]["search"] == expected


async def test_empty_search_results(
    client: AsyncClient,
    search_references: list,  # noqa: ARG001
) -> None:
    """Test that search returning no results returns empty list, not error."""
    response = await client.get(
        "/v1/references/search/",
        params={"q": "title:nonexistent_term_xyz123"},
    )
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["total"]["count"] == 0
    assert data["page"]["max_result_window"] == 10_000
    assert data["references"] == []


@pytest.mark.parametrize(
    ("params", "expected_status"),
    [
        # Syntax error
        ({"q": "(unbalanced parentheses"}, status.HTTP_400_BAD_REQUEST),
        # Invalid sort field (text type)
        ({"q": "foo", "sort": ["title"]}, status.HTTP_400_BAD_REQUEST),
    ],
)
async def test_query_string_error_handling(
    client: AsyncClient,
    search_references: list,  # noqa: ARG001
    params: dict,
    expected_status: int,
) -> None:
    """Test error handling for malformed queries."""
    response = await client.get("/v1/references/search/", params=params)
    assert response.status_code == expected_status


@pytest.fixture
async def cross_field_references(es_client: AsyncElasticsearch, session: AsyncSession):
    """Create references with search terms split across title and abstract fields."""
    references = [
        # "george" in title, "harrison" in abstract
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="George Studies in Modern Science",
                        publication_year=2023,
                    )
                ),
                EnhancementFactory.build(
                    content=AbstractContentEnhancementFactory.build(
                        abstract=(
                            "This research was conducted by Harrison and colleagues."
                        )
                    )
                ),
            ]
        ),
        # Both terms in title
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="George Harrison Biography",
                        publication_year=2022,
                    )
                ),
                EnhancementFactory.build(
                    content=AbstractContentEnhancementFactory.build(
                        abstract="A study of musical history and cultural impact."
                    )
                ),
            ]
        ),
        # Only "george" present (should not match AND query)
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="George Washington Papers",
                        publication_year=2021,
                    )
                ),
                EnhancementFactory.build(
                    content=AbstractContentEnhancementFactory.build(
                        abstract="Historical documents and correspondence."
                    )
                ),
            ]
        ),
    ]

    es_repository = ReferenceESRepository(es_client)
    sql_repository = ReferenceSQLRepository(session)
    for reference in references:
        await es_repository.add(to_indexable(reference))
        await sql_repository.merge(reference)
    await session.commit()
    await es_client.indices.refresh(index="reference")
    return references


async def test_cross_field_and_query(
    client: AsyncClient,
    cross_field_references: list,  # noqa: ARG001
) -> None:
    """
    Test that explicit AND matches terms split across fields.

    Query "george AND harrison" expands to:
        (title:george OR abstract:george) AND (title:harrison OR abstract:harrison)
    """
    response = await client.get(
        "/v1/references/search/",
        params={"q": "george AND harrison"},
    )

    assert response.status_code == status.HTTP_200_OK
    data = response.json()

    assert data["total"]["count"] == 2

    titles = {get_bibliographic_content(ref)["title"] for ref in data["references"]}
    assert titles == {"George Studies in Modern Science", "George Harrison Biography"}


async def test_same_field_and_query(
    client: AsyncClient,
    cross_field_references: list,  # noqa: ARG001
) -> None:
    """Control test: AND query works when both terms are in the same field."""
    response = await client.get(
        "/v1/references/search/",
        params={"q": "title:(george AND harrison)"},
    )

    assert response.status_code == status.HTTP_200_OK
    data = response.json()

    assert data["total"]["count"] == 1
    title = get_bibliographic_content(data["references"][0])["title"]
    assert "George Harrison" in title


CONCEPT_A = "https://vocab.evidence-repository.org/scheme/C00001"
CONCEPT_B = "https://vocab.evidence-repository.org/scheme/C00002"
CONCEPT_C = "https://vocab.evidence-repository.org/scheme/C00003"


@pytest.fixture
async def concept_references(
    es_client: AsyncElasticsearch,
    session: AsyncSession,
) -> dict[str, str]:
    """
    Index references carrying distinct linked-data concepts.

    Returns a mapping from a human-readable handle to the reference id (as str),
    so tests can refer to "ref_A_only", "ref_AB", "ref_C", etc.
    """
    handles_to_concepts: dict[str, list[str]] = {
        "ref_A_only": [CONCEPT_A],
        "ref_B_only": [CONCEPT_B],
        "ref_AB": [CONCEPT_A, CONCEPT_B],
        "ref_C": [CONCEPT_C],
        "ref_none": [],
    }
    refs: dict[str, Reference] = {
        handle: ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title=f"Concept fixture {handle}",
                        publication_year=2024,
                    )
                )
            ]
        )
        for handle in handles_to_concepts
    }
    es_repository = ReferenceESRepository(es_client)
    sql_repository = ReferenceSQLRepository(session)
    for handle, reference in refs.items():
        await es_repository.add(
            to_indexable(
                reference,
                linked_data_concepts=handles_to_concepts[handle],
            )
        )
        await sql_repository.merge(reference)
    await session.commit()
    await es_client.indices.refresh(index="reference")
    return {handle: str(refs[handle].id) for handle in refs}


@pytest.mark.parametrize(
    ("params", "expected_handles"),
    [
        # Single concept matches the references carrying it
        (
            {"q": "title:Concept", "concept": [CONCEPT_A]},
            {"ref_A_only", "ref_AB"},
        ),
        # OR within one param: any of the listed URIs (comma-separated)
        (
            {"q": "title:Concept", "concept": [f"{CONCEPT_A},{CONCEPT_B}"]},
            {"ref_A_only", "ref_B_only", "ref_AB"},
        ),
        # AND across params: must match both
        (
            {"q": "title:Concept", "concept": [CONCEPT_A, CONCEPT_B]},
            {"ref_AB"},
        ),
        # OR within a param ANDed with a second param
        (
            {
                "q": "title:Concept",
                "concept": [f"{CONCEPT_A},{CONCEPT_B}", CONCEPT_C],
            },
            set(),  # nothing has C plus A-or-B
        ),
        # No concept filter — all five fixture refs
        (
            {"q": "title:Concept"},
            {"ref_A_only", "ref_B_only", "ref_AB", "ref_C", "ref_none"},
        ),
    ],
)
async def test_concept_filter(
    client: AsyncClient,
    concept_references: dict[str, str],
    params: dict,
    expected_handles: set[str],
) -> None:
    """Concept filter is OR within a parameter and AND across parameters."""
    response = await client.get("/v1/references/search/", params=params)
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    expected_ids = {concept_references[handle] for handle in expected_handles}
    actual_ids = {ref["id"] for ref in data["references"]}
    assert actual_ids == expected_ids
    assert data["total"]["count"] == len(expected_ids)


async def test_concept_filter_empty_uri_returns_400(
    client: AsyncClient,
    concept_references: dict[str, str],  # noqa: ARG001
) -> None:
    """A blank URI in a concept filter (e.g. trailing comma) is rejected."""
    response = await client.get(
        "/v1/references/search/",
        params={"q": "title:Concept", "concept": [f"{CONCEPT_A},"]},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


async def _wipe_and_index(
    es_client: AsyncElasticsearch, references: list["Reference"]
) -> ReferenceESRepository:
    """Wipe the index and re-add ``references`` in the given order."""
    await es_client.delete_by_query(
        index="reference", body={"query": {"match_all": {}}}, conflicts="proceed"
    )
    await es_client.indices.refresh(index="reference")
    repository = ReferenceESRepository(es_client)
    for reference in references:
        await repository.add(to_indexable(reference))
    await es_client.indices.refresh(index="reference")
    return repository


async def _reindex_and_search(
    es_client: AsyncElasticsearch, references: list["Reference"]
) -> list[UUID]:
    """Wipe, re-add references in order, return hit ids for an all-tied sort."""
    repository = await _wipe_and_index(es_client, references)
    result = await repository.search(
        SearchQuery(query_string="*"), page_size=50, sort=["-publication_year"]
    )
    return [hit.id for hit in result.hits]


async def test_tied_sort_is_stable_across_doc_layouts(
    es_client: AsyncElasticsearch,
) -> None:
    """
    Tie-broken results order identically regardless of ``_doc`` layout.

    Ensures that insertion order does not affect sort. ES uses metadata magic
    under the hood to tiebreak, but across replicas this can lead to different
    sorting behaviour.
    """
    references = [
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        publication_year=2020
                    )
                )
            ]
        )
        for _ in range(8)
    ]
    descending = sorted(references, key=lambda reference: reference.id, reverse=True)

    order_a = await _reindex_and_search(es_client, descending)
    order_b = await _reindex_and_search(es_client, list(reversed(descending)))

    assert order_a == order_b
    assert order_a == [reference.id for reference in descending]


async def test_relevance_pagination_is_stable_and_non_overlapping(
    es_client: AsyncElasticsearch,
) -> None:
    """
    Default relevance sort paginates deterministically when scores tie.

    Every reference shares an identical title, so a title query scores them
    equally and ordering rests entirely on the id tiebreaker. Requesting the
    same page twice must return the same ids, and consecutive pages must not
    overlap.
    """
    references = [
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="identicaltitletoken"
                    )
                )
            ]
        )
        for _ in range(8)
    ]
    repository = await _wipe_and_index(es_client, references)

    async def fetch_page(page: int) -> list[UUID]:
        result = await repository.search(
            SearchQuery(query_string="title:identicaltitletoken"),
            page=page,
            page_size=3,
        )
        return [hit.id for hit in result.hits]

    page_1_first = await fetch_page(1)
    page_2_first = await fetch_page(2)
    page_1_second = await fetch_page(1)
    page_2_second = await fetch_page(2)

    # Identical requests return identical pages.
    assert page_1_first == page_1_second
    assert page_2_first == page_2_second

    # Consecutive pages do not overlap...
    assert set(page_1_first).isdisjoint(page_2_first)

    # ...and together they follow the descending-id tiebreaker.
    expected = sorted((r.id for r in references), reverse=True)
    assert page_1_first + page_2_first == expected[:6]


async def test_search_tolerates_index_without_id_mapping(
    es_client: AsyncElasticsearch,
) -> None:
    """
    Search succeeds against an index that predates the sortable ``id`` field.

    This simulates a pre-migration scenario where the ``id`` field was not yet mapped,
    and can optionally be removed later.
    """
    # Replace the fully-mapped test index with one lacking the `id` field.
    for index in await es_client.indices.get(index="reference*"):
        await es_client.indices.delete(index=index)
    await es_client.indices.create(
        index="reference",
        mappings={
            "properties": {
                "title": {"type": "text"},
                "abstract": {"type": "text"},
            }
        },
    )
    for _ in range(5):
        await es_client.index(
            index="reference",
            id=str(uuid7()),
            document={"title": "premigration", "abstract": "doc"},
        )
    await es_client.indices.refresh(index="reference")

    repository = ReferenceESRepository(es_client)
    # Without unmapped_type on the id tiebreaker this raises ESQueryError
    result = await repository.search(
        SearchQuery(query_string="title:premigration"), page_size=10
    )

    assert result.total.value == 5
    assert len(result.hits) == 5


async def test_scan_pages_all_matches(es_client: AsyncElasticsearch) -> None:
    """scan() yields every match once across pages, with an exact total."""
    references = [
        ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(
                        title="scantoken", publication_year=2020
                    )
                )
            ]
        )
        for _ in range(25)
    ]
    repository = await _wipe_and_index(es_client, references)
    query = SearchQuery(query_string="title:scantoken")

    pages = [page async for page in repository.scan(query, page_size=10)]

    assert [page.page for page in pages] == [1, 2, 3]
    assert all(page.total.value == 25 for page in pages)
    assert all(page.total.relation == "eq" for page in pages)
    returned = [hit.id for page in pages for hit in page.hits]
    assert len(returned) == 25
    assert set(returned) == {reference.id for reference in references}

    # A limit trims the total emitted, even across page boundaries.
    limited = [
        hit.id
        async for page in repository.scan(query, page_size=10, limit=15)
        for hit in page.hits
    ]
    assert len(limited) == 15


async def test_relevance_sort_orders_by_score_and_can_invert(
    es_client: AsyncElasticsearch,
) -> None:
    """
    ``relevance`` sorts best-first by ES ``_score``; ``-relevance`` inverts it.

    All three titles contain the query token, but shorter titles score higher
    under BM25's field-length norm, giving them a strict relevance order that
    the id tiebreaker never has to break.
    """
    titles = {
        "high": "alpha",
        "mid": "alpha beta gamma delta epsilon",
        "low": (
            "alpha beta gamma delta epsilon zeta eta "
            "theta iota kappa lambda mu nu xi omicron"
        ),
    }
    references = {
        label: ReferenceFactory.build(
            enhancements=[
                EnhancementFactory.build(
                    content=BibliographicMetadataEnhancementFactory.build(title=title)
                )
            ]
        )
        for label, title in titles.items()
    }
    repository = await _wipe_and_index(es_client, list(references.values()))
    query = SearchQuery(query_string="title:alpha")

    async def search_ids(sort: list[str] | None) -> list[UUID]:
        result = await repository.search(query, page_size=20, sort=sort)
        return [hit.id for hit in result.hits]

    best_first = [references[label].id for label in ("high", "mid", "low")]

    # Explicit and omitted sort both rank best matches first.
    assert await search_ids(["relevance"]) == best_first
    assert await search_ids(None) == best_first
    # -relevance inverts to worst-first.
    assert await search_ids(["-relevance"]) == list(reversed(best_first))
