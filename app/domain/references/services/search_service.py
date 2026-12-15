"""Service for searching references."""

import asyncio
from collections.abc import AsyncGenerator, Iterable, Sequence
from typing import ClassVar

from opentelemetry import trace

from app.core.config import get_settings
from app.core.exceptions import ParseError, SiblingGroupingError
from app.core.telemetry.logger import get_logger
from app.domain.references.models.models import (
    CrossFacetResult,
    FacetCounting,
    FacetResult,
    FacetType,
    LinkedDataConceptFilter,
    MapAxis,
    SearchQuery,
    SiblingGroup,
)
from app.domain.references.services.anti_corruption_service import (
    ReferenceAntiCorruptionService,
)
from app.domain.references.services.world_bank_income_groups import (
    WORLD_BANK_INCOME_GROUPS,
)
from app.domain.references.services.world_bank_regions import WORLD_BANK_REGIONS
from app.domain.service import GenericService
from app.external.vocabulary.client import (
    VocabularyArtifactClient,
    get_vocabulary_artifact_client,
)
from app.persistence.es.persistence import (
    ESSearchPage,
    ESSearchResult,
    ESSearchTotal,
)
from app.persistence.es.uow import AsyncESUnitOfWork
from app.persistence.sql.uow import AsyncSqlUnitOfWork

logger = get_logger(__name__)
settings = get_settings()
tracer = trace.get_tracer(__name__)


