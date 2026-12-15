"""Integration tests for search service."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from elasticsearch import AsyncElasticsearch
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ESQueryError, ParseError, SiblingGroupingError
from app.domain.references.models.models import (
    AnnotationFilter,
    CrossFacetResult,
    CrossFacetTotals,
    FacetCounting,
    FacetTotals,
    FacetType,
    LinkedDataConceptFilter,
    LinkedDataCountryFilter,
    MapAxis,
    PublicationYearRange,
    SearchQuery,
)
from app.domain.references.repository import ReferenceESRepository
from app.domain.references.services.anti_corruption_service import (
    ReferenceAntiCorruptionService,
)
from app.domain.references.services.search_service import SearchService
from app.domain.references.services.search_service import settings as search_settings
from app.domain.references.services.world_bank_income_groups import (
    WORLD_BANK_INCOME_GROUPS,
)
from app.domain.references.services.world_bank_regions import WORLD_BANK_REGIONS
from app.external.vocabulary.client import VocabularyArtifactClient
from app.persistence.blob.repository import BlobRepository
from app.persistence.es.persistence import ESSearchResult, ESSearchTotal
from app.persistence.es.repository import ES_MAX_PAGE_SIZE
from app.persistence.es.uow import AsyncESUnitOfWork
from app.persistence.sql.uow import AsyncSqlUnitOfWork
from tests.factories import (
    AbstractContentEnhancementFactory,
    AnnotationEnhancementFactory,
    BibliographicMetadataEnhancementFactory,
    BooleanAnnotationFactory,
    EnhancementFactory,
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
async def search_service(
    es_client: AsyncElasticsearch,
    session: AsyncSession,
    es_reference_repository: ReferenceESRepository,
) -> SearchService:
    """Fixture to create a search service with ES and SQL unit of work."""
    blob_repo = BlobRepository()
    anti_corruption_service = ReferenceAntiCorruptionService(blob_repo.get_signed_url)
    es_uow = AsyncESUnitOfWork(es_client)
    es_uow._is_active = True  # noqa: SLF001
    es_uow.references = es_reference_repository
    sql_uow = AsyncSqlUnitOfWork(session)

    vocab_client = MagicMock(spec=VocabularyArtifactClient)

    return SearchService(
        anti_corruption_service=anti_corruption_service,
        sql_uow=sql_uow,
        es_uow=es_uow,
        vocab_client=vocab_client,
    )


async def test_search_with_query_string_publication_year_filter(
    search_service: SearchService,
    es_reference_repository: ReferenceESRepository,
):
    """Test searching with publication year range filters results correctly."""
    # Create references with different publication years
    ref_2020 = ReferenceFactory.build(
        enhancements=[
            EnhancementFactory.build(
                content=BibliographicMetadataEnhancementFactory.build(
                    title="Test Paper Alpha",
                    publication_year=2020,
                )
            )
        ]
    )

    ref_2022 = ReferenceFactory.build(
        enhancements=[
            EnhancementFactory.build(
                content=BibliographicMetadataEnhancementFactory.build(
                    title="Test Paper Beta",
                    publication_year=2022,
                )
            ),
            EnhancementFactory.build(
                content=AbstractContentEnhancementFactory.build(
                    abstract="This is an abstract. Dugong."
                )
            ),
        ]
    )

    ref_2024 = ReferenceFactory.build(
        enhancements=[
            EnhancementFactory.build(
                content=BibliographicMetadataEnhancementFactory.build(
                    title="Test Paper Gamma",
                    publication_year=2024,
                )
            ),
            EnhancementFactory.build(
                content=AbstractContentEnhancementFactory.build(
                    abstract="This is an abstract. Dugong."
                )
            ),
        ]
    )

    # Add references to ES
    await es_reference_repository.add(to_indexable(ref_2020))
    await es_reference_repository.add(to_indexable(ref_2022))
    await es_reference_repository.add(to_indexable(ref_2024))

    # Refresh index to ensure documents are searchable
    await es_reference_repository._client.indices.refresh(  # noqa: SLF001
        index=es_reference_repository._persistence_cls.Index.name,  # noqa: SLF001
    )

    # Test various scenarios
    results = await search_service.search(
        SearchQuery(
            query_string="Test Paper",
            publication_year_range=PublicationYearRange(start=2022, end=2022),
        ),
        page_size=20,
    )
    assert len(results.hits) == 1
    assert results.hits[0].id == ref_2022.id

    results = await search_service.search(
        SearchQuery(
            query_string="Test Paper",
            publication_year_range=PublicationYearRange(start=2020, end=2023),
        ),
        page_size=20,
    )
    assert len(results.hits) == 2
    assert {hit.id for hit in results.hits} == {ref_2020.id, ref_2022.id}

    results = await search_service.search(
        SearchQuery(
            query_string="Dugong",
            publication_year_range=PublicationYearRange(start=2020, end=2023),
        ),
        page_size=20,
    )
    assert len(results.hits) == 1
    assert {hit.id for hit in results.hits} == {ref_2022.id}

    results = await search_service.search(
        SearchQuery(
            query_string="Test Paper",
            publication_year_range=PublicationYearRange(start=2021),
        ),
        page_size=20,
    )
    assert len(results.hits) == 2
    assert {hit.id for hit in results.hits} == {ref_2022.id, ref_2024.id}

    results = await search_service.search(
        SearchQuery(
            query_string="Test Paper",
            publication_year_range=PublicationYearRange(end=2021),
        ),
        page_size=20,
    )
    assert len(results.hits) == 1
    assert results.hits[0].id == ref_2020.id


@pytest.mark.parametrize(
    ("annotation_filter", "hit"),
    [
        (AnnotationFilter(scheme="taxonomy:exposure", label="Heat"), True),
        (AnnotationFilter(scheme="taxonomy:exposure", label="Pathogens"), False),
        (AnnotationFilter(scheme="inclusion:destiny", score=0.1), True),
        (AnnotationFilter(scheme="inclusion:destiny", score=0.5), False),
        (AnnotationFilter(scheme="inclusion:destiny"), False),
        (AnnotationFilter(scheme="taxonomy:outcomes"), False),
        (AnnotationFilter(scheme="taxonomy:exposure"), True),
    ],
)
async def test_search_with_query_string_taxonomy_annotation_filter(
    search_service: SearchService,
    es_reference_repository: ReferenceESRepository,
    annotation_filter: AnnotationFilter,
    *,
    hit: bool,
):
    """Test searching with annotation filters results correctly."""
    reference = ReferenceFactory.build(
        enhancements=[
            EnhancementFactory.build(
                content=BibliographicMetadataEnhancementFactory.build(
                    title="Find me by searching for Test",
                )
            ),
            EnhancementFactory.build(
                content=AnnotationEnhancementFactory.build(
                    annotations=[
                        BooleanAnnotationFactory.build(
                            scheme="taxonomy:exposure",
                            label="Heat",
                            value=True,
                        ),
                        BooleanAnnotationFactory.build(
                            scheme="taxonomy:exposure",
                            label="CO2",
                            value=True,
                        ),
                        BooleanAnnotationFactory.build(
                            scheme="taxonomy:exposure",
                            label="Pathogens",
                            value=False,
                        ),
                    ]
                )
            ),
            EnhancementFactory.build(
                content=AnnotationEnhancementFactory.build(
                    annotations=[
                        BooleanAnnotationFactory.build(
                            scheme="inclusion:destiny", value=False, score=0.8
                        )
                    ]
                )
            ),
        ],
    )

    await es_reference_repository.add(to_indexable(reference))
    await es_reference_repository._client.indices.refresh(  # noqa: SLF001
        index=es_reference_repository._persistence_cls.Index.name,  # noqa: SLF001
    )

    results = await search_service.search(
        SearchQuery(
            query_string="Test",
            annotation_filters=[annotation_filter],
        ),
        page_size=20,
    )
    assert (len(results.hits) == 1) == hit


# ---- _resolve_sibling_grouping --------------------------------------------------

VOCAB_URI = "https://vocab.example.org/vocabulary/v1"

BOTANY = "https://vocab.example.org/Botany"
ZOOLOGY = "https://vocab.example.org/Zoology"
MICROBIOLOGY = "https://vocab.example.org/Microbiology"
AFRICA = "https://vocab.example.org/Africa"
ASIA = "https://vocab.example.org/Asia"
EUROPE = "https://vocab.example.org/Europe"

_TOPICS = frozenset({BOTANY, ZOOLOGY, MICROBIOLOGY})
_REGIONS = frozenset({AFRICA, ASIA, EUROPE})
SIBLINGS_FIXTURE: dict[str, frozenset[str]] = {
    **{uri: _TOPICS for uri in _TOPICS},
    **{uri: _REGIONS for uri in _REGIONS},
}


@pytest.fixture
def vocab_client_with_siblings() -> MagicMock:
    client = MagicMock(spec=VocabularyArtifactClient)
    client.get_concept_scheme_members = AsyncMock(return_value=SIBLINGS_FIXTURE)
    client.get_concepts = AsyncMock(return_value=_TOPICS | _REGIONS)
    return client


def _service(vocab_client: MagicMock) -> SearchService:
    return SearchService(
        anti_corruption_service=MagicMock(spec=ReferenceAntiCorruptionService),
        sql_uow=MagicMock(spec=AsyncSqlUnitOfWork),
        es_uow=MagicMock(spec=AsyncESUnitOfWork),
        vocab_client=vocab_client,
    )


async def test_resolve_concept_sibling_groups_happy_path(
    vocab_client_with_siblings: MagicMock,
):
    """Each filter becomes a group carrying its resolved scheme membership."""
    service = _service(vocab_client_with_siblings)
    groups = await service._resolve_concept_sibling_groups(  # noqa: SLF001
        VOCAB_URI,
        [
            LinkedDataConceptFilter(concept_uris=[BOTANY, ZOOLOGY]),
            LinkedDataConceptFilter(concept_uris=[AFRICA]),
        ],
    )
    assert [list(g.selected) for g in groups] == [
        [BOTANY, ZOOLOGY],
        [AFRICA],
    ]
    assert groups[0].siblings_including_selected == _TOPICS
    assert groups[1].siblings_including_selected == _REGIONS


async def test_resolve_concept_sibling_groups_raises_sibling_grouping_error(
    vocab_client_with_siblings: MagicMock,
):
    """Rule (a) violation: URIs from different schemes in one filter."""
    with pytest.raises(SiblingGroupingError, match="different schemes"):
        await _service(vocab_client_with_siblings)._resolve_concept_sibling_groups(  # noqa: SLF001
            VOCAB_URI,
            [LinkedDataConceptFilter(concept_uris=[BOTANY, AFRICA])],
        )


async def test_resolve_concept_sibling_groups_rejects_overlapping_filters(
    vocab_client_with_siblings: MagicMock,
):
    """Rule (b) violation: two filters resolving to the same scheme."""
    with pytest.raises(SiblingGroupingError, match="same scheme"):
        await _service(vocab_client_with_siblings)._resolve_concept_sibling_groups(  # noqa: SLF001
            VOCAB_URI,
            [
                LinkedDataConceptFilter(concept_uris=[BOTANY]),
                LinkedDataConceptFilter(concept_uris=[ZOOLOGY]),
            ],
        )


def _mock_facet_repository(service: SearchService) -> MagicMock:
    repository = MagicMock()
    repository.aggregate_facets = AsyncMock(return_value={})
    repository.count_facet_totals = AsyncMock(
        return_value=FacetTotals(search=ESSearchTotal(value=0, relation="eq"))
    )
    service.es_uow.references = repository  # type: ignore[union-attr]
    return repository


async def test_aggregate_facets_naive_when_concepts_not_requested(
    vocab_client_with_siblings: MagicMock,
):
    """No concepts facet → no groups, no include; vocab untouched."""
    service = _service(vocab_client_with_siblings)
    repository = _mock_facet_repository(service)
    await service.aggregate_facets(
        SearchQuery(
            query_string="*",
            linked_data_concept_filters=[
                LinkedDataConceptFilter(concept_uris=[BOTANY])
            ],
        ),
        facets=(FacetType.COUNTRIES,),
        vocabulary_uri=None,
    )
    vocab_client_with_siblings.get_concepts.assert_not_called()
    vocab_client_with_siblings.get_concept_scheme_members.assert_not_called()
    (_, counting), _ = repository.aggregate_facets.call_args
    assert counting == {FacetType.COUNTRIES: FacetCounting()}


@pytest.mark.parametrize(
    "concept_filters",
    [
        pytest.param([], id="plain"),
        pytest.param(
            [LinkedDataConceptFilter(concept_uris=[BOTANY])], id="sibling-aware"
        ),
    ],
)
async def test_aggregate_facets_scopes_concepts_to_vocabulary(
    vocab_client_with_siblings: MagicMock,
    concept_filters: list[LinkedDataConceptFilter],
):
    """The concepts facet only counts the vocabulary's concepts."""
    service = _service(vocab_client_with_siblings)
    repository = _mock_facet_repository(service)
    await service.aggregate_facets(
        SearchQuery(query_string="*", linked_data_concept_filters=concept_filters),
        facets=(FacetType.CONCEPTS, FacetType.COUNTRIES),
        vocabulary_uri=VOCAB_URI,
    )
    vocab_client_with_siblings.get_concepts.assert_awaited_once_with(VOCAB_URI)
    (_, counting), _ = repository.aggregate_facets.call_args
    assert counting[FacetType.CONCEPTS].include == _TOPICS | _REGIONS
    assert counting[FacetType.COUNTRIES] == FacetCounting()


