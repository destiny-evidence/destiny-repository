"""Generic repositories define expected functionality."""

import json
from abc import ABC
from collections.abc import AsyncGenerator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Generic, Never
from uuid import UUID

from elasticsearch import AsyncElasticsearch, NotFoundError
from elasticsearch.dsl import AsyncSearch
from elasticsearch.dsl.exceptions import UnknownDslObject
from elasticsearch.dsl.query import Bool, Query, QueryString
from elasticsearch.dsl.response import Hit, Response
from elasticsearch.exceptions import BadRequestError
from opentelemetry import trace

from app.core.exceptions import (
    ESError,
    ESMalformedDocumentError,
    ESNotFoundError,
    ESQueryError,
)
from app.core.telemetry.attributes import Attributes, trace_attribute
from app.core.telemetry.repository import (
    trace_repository_generator,
    trace_repository_method,
)
from app.persistence.es.generics import GenericESPersistenceType
from app.persistence.es.persistence import (
    ESFacetBucket,
    ESHit,
    ESSearchResult,
    ESSearchTotal,
)
from app.persistence.generics import GenericDomainModelType
from app.persistence.repository import GenericAsyncRepository

tracer = trace.get_tracer(__name__)

ES_MAX_PAGE_SIZE = 10_000


class GenericAsyncESRepository(
    Generic[GenericDomainModelType, GenericESPersistenceType],
    GenericAsyncRepository[GenericDomainModelType, GenericESPersistenceType],  # type:ignore[type-var]
    ABC,
):
    """A generic implementation of a repository backed by SQLAlchemy."""

    _client: AsyncElasticsearch

    def __init__(
        self,
        client: AsyncElasticsearch,
        domain_cls: type[GenericDomainModelType],
        persistence_cls: type[GenericESPersistenceType],
    ) -> None:
        """
        Initialize the repository with the Elasticsearch client and model classes.

        :param client: The Elasticsearch client.
        :type client: AsyncElasticsearch
        :param domain_cls: The domain class of the model.
        :type domain_cls: type[GenericDomainModelType]
        :param persistence_cls: The Elasticsearch model class.
        :type persistence_cls: type[GenericESPersistenceType]
        """
        self._client = client
        self._persistence_cls = persistence_cls
        self._domain_cls = domain_cls
        self.system = "ES"

    @trace_repository_method(tracer)
    async def get_by_pk(
        self, pk: UUID, preload: list[Never] | None = None
    ) -> GenericDomainModelType:
        """
        Get a record using its primary key.

        :param pk: The primary key of the record to retrieve.
        :type pk: UUID
        :return: The retrieved record.
        :rtype: GenericDomainModelType
        """
        trace_attribute(Attributes.DB_PK, str(pk))
        if preload:
            msg = "Preloading is not supported in Elasticsearch repositories."
            raise ESError(msg)

        try:
            result = await self._persistence_cls.get(
                id=str(pk),
                using=self._client,
            )
        except NotFoundError:
            result = None

        if not result:
            detail = f"Unable to find {self._persistence_cls.__name__} with pk {pk}"
            raise ESNotFoundError(
                detail=detail,
                lookup_model=self._persistence_cls.__name__,
                lookup_type="id",
                lookup_value=pk,
            )

        return result.to_domain()

    @trace_repository_method(tracer)
    async def add(self, record: GenericDomainModelType) -> GenericDomainModelType:
        """
        Add a record to the repository. If it already exists, it will be updated.

        :param record: The record to be persisted.
        :type record: GenericDomainModelType
        :return: The persisted record.
        :rtype: GenericDomainModelType
        """
        es_record = self._persistence_cls.from_domain(record)
        try:
            await es_record.save(using=self._client)
        except (BadRequestError, UnknownDslObject) as exc:
            # This is usually raised on incorrect percolation queries but
            # we raise it more generally.
            msg = f"Malformed Elasticsearch document: {record}. Error: {exc}."
            raise ESMalformedDocumentError(msg) from exc
        return record

    @trace_repository_method(tracer)
    async def add_bulk(
        self,
        get_records: AsyncGenerator[GenericDomainModelType, None],
    ) -> int:
        """
        Add multiple records to the repository in bulk, memory-efficiently.

        :param records: A generator of lists of records to be persisted.
        :type records: AsyncGenerator[GenericDomainModelType, None]
        """

        async def es_record_translation_generator() -> (
            AsyncGenerator[GenericESPersistenceType, None]
        ):
            """Translate domain records to Elasticsearch records."""
            async for record in get_records:
                yield self._persistence_cls.from_domain(record)

        added, _ = await self._persistence_cls.bulk(
            es_record_translation_generator(), using=self._client
        )
        return added

    @trace_repository_method(tracer)
    async def delete_by_pk(self, pk: UUID, *, fail_hard: bool = True) -> None:
        """
        Delete a record using its primary key.

        :param pk: The primary key of the record to delete.
        :type pk: UUID
        :param fail_hard: Whether to raise an error if the record does not exist.
        :type fail_hard: bool
        :return: None
        :rtype: None

        :raises ESNotFoundError: If the record does not exist.
        """
        trace_attribute(Attributes.DB_PK, str(pk))
        try:
            record = await self._persistence_cls.get(id=str(pk), using=self._client)
        except NotFoundError:
            record = None

        if record:
            await record.delete(using=self._client)
            return

        if fail_hard:
            detail = f"Unable to find {self._persistence_cls.__name__} with pk {pk}"
            raise ESNotFoundError(
                detail=detail,
                lookup_model=self._persistence_cls.__name__,
                lookup_type="id",
                lookup_value=pk,
            )

    def _parse_search_result(
        self, response: Response[Hit], page: int, *, parse_document: bool = False
    ) -> ESSearchResult:
        """
        Parse an Elasticsearch search response into a search result.

        :param response: The Elasticsearch search response.
        :type response: Response[Hit]
        :param parse_document: Whether to parse and include the full document.
        :type parse_document: bool
        :return: The parsed search result.
        :rtype: ESSearchResult
        """
        return ESSearchResult(
            hits=self._parse_hits(response, parse_document=parse_document),
            total=self._extract_total(response),
            page=page,
        )

    def _parse_hits(
        self, response: Response[Hit], *, parse_document: bool = False
    ) -> list[ESHit]:
        """Parse the hits of a search response into domain-facing ``ESHit``s."""
        return [
            ESHit(
                id=hit.meta.id,
                score=hit.meta.score,
                document=self._persistence_cls.from_hit(hit).to_domain()
                if parse_document
                else None,
            )
            for hit in response.hits
        ]

    def _extract_total(self, response: Response[Hit]) -> ESSearchTotal:
        """Read the total hit count from a response that tracked totals."""
        # ES DSL typing on response.hits is incorrect
        return ESSearchTotal(
            value=response.hits.total.value,  # type: ignore[attr-defined]
            relation=response.hits.total.relation,  # type: ignore[attr-defined]
        )

    @trace_repository_method(tracer)
    async def search_with_query_string(  # noqa: PLR0913
        self,
        query: str,
        page: int = 1,
        page_size: int = 20,
        fields: Sequence[str] | None = None,
        sort: list[str | dict[str, Any]] | None = None,
        filter_clauses: Sequence[Query] | None = None,
        *,
        result_window: int | None = None,
        parse_document: bool = False,
        track_total_hits: bool = False,
    ) -> ESSearchResult:
        """
        Search for records using a query string with optional structured filters.

        :param query: The query string to search with.
        :type query: str
        :param page: The page number to retrieve.
        :type page: int
        :param page_size: The number of records to return per page.
        :type page_size: int
        :param fields: The fields to search within. If None, searches all fields (unless
            the query specifies otherwise).
        :type fields: Sequence[str] | None
        :param sort: The sorting criteria for the search results. Entries may be
            field-name strings or full ES sort dicts.
        :type sort: list[str | dict[str, Any]] | None
        :param filter_clauses: Structured DSL clauses ANDed with the query string under
            ``bool.filter`` (non-scoring). ``None`` or empty issues the bare query.
        :type filter_clauses: Sequence[Query] | None
        :param result_window: How many results paging can reach. A page straddling it
            is cut short. ``None`` leaves the limit to Elasticsearch.
        :type result_window: int | None
        :param parse_document: Whether to retrieve the documents and include them in the
            hits as domain models.
        :type parse_document: bool
        :param track_total_hits: Request exact totals; otherwise retain Elasticsearch's
            default counting threshold.
        :type track_total_hits: bool
        :return: A list of matching records.
        :rtype: ESSearchResult
        """
        offset = (page - 1) * page_size
        size = (
            page_size
            if result_window is None
            else min(page_size, result_window - offset)
        )
        search = (
            AsyncSearch(using=self._client, index=self._persistence_cls.Index.name)
            .extra(size=size)
            .extra(from_=offset)
            .query(self._compose_query(query, fields, filter_clauses))
        )
        if track_total_hits:
            search = search.extra(track_total_hits=True)
        if sort:
            search = search.sort(*sort)
        if not parse_document:
            search = search.source(includes=[])
        response = await self._execute_search(search)
        return self._parse_search_result(response, page, parse_document=parse_document)

    @trace_repository_method(tracer)
    async def count_with_query_string(
        self,
        query: str,
        fields: Sequence[str] | None = None,
        filter_clauses: Sequence[Query] | None = None,
    ) -> ESSearchTotal:
        """
        Return the exact number of documents matching a query string.

        :param query: The query string to count matches for.
        :type query: str
        :param fields: The fields to search within. ``None`` defers to the query string.
        :type fields: Sequence[str] | None
        :param filter_clauses: Structured DSL clauses ANDed with the query string under
            ``bool.filter``.
        :type filter_clauses: Sequence[Query] | None
        :return: The exact total number of matching documents.
        :rtype: ESSearchTotal
        """
        # A count needs no relevance ordering, so run the query non-scoring.
        search = (
            AsyncSearch(using=self._client, index=self._persistence_cls.Index.name)
            .extra(size=0)
            .extra(track_total_hits=True)
            .query(self._compose_query(query, fields, filter_clauses, score=False))
            .source(includes=[])
        )
        response = await self._execute_search(search)
        return self._extract_total(response)

    @asynccontextmanager
    async def _point_in_time(self, keep_alive: str) -> AsyncGenerator[str, None]:
        """Open a point-in-time and guarantee it is closed."""
        pit = await self._client.open_point_in_time(
            index=self._persistence_cls.Index.name, keep_alive=keep_alive
        )
        pit_id = pit["id"]
        try:
            yield pit_id
        finally:
            await self._client.close_point_in_time(id=pit_id)

    @trace_repository_generator(tracer)
    async def scan_with_query_string(  # noqa: PLR0913
        self,
        query: str,
        page_size: int = 500,
        limit: int | None = None,
        fields: Sequence[str] | None = None,
        sort: list[str | dict[str, Any]] | None = None,
        filter_clauses: Sequence[Query] | None = None,
        *,
        parse_document: bool = False,
        score: bool = True,
        keep_alive: str = "10m",
    ) -> AsyncGenerator[ESSearchResult, None]:
        """
        Iterate over matching records in pages, unbounded by the result window.

        This uses a point-in-time (PIT) page indefinitely, yielding one
        :class:`ESSearchResult` per page. The result set is a consistent snapshot taken
        when the PIT opens.

        :param query: The query string to search with.
        :type query: str
        :param page_size: Records per page, i.e. the batch size per ES round-trip.
            Must be in ``[1, ES_MAX_PAGE_SIZE]``.
        :type page_size: int
        :param limit: Stop after yielding this many hits in total. ``None`` scans the
            whole result set.
        :type limit: int | None
        :param fields: The fields to search within. If None, searches all fields
            (unless the query specifies otherwise).
        :type fields: Sequence[str] | None
        :param sort: The sorting criteria. Entries may be field-name strings or full
            ES sort dicts. If not provided, a tiebreaker is appended to guarantee a
            total order for paging.
        :type sort: list[str | dict[str, Any]] | None
        :param filter_clauses: Structured DSL clauses ANDed with the query string
            under ``bool.filter`` (non-scoring).
        :type filter_clauses: Sequence[Query] | None
        :param parse_document: Whether to retrieve the documents and include them in
            the hits as domain models.
        :type parse_document: bool
        :param score: Whether to score the query. ``False`` runs the query string in
            filter context (non-scoring, cacheable) - preferred for full scans.
        :type score: bool
        :param keep_alive: PIT time-to-live, renewed on each page request.
        :type keep_alive: str
        :return: An async generator yielding one search result per page.
        :rtype: AsyncGenerator[ESSearchResult, None]
        """
        if not 1 <= page_size <= ES_MAX_PAGE_SIZE:
            msg = f"page_size must be in [1, {ES_MAX_PAGE_SIZE}], got {page_size}."
            raise ESError(msg)
        if limit is not None and limit < 1:
            msg = f"limit must be a positive integer, got {limit}."
            raise ESError(msg)

        sort_keys = self._scan_sort_keys(sort)

        async with self._point_in_time(keep_alive) as pit_id:
            # The index is bound to the PIT, so it is not set on the search.
            search = (
                AsyncSearch(using=self._client)
                .extra(pit={"id": pit_id, "keep_alive": keep_alive})
                .extra(track_total_hits=True)
                .query(self._compose_query(query, fields, filter_clauses, score=score))
                .sort(*sort_keys)
            )
            if not parse_document:
                search = search.source(includes=[])

            emitted = 0
            page = 1
            cached_total: ESSearchTotal | None = None
            while True:
                remaining = None if limit is None else limit - emitted
                current_size = (
                    page_size if remaining is None else min(page_size, remaining)
                )
                search = search.extra(size=current_size)
                response = await self._execute_search(search)

                if cached_total is None:
                    cached_total = self._extract_total(response)
                    # Total is fixed at PIT open; stop recomputing it per page.
                    search = search.extra(track_total_hits=False)

                hits = self._parse_hits(response, parse_document=parse_document)
                if not hits:
                    break

                yield ESSearchResult(hits=hits, total=cached_total, page=page)
                emitted += len(hits)

                if limit is not None and emitted >= limit:
                    break
                if len(hits) < current_size:
                    break

                search = search.extra(search_after=response.hits[-1].meta.sort)
                page += 1

    @staticmethod
    def _sort_key_field(key: str | dict[str, Any]) -> str:
        """Return the field name a sort entry sorts on (str or single-key dict)."""
        if isinstance(key, dict):
            return next(iter(key), "")
        return key.lstrip("-+")

    def _scan_sort_keys(
        self, sort: list[str | dict[str, Any]] | None
    ) -> list[str | dict[str, Any]]:
        """
        Order the scan for efficient deep pagination under a PIT.

        If no sort is supplied, we lead with ``_doc``: as the primary sort it lets ES
        prune when querying each page, providing the fastest behaviour.
        This is in contradiction to the documentation and seems to mimic old behaviour
        - if you're investigating reduced performance after an ES upgrade perchance,
        try going back to just ``_shard_doc``. If that works, proceed to deliver me a
        crisp high-five.
        See also: https://github.com/elastic/elasticsearch/issues/155559.

        We always append ``_shard_doc`` as a tiebreaker to guarantee a total order.
        This is required even when using ``_doc`` as it is not unique.
        """
        keys = list(sort) if sort else []
        if not keys:
            return ["_doc", "_shard_doc"]
        if not any(self._sort_key_field(key) == "_shard_doc" for key in keys):
            keys.append("_shard_doc")
        return keys

    @trace_repository_method(tracer)
    async def aggregate_terms(  # noqa: PLR0913
        self,
        query: str,
        aggregate_on: Sequence[str],
        *,
        query_fields: Sequence[str] | None = None,
        filter_clauses: Sequence[Query] | None = None,
        include_by_field: Mapping[str, Collection[str]] | None = None,
        max_buckets: int,
    ) -> dict[str, list[ESFacetBucket]]:
        """
        Run terms aggregations over documents matching a query string.

        Executes a single ``size=0`` search and returns one terms bucket list
        per requested field, ordered by document count descending.

        :param query: The query string filtering which documents are counted.
        :type query: str
        :param aggregate_on: ES field names to aggregate on.
        :type aggregate_on: Sequence[str]
        :param query_fields: Fields the query string should match against.
            ``None`` defers to the query string's own ``default_field``.
        :type query_fields: Sequence[str] | None
        :param filter_clauses: Structured DSL clauses ANDed with the query string under
            ``bool.filter``. ``None`` or empty issues the bare query.
        :type filter_clauses: Sequence[Query] | None
        :param include_by_field: Per-field term allowlists. Fields absent from the
            mapping count every term.
        :type include_by_field: Mapping[str, Collection[str]] | None
        :param max_buckets: Maximum buckets to return per aggregation.
        :type max_buckets: int
        :return: A mapping from each requested field name to its term buckets.
        :rtype: dict[str, list[ESFacetBucket]]
        """
        search = self._build_aggregation_search(query, query_fields, filter_clauses)
        include_by_field = include_by_field or {}
        for field in aggregate_on:
            params: dict[str, object] = {"field": field, "size": max_buckets}
            if field in include_by_field:
                params["include"] = sorted(include_by_field[field])
            search.aggs.bucket(field, "terms", **params)
        response = await self._execute_search(search)
        return {
            field: [
                ESFacetBucket(key=str(bucket.key), count=bucket.doc_count)
                for bucket in response.aggregations[field].buckets
            ]
            for field in aggregate_on
        }

    def _compose_query(
        self,
        query_string: str,
        fields: Sequence[str] | None,
        filter_clauses: Sequence[Query] | None,
        *,
        score: bool = True,
    ) -> Query:
        """Build the top-level query: a bare QueryString, or wrapped in bool.filter."""
        main = (
            QueryString(query=query_string, fields=fields)
            if fields
            else QueryString(query=query_string)
        )
        if not score:
            return Bool(filter=[main, *(filter_clauses or [])])
        if not filter_clauses:
            return main
        return Bool(must=[main], filter=list(filter_clauses))

    def _build_aggregation_search(
        self,
        query_string: str,
        query_fields: Sequence[str] | None,
        filter_clauses: Sequence[Query] | None,
    ) -> AsyncSearch:
        """Build a ``size=0``, source-stripped search ready for aggregations."""
        return (
            AsyncSearch(using=self._client, index=self._persistence_cls.Index.name)
            .extra(size=0)
            .query(self._compose_query(query_string, query_fields, filter_clauses))
            .source(includes=[])
        )

    async def _execute_search(self, search: AsyncSearch) -> Response:
        """Trace and execute a search, mapping an ES ``400`` to ``ESQueryError``."""
        trace_attribute(Attributes.DB_QUERY, json.dumps(search.to_dict()))
        try:
            return await search.execute()
        except BadRequestError as exc:
            msg = f"Elasticsearch query failed: {exc}."
            raise ESQueryError(msg) from exc