class SearchService(GenericService[ReferenceAntiCorruptionService]):
    """Service for searching references."""

    # Bounds retrieval; the exact match count is reported independently of it.
    # Paging beyond the window is an open design question (destiny-repository#842).
    MAX_RESULT_WINDOW = 10_000
    PAGE_SIZE = 20

    # The terms `size` for each literal (non-scheme) axis. A token is a literal axis
    # iff `FacetType(token)` is one of these; their value sets are small and bounded.
    _LITERAL_AXIS_SIZES: ClassVar[dict[FacetType, int]] = {
        FacetType.COUNTRIES: 256,  # conservative bound on the ~249 ISO 3166-1 codes
        FacetType.COUNTRY_WB_REGIONS: len(WORLD_BANK_REGIONS),
        FacetType.COUNTRY_WB_INCOME_GROUPS: len(WORLD_BANK_INCOME_GROUPS),
    }

    def __init__(
        self,
        anti_corruption_service: ReferenceAntiCorruptionService,
        sql_uow: AsyncSqlUnitOfWork,
        es_uow: AsyncESUnitOfWork,
        vocab_client: VocabularyArtifactClient | None = None,
    ) -> None:
        """Initialize the service with a unit of work."""
        super().__init__(anti_corruption_service, sql_uow, es_uow)
        self._vocab_client = vocab_client or get_vocabulary_artifact_client()

    async def search(
        self,
        query: SearchQuery,
        page: int = 1,
        page_size: int = PAGE_SIZE,
        sort: list[str] | None = None,
    ) -> ESSearchResult:
        """
        Search for references matching the given query specification.

        A page that straddles the result window is cut short at the window.
        """
        offset = (page - 1) * page_size
        return await self.es_uow.references.search(
            query,
            page=page,
            page_size=min(page_size, self.MAX_RESULT_WINDOW - offset),
            sort=sort,
            track_total_hits=True,
        )

    @classmethod
    def get_result_page(cls, result: ESSearchResult) -> ESSearchPage:
        """Describe a public search page and the window bounding pagination."""
        return ESSearchPage(
            number=result.page,
            count=len(result.hits),
            max_result_window=cls.MAX_RESULT_WINDOW,
        )

    async def scan(
        self,
        query: SearchQuery,
        sort: list[str] | None = None,
        limit: int | None = None,
        page_size: int = 500,
        *,
        score: bool = True,
    ) -> AsyncGenerator[ESSearchResult, None]:
        """Scan all references matching ``query``, paging beyond the result window."""
        async for page in self.es_uow.references.scan(
            query, sort=sort, limit=limit, page_size=page_size, score=score
        ):
            yield page

    async def count(self, query: SearchQuery) -> ESSearchTotal:
        """Return the exact number of references matching ``query``."""
        return await self.es_uow.references.count(query)

    async def aggregate_facets(
        self,
        query: SearchQuery,
        facets: Sequence[FacetType],
        vocabulary_uri: str | None,
        axes: Sequence[str] | None = None,
        *,
        include_totals: bool = False,
    ) -> FacetResult:
        """
        Count facet terms with optional axis scoping and sibling-aware selections.

        Concept counts are limited to ``vocabulary_uri``'s concepts, so it is
        required for the concepts facet. ``axes`` limits the counts to references
        with a value on every axis. ``include_totals`` adds the search total, and
        the mapped total if ``axes`` are given.
        """
        max_buckets = settings.es_aggregation_max_buckets
        counting = dict.fromkeys(facets, FacetCounting())
        if FacetType.CONCEPTS in counting:
            if not vocabulary_uri:
                msg = "`vocabulary=` is required when requesting the `concepts` facet."
                raise ParseError(msg)
            concepts = await self._vocab_client.get_concepts(vocabulary_uri)
            if len(concepts) > max_buckets:
                msg = (
                    f"Vocabulary {vocabulary_uri!r} has {len(concepts)} concepts, "
                    f"exceeding max_buckets={max_buckets}. Counts would be silently "
                    "truncated; refusing."
                )
                raise ParseError(msg)
            groups: tuple[SiblingGroup, ...] = ()
            if query.linked_data_concept_filters:
                groups = await self._resolve_concept_sibling_groups(
                    vocabulary_uri, query.linked_data_concept_filters
                )
            counting[FacetType.CONCEPTS] = FacetCounting(
                include=concepts, sibling_groups=groups
            )
        # Concepts take scheme-scoped sibling groups above; for every other facet
        # the whole field is one sibling set.
        for facet, or_sets in query.term_filters.items():
            if facet is not FacetType.CONCEPTS and facet in counting and or_sets:
                counting[facet] = FacetCounting(
                    sibling_groups=self._universal_sibling_groups(
                        tuple(values) for values in or_sets
                    )
                )
        map_axes = await self._resolve_axes(axes, vocabulary_uri) if axes else None
        repository = self.es_uow.references
        if not include_totals:
            return FacetResult(
                buckets=await repository.aggregate_facets(
                    query, counting, map_axes=map_axes, max_buckets=max_buckets
                )
            )
        try:
            async with asyncio.TaskGroup() as group:
                buckets = group.create_task(
                    repository.aggregate_facets(
                        query, counting, map_axes=map_axes, max_buckets=max_buckets
                    )
                )
                totals = group.create_task(
                    repository.count_facet_totals(query, map_axes)
                )
        except ExceptionGroup as errors:
            # Surface the error itself so the API's exception handlers still match.
            raise errors.exceptions[0] from None
        return FacetResult(buckets=buckets.result(), totals=totals.result())

    async def aggregate_cross_facet(
        self,
        query: SearchQuery,
        axes: tuple[str, str],
        vocabulary_uri: str | None,
    ) -> CrossFacetResult:
        """
        Cross-tabulate two axes over references matching ``query``.

        Each axis is a literal axis or a concept-scheme URI (scoped to its members
        via ``vocabulary_uri``). Cells are reported in the given axis order. Returns
        the non-zero cells and both exact totals.
        """
        resolved = await self._resolve_axes(axes, vocabulary_uri)
        self._validate_cross_facet_cell_count(
            resolved, settings.es_cross_facet_max_cells
        )
        return await self.es_uow.references.aggregate_cross_facet(query, resolved)

    async def _resolve_axes(
        self, axes: Sequence[str], vocabulary_uri: str | None
    ) -> tuple[MapAxis, ...]:
        """Resolve axis tokens to axes, scoping concept schemes to their members."""
        scheme_members: dict[str, frozenset[str]] | None = None
        if vocabulary_uri and any(self._is_concept_scheme(token) for token in axes):
            scheme_members = await self._vocab_client.get_scheme_members(vocabulary_uri)
        return tuple(
            self._resolve_map_axis(token, vocabulary_uri, scheme_members)
            for token in axes
        )

    @classmethod
    def _literal_axis_facet(cls, token: str) -> FacetType | None:
        """Return the FacetType for a literal (non-scheme) axis token, else None."""
        try:
            facet = FacetType(token)
        except ValueError:
            return None
        return facet if facet in cls._LITERAL_AXIS_SIZES else None

    @classmethod
    def _is_concept_scheme(cls, token: str) -> bool:
        """Whether an axis token is a concept-scheme URI (i.e. not a literal axis)."""
        return cls._literal_axis_facet(token) is None

    @classmethod
    def _resolve_map_axis(
        cls,
        token: str,
        vocabulary_uri: str | None,
        scheme_members: dict[str, frozenset[str]] | None,
    ) -> MapAxis:
        """Resolve an axis token into a ``MapAxis``, or raise ``ParseError``."""
        literal_facet = cls._literal_axis_facet(token)
        if literal_facet is not None:
            return MapAxis(
                token=token,
                facet_type=literal_facet,
                include=None,
                size=cls._LITERAL_AXIS_SIZES[literal_facet],
            )
        # A non-literal token is treated as a concept-scheme URI.
        if not vocabulary_uri or scheme_members is None:
            msg = (
                "`vocabulary=` is required when an axis is a concept scheme: "
                f"{token!r}."
            )
            raise ParseError(msg)
        members = scheme_members.get(token)
        if not members:
            msg = (
                f"Concept scheme {token!r} has no members in vocabulary "
                f"{vocabulary_uri!r}."
            )
            raise ParseError(msg)
        return MapAxis(
            token=token,
            facet_type=FacetType.CONCEPTS,
            include=members,
            size=len(members),
        )

    @staticmethod
    def _validate_cross_facet_cell_count(
        axes: Sequence[MapAxis], max_cells: int
    ) -> None:
        """Refuse a matrix that would materialise more than ``max_cells`` ES buckets."""
        buckets = 0
        running = 1
        for axis in axes:
            running *= axis.size
            buckets += running
        if buckets > max_cells:
            sizes = " x ".join(str(axis.size) for axis in axes)
            msg = (
                f"Cross-facet matrix would materialise {buckets} aggregation buckets "
                f"({sizes}), exceeding the limit of {max_cells}. Choose axes with "
                "fewer members."
            )
            raise ParseError(msg)

    @staticmethod
    def _universal_sibling_groups(
        selections: Iterable[tuple[str, ...]],
    ) -> tuple[SiblingGroup, ...]:
        """Build universal-mode groups (siblings = entire field)."""
        groups = tuple(
            SiblingGroup(selected=selected, siblings_including_selected=None)
            for selected in selections
        )
        if len(groups) > 1:
            msg = (
                "Multiple AND'd filters are not supported when requesting "
                "sibling-aware counts for this facet. Combine them into a single OR'd "
                "filter."
            )
            raise SiblingGroupingError(msg)
        return groups

    async def _resolve_concept_sibling_groups(
        self,
        vocabulary_uri: str,
        concept_filters: Sequence[LinkedDataConceptFilter],
    ) -> tuple[SiblingGroup, ...]:
        """
        Resolve concept filters into one sibling group per scheme.

        Raises on rule violations: one scheme per filter, distinct schemes across
        filters.
        """
        members_by_concept = await self._vocab_client.get_concept_scheme_members(
            vocabulary_uri
        )
        groups: list[SiblingGroup] = []
        for concept_filter in concept_filters:
            unresolved = [
                uri
                for uri in concept_filter.concept_uris
                if uri not in members_by_concept
            ]
            if unresolved:
                msg = (
                    f"Concept URI(s) not found in vocabulary {vocabulary_uri!r}: "
                    f"{', '.join(unresolved)}"
                )
                raise SiblingGroupingError(msg)
            schemes = {members_by_concept[uri] for uri in concept_filter.concept_uris}
            if len(schemes) != 1:
                msg = (
                    "Concept filter mixes URIs from different schemes: "
                    f"{concept_filter.concept_uris}"
                )
                raise SiblingGroupingError(msg)
            (scheme_members,) = schemes
            groups.append(
                SiblingGroup(
                    selected=tuple(concept_filter.concept_uris),
                    siblings_including_selected=scheme_members,
                )
            )
        members_per_group: list[frozenset[str]] = []
        for group in groups:
            if group.siblings_including_selected is None:
                msg = "_resolve_concept_sibling_groups produced a universal group."
                raise ValueError(msg)
            members_per_group.append(group.siblings_including_selected)
        for i, scheme_a in enumerate(members_per_group):
            for scheme_b in members_per_group[i + 1 :]:
                overlap = scheme_a & scheme_b
                if overlap:
                    msg = (
                        "Two concept filters resolve to the same scheme. Overlap: "
                        f"{sorted(overlap)}"
                    )
                    raise SiblingGroupingError(msg)
        return tuple(groups)