async def test_aggregate_facets_refuses_vocabulary_over_max_buckets(
    vocab_client_with_siblings: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """More vocabulary concepts than buckets would truncate; refuse instead."""
    max_buckets = len(_TOPICS | _REGIONS) - 1
    monkeypatch.setattr(search_settings, "es_aggregation_max_buckets", max_buckets)
    with pytest.raises(ParseError, match="exceeding max_buckets"):
        await _service(vocab_client_with_siblings).aggregate_facets(
            SearchQuery(query_string="*"),
            facets=(FacetType.CONCEPTS,),
            vocabulary_uri=VOCAB_URI,
        )


def test_universal_sibling_groups_happy_path():
    """One filter → one universal-mode group carrying the selected values."""
    groups = SearchService._universal_sibling_groups(  # noqa: SLF001
        [("US", "GB", "FR")],
    )
    assert len(groups) == 1
    assert groups[0].selected == ("US", "GB", "FR")
    assert groups[0].siblings_including_selected is None


def test_universal_sibling_groups_rejects_multiple_filters():
    """AND'd universal filters always overlap; reject with a clear message."""
    with pytest.raises(SiblingGroupingError, match="single OR'd filter"):
        SearchService._universal_sibling_groups([("US",), ("GB",)])  # noqa: SLF001


async def test_aggregate_facets_builds_universal_groups_for_countries(
    vocab_client_with_siblings: MagicMock,
):
    """Country filter + countries facet → universal sibling group on the repo call."""
    service = _service(vocab_client_with_siblings)
    repository = _mock_facet_repository(service)
    await service.aggregate_facets(
        SearchQuery(
            query_string="*",
            linked_data_country_filters=[
                LinkedDataCountryFilter(country_codes=["US", "GB"]),
            ],
        ),
        facets=(FacetType.COUNTRIES,),
        vocabulary_uri=None,
    )
    (_, counting), _ = repository.aggregate_facets.call_args
    groups = counting[FacetType.COUNTRIES].sibling_groups
    assert len(groups) == 1
    assert groups[0].selected == ("US", "GB")
    assert groups[0].siblings_including_selected is None


async def test_aggregate_facets_skips_country_groups_when_facet_not_requested(
    vocab_client_with_siblings: MagicMock,
):
    """Country filter without the countries facet → no sibling groups built."""
    service = _service(vocab_client_with_siblings)
    repository = _mock_facet_repository(service)
    await service.aggregate_facets(
        SearchQuery(
            query_string="*",
            linked_data_country_filters=[
                LinkedDataCountryFilter(country_codes=["US"]),
            ],
        ),
        facets=(),
        vocabulary_uri=None,
    )
    (_, counting), _ = repository.aggregate_facets.call_args
    assert counting == {}


async def test_aggregate_facets_rejects_multiple_country_filters_with_facet(
    vocab_client_with_siblings: MagicMock,
):
    """Two AND'd country filters with the countries facet → SiblingGroupingError."""
    service = _service(vocab_client_with_siblings)
    _mock_facet_repository(service)
    with pytest.raises(SiblingGroupingError, match="single OR'd filter"):
        await service.aggregate_facets(
            SearchQuery(
                query_string="*",
                linked_data_country_filters=[
                    LinkedDataCountryFilter(country_codes=["US"]),
                    LinkedDataCountryFilter(country_codes=["GB"]),
                ],
            ),
            facets=(FacetType.COUNTRIES,),
            vocabulary_uri=None,
        )


@pytest.mark.parametrize(
    "axes",
    [
        pytest.param(None, id="no-axes"),
        pytest.param(("countries",), id="one-axis"),
        pytest.param(("countries", "country_wb_regions"), id="two-axes"),
    ],
)
async def test_aggregate_facets_counts_totals_over_the_same_axes(
    vocab_client_with_siblings: MagicMock,
    axes: tuple[str, ...] | None,
):
    """Totals are counted over the same resolved axes as the facet counts."""
    service = _service(vocab_client_with_siblings)
    repository = _mock_facet_repository(service)
    query = SearchQuery(query_string="*")

    result = await service.aggregate_facets(
        query,
        facets=(FacetType.COUNTRIES,),
        vocabulary_uri=None,
        axes=axes,
        include_totals=True,
    )

    map_axes = repository.aggregate_facets.call_args.kwargs["map_axes"]
    repository.count_facet_totals.assert_awaited_once_with(query, map_axes)
    assert result.totals == repository.count_facet_totals.return_value


async def test_aggregate_facets_skips_totals_unless_requested(
    vocab_client_with_siblings: MagicMock,
):
    """Totals cost an extra query, so they are only counted on request."""
    service = _service(vocab_client_with_siblings)
    repository = _mock_facet_repository(service)

    result = await service.aggregate_facets(
        SearchQuery(query_string="*"),
        facets=(FacetType.COUNTRIES,),
        vocabulary_uri=None,
        axes=("countries",),
    )

    repository.count_facet_totals.assert_not_awaited()
    assert result.totals is None


async def test_aggregate_facets_raises_es_errors_unwrapped(
    vocab_client_with_siblings: MagicMock,
):
    """An ES error reaches the API's exception handlers as itself."""
    service = _service(vocab_client_with_siblings)
    repository = _mock_facet_repository(service)
    repository.aggregate_facets.side_effect = ESQueryError("bad query")

    with pytest.raises(ESQueryError, match="bad query"):
        await service.aggregate_facets(
            SearchQuery(query_string="*"),
            facets=(FacetType.COUNTRIES,),
            vocabulary_uri=None,
            include_totals=True,
        )


# ---- aggregate_cross_facet ------------------------------------------------------

TOPICS_SCHEME = "https://vocab.example.org/Topics"
REGION_SCHEME = "https://vocab.example.org/Region"
MEMBERS_FIXTURE: dict[str, frozenset[str]] = {
    TOPICS_SCHEME: _TOPICS,
    REGION_SCHEME: _REGIONS,
}
_EMPTY_CROSS_FACET_RESULT = CrossFacetResult(
    cells=[],
    totals=CrossFacetTotals(
        search=ESSearchTotal(value=0, relation="eq"),
        mapped=ESSearchTotal(value=0, relation="eq"),
    ),
)


@pytest.fixture
def vocab_client_with_members() -> MagicMock:
    client = MagicMock(spec=VocabularyArtifactClient)
    client.get_scheme_members = AsyncMock(return_value=MEMBERS_FIXTURE)
    return client


def test_resolve_map_axis():
    """Literal axes carry a fixed size; a scheme axis is scoped to its members."""
    countries = SearchService._resolve_map_axis("countries", None, None)  # noqa: SLF001
    regions = SearchService._resolve_map_axis("country_wb_regions", None, None)  # noqa: SLF001
    income_groups = SearchService._resolve_map_axis(  # noqa: SLF001
        "country_wb_income_groups", None, None
    )
    scheme = SearchService._resolve_map_axis(  # noqa: SLF001
        TOPICS_SCHEME, VOCAB_URI, MEMBERS_FIXTURE
    )
    assert (countries.facet_type, countries.include, countries.size) == (
        FacetType.COUNTRIES,
        None,
        256,
    )
    assert regions.size == len(WORLD_BANK_REGIONS)
    assert (income_groups.facet_type, income_groups.size) == (
        FacetType.COUNTRY_WB_INCOME_GROUPS,
        len(WORLD_BANK_INCOME_GROUPS),
    )
    assert (scheme.facet_type, scheme.include, scheme.size) == (
        FacetType.CONCEPTS,
        _TOPICS,
        len(_TOPICS),
    )


@pytest.mark.parametrize(
    ("token", "vocab", "members", "match"),
    [
        (TOPICS_SCHEME, None, None, "`vocabulary=` is required"),
        ("https://vocab.example.org/Missing", VOCAB_URI, MEMBERS_FIXTURE, "no members"),
    ],
)
def test_resolve_map_axis_rejects(token, vocab, members, match):
    """A scheme axis without a vocabulary, or absent from it, raises ParseError."""
    with pytest.raises(ParseError, match=match):
        SearchService._resolve_map_axis(token, vocab, members)  # noqa: SLF001


def test_validate_cross_facet_cell_count():
    """The guard counts parent buckets too: axes (100, 100) -> 100 + 100*100 buckets."""
    axis = MapAxis(
        token="countries", facet_type=FacetType.COUNTRIES, include=None, size=100
    )
    SearchService._validate_cross_facet_cell_count((axis, axis), max_cells=10_100)  # noqa: SLF001
    with pytest.raises(ParseError, match="exceeding the limit"):
        SearchService._validate_cross_facet_cell_count((axis, axis), max_cells=10_099)  # noqa: SLF001


async def test_aggregate_cross_facet_literal_axes_skip_vocab_fetch(
    vocab_client_with_members: MagicMock,
):
    """Two literal axes need no vocabulary lookup and pass resolved axes to the repo."""
    service = _service(vocab_client_with_members)
    service.es_uow.references = MagicMock()  # type: ignore[union-attr]
    service.es_uow.references.aggregate_cross_facet = AsyncMock(  # type: ignore[union-attr]
        return_value=_EMPTY_CROSS_FACET_RESULT
    )
    await service.aggregate_cross_facet(
        SearchQuery(query_string="*"), ("countries", "country_wb_regions"), None
    )
    vocab_client_with_members.get_scheme_members.assert_not_called()
    (_query, axes), _ = service.es_uow.references.aggregate_cross_facet.call_args  # type: ignore[union-attr]
    assert axes[0].facet_type is FacetType.COUNTRIES
    assert axes[1].facet_type is FacetType.COUNTRY_WB_REGIONS


async def test_aggregate_cross_facet_scheme_axis_fetches_members_once(
    vocab_client_with_members: MagicMock,
):
    """A scheme axis triggers a single vocabulary fetch shared across both axes."""
    service = _service(vocab_client_with_members)
    service.es_uow.references = MagicMock()  # type: ignore[union-attr]
    service.es_uow.references.aggregate_cross_facet = AsyncMock(  # type: ignore[union-attr]
        return_value=_EMPTY_CROSS_FACET_RESULT
    )
    await service.aggregate_cross_facet(
        SearchQuery(query_string="*"), (TOPICS_SCHEME, REGION_SCHEME), VOCAB_URI
    )
    vocab_client_with_members.get_scheme_members.assert_awaited_once_with(VOCAB_URI)
    (_query, axes), _ = service.es_uow.references.aggregate_cross_facet.call_args  # type: ignore[union-attr]
    assert axes[0].include == _TOPICS
    assert axes[1].include == _REGIONS


@pytest.mark.parametrize("match_count", [0, 45, 10_001])
def test_get_result_page_publishes_the_window_not_a_page_count(
    match_count: int,
) -> None:
    """The window is retrieval policy, so it does not vary with what matched."""
    result = ESSearchResult(
        hits=[], total=ESSearchTotal(value=match_count, relation="eq"), page=1
    )

    page = SearchService.get_result_page(result)

    assert page.max_result_window == 10_000


def test_result_window_fits_within_the_es_page_ceiling() -> None:
    """Export and ID search pass the window straight in as an ES page size."""
    assert SearchService.MAX_RESULT_WINDOW <= ES_MAX_PAGE_SIZE


@pytest.mark.parametrize(
    ("page", "page_size", "expected_size"),
    [(1, 20, 20), (500, 20, 20), (334, 30, 10), (2, 6_000, 4_000)],
)
async def test_search_cuts_the_last_page_short_at_the_window(
    page: int, page_size: int, expected_size: int
) -> None:
    """A page straddling the window returns only the results inside it."""
    service = _service(MagicMock(spec=VocabularyArtifactClient))
    service.es_uow.references = MagicMock()  # type: ignore[union-attr]
    service.es_uow.references.search = AsyncMock()  # type: ignore[union-attr]

    await service.search(SearchQuery(query_string="*"), page=page, page_size=page_size)

    kwargs = service.es_uow.references.search.call_args.kwargs  # type: ignore[union-attr]
    assert kwargs["page"] == page
    assert kwargs["page_size"] == expected_size
