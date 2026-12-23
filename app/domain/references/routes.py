# Typing transgressions here make the API docs cleaner. Sorry.
# For optional parameters, the preferred Python method is to type it optionally
# eg list[str] | None = None, but in the docs this forks the parameter to also
# show `null` as an option, which is not desired and obscures the actual usage.
#
# mypy: disable-error-code="assignment"
# ruff: noqa: RUF013

"""Router for handling management of references."""

import datetime
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, get_args

import destiny_sdk
from elasticsearch import AsyncElasticsearch
from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    HttpUrl,
    ValidationError,
    field_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import AsyncTaskiqDecoratedTask

from app.api.auth import (
    AuthMethod,
    AuthRole,
    AuthScope,
    CachingStrategyAuth,
    HMACClientType,
    choose_auth_strategy,
    choose_hybrid_auth_strategy,
    security,
)
from app.api.decorators import experimental
from app.api.exception_handlers import APIExceptionContent, APIExceptionResponse
from app.core.config import get_settings
from app.core.entitlements import Entitlement
from app.core.exceptions import (
    AuthError,
    DeduplicationValueError,
    ParseError,
    StateTransitionError,
)
from app.core.telemetry.fastapi import PayloadAttributeTracer
from app.core.telemetry.logger import get_logger
from app.core.telemetry.taskiq import TaskPriority, queue_task_with_trace
from app.domain.references.models.models import (
    AnnotationFilter,
    CandidateSelectionRequest,
    CandidateSelectionResult,
    ExportFormat,
    LinkedDataConceptFilter,
    LinkedDataCountryFilter,
    LinkedDataCountryWBIncomeGroupFilter,
    LinkedDataCountryWBRegionFilter,
    PendingEnhancementStatus,
    PublicationYearRange,
    ReferenceIds,
    SearchQuery,
)
from app.domain.references.repository import ReferenceESRepository
from app.domain.references.service import ReferenceService
from app.domain.references.services.access_control_service import (
    ReferenceAccessControlService,
)
from app.domain.references.services.anti_corruption_service import (
    ReferenceAntiCorruptionService,
)
from app.domain.references.services.export_service import (
    ReferenceExportService,
    SearchExportService,
)
from app.domain.references.services.search_service import SearchService
from app.domain.references.services.world_bank_income_groups import WBIncomeGroupID
from app.domain.references.services.world_bank_regions import WBRegionID
from app.domain.references.tasks import (
    run_reference_export_task,
    run_search_enhancement_request_task,
    run_search_export_task,
    validate_and_import_robot_enhancement_batch_result,
)
from app.domain.robots.service import RobotService
from app.domain.robots.services.anti_corruption_service import (
    RobotAntiCorruptionService,
)
from app.persistence.blob.repository import BlobRepository
from app.persistence.es.client import get_client
from app.persistence.es.uow import AsyncESUnitOfWork
from app.persistence.sql.session import get_session
from app.persistence.sql.uow import AsyncSqlUnitOfWork
from app.utils.time_and_date import utc_now

settings = get_settings()
logger = get_logger(__name__)


def sql_unit_of_work(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AsyncSqlUnitOfWork:
    """Return the unit of work for operating on references."""
    return AsyncSqlUnitOfWork(session=session)


def es_unit_of_work(
    client: Annotated[AsyncElasticsearch, Depends(get_client)],
) -> AsyncESUnitOfWork:
    """Return the unit of work for operating on references in Elasticsearch."""
    return AsyncESUnitOfWork(client=client)


def blob_repository() -> BlobRepository:
    """Return the blob storage service."""
    return BlobRepository()


def reference_anti_corruption_service(
    blob_repository: Annotated[BlobRepository, Depends(blob_repository)],
) -> ReferenceAntiCorruptionService:
    """Return the reference anti-corruption service."""
    return ReferenceAntiCorruptionService(sign_url=blob_repository.get_signed_url)


def robot_anti_corruption_service() -> RobotAntiCorruptionService:
    """Return the robot anti-corruption service."""
    return RobotAntiCorruptionService()


def reference_service(
    sql_uow: Annotated[AsyncSqlUnitOfWork, Depends(sql_unit_of_work)],
    es_uow: Annotated[AsyncESUnitOfWork, Depends(es_unit_of_work)],
    reference_anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> ReferenceService:
    """Return the reference service using the provided unit of work dependencies."""
    return ReferenceService(
        sql_uow=sql_uow,
        es_uow=es_uow,
        anti_corruption_service=reference_anti_corruption_service,
    )


def robot_service(
    sql_uow: Annotated[AsyncSqlUnitOfWork, Depends(sql_unit_of_work)],
    robot_anti_corruption_service: Annotated[
        RobotAntiCorruptionService, Depends(robot_anti_corruption_service)
    ],
) -> RobotService:
    """Return the robot service using the provided unit of work dependencies."""
    return RobotService(
        sql_uow=sql_uow,
        anti_corruption_service=robot_anti_corruption_service,
    )


def choose_auth_strategy_reference_reader() -> AuthMethod:
    """Choose reader scope auth strategy for our authorization."""
    return choose_auth_strategy(
        application_id=settings.azure_application_id,
        auth_scope=AuthScope.REFERENCE_READER,
        auth_role=AuthRole.REFERENCE_READER,
        bypass_auth=settings.should_bypass_auth,
    )


def choose_auth_strategy_reference_deduplicator() -> AuthMethod:
    """Choose reader scope auth strategy for our authorization."""
    return choose_auth_strategy(
        application_id=settings.azure_application_id,
        auth_scope=AuthScope.REFERENCE_DEDUPLICATOR,
        auth_role=AuthRole.REFERENCE_DEDUPLICATOR,
        bypass_auth=settings.should_bypass_auth,
    )


# NB hybrid_auth is not easily wrapped in CachingStrategyAuth because of the robot
# service dependency.
# May be revisited with https://github.com/destiny-evidence/destiny-repository/issues/199
async def enhancement_request_hybrid_auth(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    robot_service: Annotated[RobotService, Depends(robot_service)],
) -> frozenset[Entitlement]:
    """Choose enhancement request writer scope auth strategy for our authorization."""
    return await choose_hybrid_auth_strategy(
        application_id=settings.azure_application_id,
        jwt_scope=AuthScope.ENHANCEMENT_REQUEST_WRITER,
        jwt_role=AuthRole.ENHANCEMENT_REQUEST_WRITER,
        get_client_auth_info=robot_service.get_robot_auth_info,
        hmac_client_type=HMACClientType.ROBOT,
        bypass_auth=settings.should_bypass_auth,
    )(request=request, credentials=credentials)


def authenticated_robot_id(
    request: Request,
    _: Annotated[frozenset[Entitlement], Depends(enhancement_request_hybrid_auth)],
) -> destiny_sdk.UUID | None:
    """Return the calling robot's ID, or None if the caller is not a robot."""
    return getattr(request.state, "hmac_client_id", None)


def _check_robot_owns_batches(
    caller_robot_id: destiny_sdk.UUID | None, robot_id: destiny_sdk.UUID
) -> None:
    if caller_robot_id and caller_robot_id != robot_id:
        raise AuthError(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Robots may only access their own enhancement batches.",
        )


async def permitted_robot_enhancement_batch_id(
    robot_enhancement_batch_id: Annotated[
        destiny_sdk.UUID,
        Path(description="The ID of the robot enhancement batch."),
    ],
    caller_robot_id: Annotated[
        destiny_sdk.UUID | None, Depends(authenticated_robot_id)
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
) -> destiny_sdk.UUID:
    """Return the requested batch's ID, refusing a robot that does not own it."""
    if caller_robot_id:
        batch = await reference_service.get_robot_enhancement_batch(
            robot_enhancement_batch_id
        )
        _check_robot_owns_batches(caller_robot_id, batch.robot_id)
    return robot_enhancement_batch_id


reference_reader_auth = CachingStrategyAuth(
    selector=choose_auth_strategy_reference_reader,
)

reference_deduplication_auth = CachingStrategyAuth(
    selector=choose_auth_strategy_reference_deduplicator,
)


def reference_reader_access_control_service(
    entitlements: Annotated[frozenset[Entitlement], Depends(reference_reader_auth)],
) -> ReferenceAccessControlService:
    """Build the reference ACL for routes guarded by the reference-reader auth."""
    return ReferenceAccessControlService(entitlements=entitlements)


def search_export_service(
    sql_uow: Annotated[AsyncSqlUnitOfWork, Depends(sql_unit_of_work)],
    es_uow: Annotated[AsyncESUnitOfWork, Depends(es_unit_of_work)],
    reference_anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    access_control_service: Annotated[
        ReferenceAccessControlService, Depends(reference_reader_access_control_service)
    ],
) -> SearchExportService:
    """Return the search export service."""
    return SearchExportService(
        anti_corruption_service=reference_anti_corruption_service,
        sql_uow=sql_uow,
        es_uow=es_uow,
        access_control_service=access_control_service,
        reference_service=reference_service,
    )


def reference_export_service(
    sql_uow: Annotated[AsyncSqlUnitOfWork, Depends(sql_unit_of_work)],
    es_uow: Annotated[AsyncESUnitOfWork, Depends(es_unit_of_work)],
    reference_anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    access_control_service: Annotated[
        ReferenceAccessControlService, Depends(reference_reader_access_control_service)
    ],
) -> ReferenceExportService:
    """Return the reference export service."""
    return ReferenceExportService(
        anti_corruption_service=reference_anti_corruption_service,
        sql_uow=sql_uow,
        es_uow=es_uow,
        access_control_service=access_control_service,
        reference_service=reference_service,
    )


def reference_hybrid_access_control_service(
    entitlements: Annotated[
        frozenset[Entitlement], Depends(enhancement_request_hybrid_auth)
    ],
) -> ReferenceAccessControlService:
    """Build the reference ACL for routes guarded by the hybrid (JWT/HMAC) auth."""
    return ReferenceAccessControlService(entitlements=entitlements)


reference_router = APIRouter(
    prefix="/references",
    tags=["references"],
    dependencies=[Depends(reference_reader_auth)],
)
search_router = APIRouter(
    prefix="/search",
    tags=["search"],
    dependencies=[Depends(reference_reader_auth)],
)
search_exports_router = APIRouter(
    prefix="/exports",
    tags=["exports"],
    dependencies=[Depends(reference_reader_auth)],
)
reference_exports_router = APIRouter(
    prefix="/exports",
    tags=["exports"],
    dependencies=[Depends(reference_reader_auth)],
)
enhancement_request_router = APIRouter(
    prefix="/enhancement-requests",
    tags=["enhancement-requests"],
    dependencies=[
        Depends(enhancement_request_hybrid_auth),
        Depends(PayloadAttributeTracer("robot_id")),
    ],
)
robot_enhancement_batch_router = APIRouter(
    prefix="/robot-enhancement-batches",
    tags=["robot-enhancement-batches"],
    dependencies=[
        Depends(enhancement_request_hybrid_auth),
        Depends(PayloadAttributeTracer("robot_id")),
    ],
)
enhancement_request_automation_router = APIRouter(
    prefix="/automations",
    tags=["automated-enhancement-requests"],
    dependencies=[
        Depends(enhancement_request_hybrid_auth),
        Depends(PayloadAttributeTracer("robot_id")),
    ],
)
enhancement_request_search_router = APIRouter(
    prefix="/search",
    tags=["search-enhancement-requests"],
    dependencies=[
        Depends(enhancement_request_hybrid_auth),
        Depends(PayloadAttributeTracer("robot_id")),
    ],
)
deduplication_router = APIRouter(
    prefix="/duplicate-decisions",
    tags=["duplicate-decisions"],
    dependencies=[Depends(reference_deduplication_auth)],
)
candidate_selection_router = APIRouter(
    prefix="/deduplication",
    tags=["deduplication"],
    dependencies=[Depends(reference_deduplication_auth)],
)


def parse_publication_year_range(
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    start_year: Annotated[
        int,
        Query(description="Filter for references published on or after this year."),
    ] = None,
    end_year: Annotated[
        int,
        Query(description="Filter for references published on or before this year."),
    ] = None,
) -> PublicationYearRange | None:
    """Parse a publication year range from a query parameter."""
    if start_year or end_year:
        try:
            return anti_corruption_service.publication_year_range_from_query_parameter(
                start_year, end_year
            )
        except (ValueError, ValidationError) as exc:
            raise ParseError(detail=str(exc)) from exc
    return None


def parse_annotation_filters(
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    annotation: Annotated[
        list[str],
        Query(
            description=(
                "A list of annotation filters to apply to the search.\n\n"
                "- If an annotation is provided without a score, "
                "results will be filtered for that annotation being true.\n"
                "- If a score is specified, "
                "results will be filtered for that annotation having a score "
                "greater than or equal to the given value.\n"
                "- If the label is omitted, results will be filtered if any "
                "annotation with the given scheme is true.\n"
                "- Multiple annotations are combined using AND logic.\n\n"
                "Format: `<scheme>[/<label>][@<score>]`. "
            ),
            examples=[
                "inclusion:destiny@0.8",
                "classifier:taxonomy:Outcomes/Influenza",
            ],
        ),
    ] = None,
) -> list[AnnotationFilter]:
    """Parse annotation filters from query parameters."""
    if not annotation:
        return []
    try:
        return [
            anti_corruption_service.annotation_filter_from_query_parameter(
                annotation_filter_string
            )
            for annotation_filter_string in annotation
        ]
    except (ValueError, ValidationError) as exc:
        raise ParseError(detail=str(exc)) from exc


def parse_linked_data_concept_filters(
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    concept: Annotated[
        list[str],
        Query(
            description=(
                "A list of linked-data concept filters to apply to the search.\n\n"
                "- Each value matches references whose `linked_data_concepts` "
                "contain at least one of the listed URIs.\n"
                "- Within a single value, separate multiple URIs with commas "
                "(`,`). These are combined with OR logic.\n"
                "- Multiple `concept` parameters are combined with AND logic.\n\n"
                "These must be fully-qualified URIs."
            ),
            examples=[
                "https://vocab.evidence-repository.org/scheme/C00001",
                (
                    "https://vocab.evidence-repository.org/scheme/C00001,"
                    "https://vocab.evidence-repository.org/scheme/C00002"
                ),
            ],
        ),
    ] = None,
) -> list[LinkedDataConceptFilter]:
    """Parse linked-data concept filters from query parameters."""
    if not concept:
        return []
    try:
        return [
            anti_corruption_service.linked_data_concept_filter_from_query_parameter(
                concept_filter_string
            )
            for concept_filter_string in concept
        ]
    except (ValueError, ValidationError) as exc:
        raise ParseError(detail=str(exc)) from exc


def parse_linked_data_country_filters(
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    country: Annotated[
        list[str],
        Query(
            description=(
                "A list of country filters to apply to the search.\n\n"
                "- Each value matches references whose `linked_data_countries` "
                "contain at least one of the listed ISO 3166-1 alpha-2 codes.\n"
                "- Within a single value, separate multiple codes with commas "
                "(`,`). These are combined with OR logic.\n"
                "- Multiple `country` parameters are combined with AND logic."
            ),
            examples=["US", "US,GB,FR"],
        ),
    ] = None,
) -> list[LinkedDataCountryFilter]:
    """Parse country filters from query parameters."""
    if not country:
        return []
    try:
        return [
            anti_corruption_service.linked_data_country_filter_from_query_parameter(
                country_filter_string
            )
            for country_filter_string in country
        ]
    except (ValueError, ValidationError) as exc:
        raise ParseError(detail=str(exc)) from exc


def parse_linked_data_country_wb_region_filters(
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    country_wb_region: Annotated[
        list[str],
        Query(
            description=(
                "A list of World Bank region filters to apply to the search.\n\n"
                "- Each value is one or more region IDs separated by commas "
                "(`,`). A reference matches if any of its countries is in any of "
                "those regions (OR).\n"
                "- Multiple `country_wb_region` parameters are combined with AND.\n"
                "- Accepted IDs: "
                + ", ".join(f"`{region}`" for region in get_args(WBRegionID))
                + ".\n"
                "- Countries are grouped by the World Bank's current "
                "classification, not their classification when the research was "
                "published."
            ),
            examples=["EAS", "EAS,ECS"],
        ),
    ] = None,
) -> list[LinkedDataCountryWBRegionFilter]:
    """Parse World Bank region filters from query parameters."""
    if not country_wb_region:
        return []
    try:
        return [
            anti_corruption_service.linked_data_country_wb_region_filter_from_query_parameter(
                region_filter_string
            )
            for region_filter_string in country_wb_region
        ]
    except (ValueError, ValidationError) as exc:
        raise ParseError(detail=str(exc)) from exc


def parse_linked_data_country_wb_income_group_filters(
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    country_wb_income_group: Annotated[
        list[str],
        Query(
            description=(
                "A list of World Bank income group filters to apply to the search.\n\n"
                "- Each value is one or more income group IDs separated by commas "
                "(`,`). A reference matches if any of its countries is in any of "
                "those groups (OR).\n"
                "- Multiple `country_wb_income_group` parameters are combined with "
                "AND.\n"
                "- Accepted IDs: "
                + ", ".join(f"`{group}`" for group in get_args(WBIncomeGroupID))
                + ".\n"
                "- Countries are grouped by the World Bank's current "
                "classification, not their classification when the research was "
                "published."
            ),
            examples=["LIC", "LIC,LMC"],
        ),
    ] = None,
) -> list[LinkedDataCountryWBIncomeGroupFilter]:
    """Parse World Bank income group filters from query parameters."""
    if not country_wb_income_group:
        return []
    try:
        return [
            anti_corruption_service.linked_data_country_wb_income_group_filter_from_query_parameter(
                income_group_filter_string
            )
            for income_group_filter_string in country_wb_income_group
        ]
    except (ValueError, ValidationError) as exc:
        raise ParseError(detail=str(exc)) from exc


def _validate_vocab_host(url: HttpUrl) -> HttpUrl:
    """Restrict ``vocabulary=`` to a subdomain of ``settings.vocabulary_host``."""
    suffix = "." + settings.vocabulary_host
    if not url.host or not url.host.endswith(suffix):
        msg = f"vocabulary host must be a subdomain of {settings.vocabulary_host}."
        raise ValueError(msg)
    return url


def parse_search_query(
    q: Annotated[
        str,
        Query(min_length=1, description="The query string."),
    ],
    annotation_filters: Annotated[
        list[AnnotationFilter],
        Depends(parse_annotation_filters),
    ],
    publication_year_range: Annotated[
        PublicationYearRange | None,
        Depends(parse_publication_year_range),
    ],
    linked_data_concept_filters: Annotated[
        list[LinkedDataConceptFilter],
        Depends(parse_linked_data_concept_filters),
    ],
    linked_data_country_filters: Annotated[
        list[LinkedDataCountryFilter],
        Depends(parse_linked_data_country_filters),
    ],
    linked_data_country_wb_region_filters: Annotated[
        list[LinkedDataCountryWBRegionFilter],
        Depends(parse_linked_data_country_wb_region_filters),
    ],
    linked_data_country_wb_income_group_filters: Annotated[
        list[LinkedDataCountryWBIncomeGroupFilter],
        Depends(parse_linked_data_country_wb_income_group_filters),
    ],
) -> SearchQuery:
    """Bundle the shared search parameters into a domain SearchQuery."""
    return SearchQuery(
        query_string=q,
        annotation_filters=annotation_filters,
        publication_year_range=publication_year_range,
        linked_data_concept_filters=linked_data_concept_filters,
        linked_data_country_filters=linked_data_country_filters,
        linked_data_country_wb_region_filters=linked_data_country_wb_region_filters,
        linked_data_country_wb_income_group_filters=(
            linked_data_country_wb_income_group_filters
        ),
    )


SortParam = Annotated[
    list[str] | None,
    Query(
        description="A list of fields to sort the results by. "
        "Prefix a field with `-` to sort in descending order. "
        "Use `relevance` to sort by search relevance score, best matches "
        "first. This is opposite behavior to other fields which order by ascending."
        "Multiple sort fields can be provided and will be applied "
        "in the order given. Sort fields cannot be `text` fields.",
    ),
]


@search_router.get(
    "/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Bad Query String",
            "model": APIExceptionContent,
        }
    },
    description="Search for references using a query string in "
    "[Lucene syntax](https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-query-string-query#query-string-syntax)"
    ". If the query string does not specify search fields, the search will query over "
    f"[{', '.join(ReferenceESRepository.default_search_fields)}]. The query string "
    "can only "
    "search over fields on the root level of the Reference document.\n\n"
    "The total count is exact, including when more than "
    f"{SearchService.MAX_RESULT_WINDOW:,} references match. Pagination is limited to "
    "the first `page.max_result_window` results.",
)
async def search_references(
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    access_control_service: Annotated[
        ReferenceAccessControlService, Depends(reference_reader_access_control_service)
    ],
    query: Annotated[SearchQuery, Depends(parse_search_query)],
    sort: SortParam = None,
    page: Annotated[
        int,
        Query(
            ge=1,
            description="The page number to retrieve, indexed from 1. The page must "
            "start within the first `page.max_result_window` results.",
        ),
    ] = 1,
    page_size: Annotated[
        int,
        Query(
            ge=1,
            le=settings.max_search_page_size,
            description="The number of results per page. Don't change it while "
            "paging through a search.",
        ),
    ] = 20,
) -> destiny_sdk.references.ReferenceSearchResult:
    """Search for references given a query string."""
    if (page - 1) * page_size >= SearchService.MAX_RESULT_WINDOW:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Page {page} of size {page_size} starts beyond the first "
            f"{SearchService.MAX_RESULT_WINDOW:,} results.",
        )
    search_result = await reference_service.search_references(
        query,
        page=page,
        page_size=page_size,
        sort=sort,
    )
    references = (
        await reference_service.get_deduplicated_references(
            [hit.id for hit in search_result.hits]
        )
        if search_result.hits
        else []
    )
    return await anti_corruption_service.two_stage_reference_search_result_to_sdk(
        search_result,
        [
            access_control_service.redact_reference(reference)
            for reference in references
        ],
        page=SearchService.get_result_page(search_result),
    )


@search_router.get(
    "/ids/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Bad Query String",
            "model": APIExceptionContent,
        }
    },
)
@experimental
async def search_reference_ids(
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    query: Annotated[SearchQuery, Depends(parse_search_query)],
    sort: SortParam = None,
) -> destiny_sdk.references.ReferenceIDSearchResult:
    """
    Search for references and return only the matching reference IDs.

    Returns the matching reference IDs without the reference data. Accepts the
    same query and filter parameters as `/references/search/` without
    pagination. Returns the IDs in result order, capped at the first 10,000
    matches. `total.count` is the exact number of matches, so when more
    references match than are returned it exceeds the number of IDs.
    """
    search_result = await reference_service.search_references(
        query,
        page=1,
        page_size=SearchService.MAX_RESULT_WINDOW,
        sort=sort,
    )
    return anti_corruption_service.reference_id_search_result_to_sdk(search_result)


@search_router.get(
    "/facets/",
    status_code=status.HTTP_200_OK,
    response_model_exclude_none=True,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Bad Query String",
            "model": APIExceptionContent,
        }
    },
    description=(
        "Per-facet term counts over the references matching the search. "
        "Accepts the same filters as `/references/search/`; add one or more "
        "`?facet=` values (`concepts`, `countries`, `country_wb_regions`, "
        "`country_wb_income_groups`).\n\n"
        "**Sibling-aware counts.** When you filter on a field *and* request its "
        "facet, the counts show what you'd see if your selection were toggled — "
        "not the co-occurrence under your filter.\n\n"
        "**Map-scoped counts.** Pass `axes` to only count references with a value "
        "on every axis, i.e. the ones a map can plot. Use two axes for an evidence "
        "map (same format as `/cross-facets/`), or one for a single-axis map like a "
        "country heat map. Sibling-aware counts are scoped too, but can still "
        "exceed `totals.mapped` because they ignore the facet's own selection. "
        "A concept-scheme axis needs `?vocabulary=` whether or not a `?concept=` "
        "filter is set.\n\n"
        "**Totals.** Pass `totals=true` to include them. `totals.search` counts the "
        "total number of references matching the search. "
        "`totals.mapped` is only returned with `axes`, and counts references with "
        "a value on every axis.\n\n"
        "For `concepts`, supply `?vocabulary=`. Only that vocabulary's concepts "
        "are counted. A concept's siblings are every "
        "member of its scheme, regardless of hierarchical depth, so each `?concept=` "
        "parameter is one scheme's selection; the server enforces (400 on "
        "violation):\n\n"
        "- URIs inside one `?concept=` must belong to the same scheme.\n"
        "- Different `?concept=` filters must be in different schemes.\n"
        "- Every URI must resolve in the vocabulary.\n\n"
        "For all other facets, supply a single OR'd filter when requesting "
        "the matching facet (multiple AND'd filters return 400).\n\n"
        f"Each facet returns at most {settings.es_aggregation_max_buckets:,} buckets."
    ),
)
async def count_facets_for_search(
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    query: Annotated[SearchQuery, Depends(parse_search_query)],
    *,
    facet: Annotated[
        list[destiny_sdk.references.FacetType],
        Query(
            min_length=1,
            description="One or more facet types to count.",
        ),
    ],
    vocabulary: Annotated[
        HttpUrl,
        AfterValidator(_validate_vocab_host),
        Query(
            description=(
                "Vocabulary URI scoping `concepts` counts and sibling groups. "
                "Required when requesting the `concepts` facet. "
                f"Host must be a subdomain of `{settings.vocabulary_host}`."
            ),
            examples=[
                "https://vocab.evidence-repository.org/published/01935f56-2c8e-7000-8000-000000000001/vocabulary.ttl"
            ],
        ),
    ] = None,
    axes: Annotated[
        list[str] | None,
        Query(
            min_length=1,
            max_length=2,
            description=(
                "Optional. One or two map axes to scope the counts to, in the same "
                "format as `/cross-facets/`. Concept-scheme axes need "
                "`?vocabulary=`."
            ),
        ),
    ] = None,
    totals: Annotated[
        bool,
        Query(description="Include reference totals in the response."),
    ] = False,
) -> destiny_sdk.references.ReferenceFacetResult:
    """Return per-facet term counts for references matching the query."""
    result = await reference_service.aggregate_facets(
        query,
        anti_corruption_service.facet_types_from_sdk(facet),
        vocabulary_uri=str(vocabulary) if vocabulary else None,
        axes=axes,
        include_totals=totals,
    )
    return anti_corruption_service.facets_to_sdk(result)


@search_router.get(
    "/cross-facets/",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Bad Query String",
            "model": APIExceptionContent,
        }
    },
    description=(
        "Cross-tabulate two axes over the references matching the search, for "
        "evidence maps. Accepts the same filters as `/references/search/`, plus the "
        "two `axes`.\n\n"
        "When an axis is a concept-scheme URI, supply `?vocabulary=`.\n\n"
        "**Counting.** Each returned cell is a strict intersection: references "
        "matching both its axis values, all panel filters and the query string. "
        "Only non-zero cells are returned, sorted by descending count.\n\n"
        "Both totals are exact: `totals.search` counts every matching reference, "
        "`totals.mapped` the subset with a value on both axes, so appearing in the "
        "matrix. Cells may sum to more than `totals.mapped` because a reference can "
        "carry multiple values on an axis, but never to less. A matrix "
        f"whose bucket count would exceed {settings.es_cross_facet_max_cells:,} is "
        "rejected."
    ),
)
async def cross_tabulate_facets(
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    query: Annotated[SearchQuery, Depends(parse_search_query)],
    axes: Annotated[
        tuple[str, str],
        Query(
            description=(
                "The two axes to cross-tabulate, in order. Each is one of:\n\n"
                "- a concept-scheme URI\n"
                "- the literal `countries`\n"
                "- the literal `country_wb_regions`\n"
                "- the literal `country_wb_income_groups`\n\n"
                "Mixed types are allowed. Each cell reports its values in this same "
                "axis order."
            ),
            examples=[
                [
                    "country_wb_regions",
                    "https://vocab.evidence-repository.org/scheme/Themes",
                ]
            ],
        ),
    ],
    vocabulary: Annotated[
        HttpUrl,
        AfterValidator(_validate_vocab_host),
        Query(
            description=(
                "Vocabulary URI scoping concept-scheme axes to their members. "
                "Required when an axis is a concept-scheme URI. "
                f"Host must be a subdomain of `{settings.vocabulary_host}`."
            ),
            examples=[
                "https://vocab.evidence-repository.org/published/01935f56-2c8e-7000-8000-000000000001/vocabulary.ttl"
            ],
        ),
    ] = None,
) -> destiny_sdk.references.ReferenceCrossFacetResult:
    """Cross-tabulate two axes for references matching the query."""
    result = await reference_service.aggregate_cross_facet(
        query,
        axes,
        vocabulary_uri=str(vocabulary) if vocabulary else None,
    )
    return anti_corruption_service.cross_facet_to_sdk(result)


async def _enqueue_export_task(
    *,
    task: AsyncTaskiqDecoratedTask[Any, Any],
    export_id: destiny_sdk.UUID,
    task_kwargs: dict[str, object],
    fail: Callable[[destiny_sdk.UUID, str], Awaitable[object]],
    priority: TaskPriority = TaskPriority.HIGH,
) -> None:
    """
    Enqueue an export task, failing the job row and returning 503 if the broker is down.

    If the broker is unreachable the row would otherwise be stuck in `pending`
    forever, so flip it to `failed` and surface a retryable error to the caller.
    """
    try:
        await queue_task_with_trace(
            task,
            long_running=True,
            priority=priority,
            otel_enabled=settings.otel_enabled,
            **task_kwargs,
        )
    except Exception as exc:
        logger.exception(
            "Failed to enqueue export task",
            export_id=str(export_id),
        )
        await fail(export_id, f"Failed to enqueue export task: {exc}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not enqueue export job; please retry.",
        ) from exc


@search_exports_router.post(
    "/",
    status_code=status.HTTP_202_ACCEPTED,
    description=(
        "Queue an export job that produces a file of references matching the given "
        "search, in JSONL (default) or RIS via the `export_format` parameter. "
        "Accepts the same filter parameters as `/references/search/` without "
        "pagination. Searches matching more than "
        f"{settings.max_single_file_search_export_size:,} "
        "references are rejected unless the caller holds the "
        "`reference.large_export.requester` role or scope, which raises the limit to "
        f"{settings.max_search_export_size:,}. Returns the job id with "
        "`status: pending`; poll `GET /references/search/exports/{id}/` until the "
        "job completes."
    ),
)
async def request_search_export(
    search_export_service: Annotated[
        SearchExportService, Depends(search_export_service)
    ],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    entitlements: Annotated[frozenset[Entitlement], Depends(reference_reader_auth)],
    query: Annotated[SearchQuery, Depends(parse_search_query)],
    sort: SortParam = None,
    export_format: ExportFormat = ExportFormat.JSONL,
) -> destiny_sdk.references.SearchExportRead:
    """Queue a search export job and return its id and pending status."""
    n_references = await search_export_service.count(query)
    if (
        n_references > settings.max_single_file_search_export_size
        and Entitlement.LARGE_EXPORT_REQUESTER not in entitlements
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Search matches {n_references:,} references. Exporting more than "
                f"{settings.max_single_file_search_export_size:,} requires the "
                "reference.large_export.requester role or scope."
            ),
        )
    if n_references > settings.max_search_export_size:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Search matches {n_references:,} references, more than the "
                f"{settings.max_search_export_size:,} that can be exported."
            ),
        )
    search_export = await search_export_service.request_search_export(
        query,
        sort=sort,
        n_references=n_references,
        export_format=export_format,
    )
    await _enqueue_export_task(
        task=run_search_export_task,
        export_id=search_export.id,
        task_kwargs={
            "search_export_id": search_export.id,
            "entitlements": entitlements,
        },
        fail=search_export_service.fail,
        priority=(
            TaskPriority.HIGH
            if n_references <= settings.max_single_file_search_export_size
            else TaskPriority.NORMAL
        ),
    )
    return await anti_corruption_service.search_export_to_sdk(search_export)


@search_exports_router.get(
    "/{search_export_id}/",
    description=(
        "Get the status of a search export job. Each of its `chunks` includes a "
        "signed `result_url` once that chunk completes. Exports of up to "
        f"{settings.max_single_file_search_export_size:,} references are a single "
        "chunk, whose file is also given as the export's `result_url`. URLs are "
        "re-signed on each call, so an expired URL can be refreshed by polling again."
    ),
)
async def get_search_export(
    search_export_id: Annotated[
        destiny_sdk.UUID, Path(description="The ID of the search export job.")
    ],
    search_export_service: Annotated[
        SearchExportService, Depends(search_export_service)
    ],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.references.SearchExportRead:
    """Get the status of a search export job, including its signed URL."""
    search_export = await search_export_service.get(search_export_id)
    return await anti_corruption_service.search_export_to_sdk(search_export)


@reference_exports_router.post(
    "/",
    status_code=status.HTTP_202_ACCEPTED,
    description=(
        "Queue an export job that produces a file of the given references, in JSONL "
        "(default) or RIS via the `export_format` parameter. Accepts an explicit list "
        f"of reference IDs (at most {settings.max_reference_export_size:,}). Requests "
        "that are empty, exceed the limit, or name references that do not exist are "
        "rejected. Returns the job id with `status: pending`; poll "
        "`GET /references/exports/{id}/` until the job completes."
    ),
)
async def request_reference_export(
    reference_ids: Annotated[
        list[destiny_sdk.UUID],
        Body(
            min_length=1,
            max_length=settings.max_reference_export_size,
            description="The references to export.",
        ),
    ],
    reference_export_service: Annotated[
        ReferenceExportService, Depends(reference_export_service)
    ],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    entitlements: Annotated[frozenset[Entitlement], Depends(reference_reader_auth)],
    export_format: ExportFormat = ExportFormat.JSONL,
) -> destiny_sdk.references.ReferenceExportRead:
    """Queue a reference export job and return its id and pending status."""
    reference_export = await reference_export_service.request_reference_export(
        reference_ids,
        export_format=export_format,
    )
    await _enqueue_export_task(
        task=run_reference_export_task,
        export_id=reference_export.id,
        task_kwargs={
            "reference_export_id": reference_export.id,
            "entitlements": entitlements,
        },
        fail=reference_export_service.fail,
    )
    return await anti_corruption_service.reference_export_to_sdk(reference_export)


@reference_exports_router.get(
    "/{reference_export_id}/",
    description=(
        "Get the status of a reference export job. Once `status` is `completed`, the "
        "response includes a signed `result_url` for the produced export file. The URL "
        "is re-signed on each call, so an expired URL can be refreshed by polling."
    ),
)
async def get_reference_export(
    reference_export_id: Annotated[
        destiny_sdk.UUID, Path(description="The ID of the reference export job.")
    ],
    reference_export_service: Annotated[
        ReferenceExportService, Depends(reference_export_service)
    ],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.references.ReferenceExportRead:
    """Get the status of a reference export job, including its signed URL."""
    reference_export = await reference_export_service.get(reference_export_id)
    return await anti_corruption_service.reference_export_to_sdk(reference_export)


# NB it's important these occur before defining `/references/{reference_id}/` route
# to avoid route conflicts. Order matters for FastAPI route matching.
search_router.include_router(search_exports_router)
reference_router.include_router(search_router)
reference_router.include_router(reference_exports_router)


@reference_router.get("/{reference_id}/")
async def get_reference(
    reference_id: Annotated[
        destiny_sdk.UUID, Path(description="The ID of the reference.")
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    access_control_service: Annotated[
        ReferenceAccessControlService, Depends(reference_reader_access_control_service)
    ],
) -> destiny_sdk.references.Reference:
    """Get a reference by id."""
    reference = await reference_service.get_reference(reference_id)
    return await anti_corruption_service.reference_to_sdk(
        access_control_service.redact_reference(reference)
    )


class IdentifierLookupQueryParams(BaseModel):
    """Query parameters for looking up references by identifiers."""

    identifier: list[str] = Field(
        ...,
        description=(
            "A list of external identifier lookups. "
            "Can be provided in multiple query parameters or as a single "
            "csv string."
        ),
        examples=[
            "02e376ee-8374-4a8c-997f-9a813bc5b8f8",
            "doi:10.1000/abc123",
            "other:isbn:978-1-234-56789-0",
            "pm_id:123456,open_alex:W98765",
        ],
        max_length=settings.max_lookup_reference_query_length,
    )

    @field_validator("identifier", mode="before")
    @classmethod
    def parse_csv_validator(cls, v: list[str]) -> list[str]:
        """Parse a csv string to a list if given."""
        if len(v) == 1:
            return v[0].split(",")
        return v


def parse_identifiers(
    identifier_query: Annotated[IdentifierLookupQueryParams, Query()],
) -> list[destiny_sdk.identifiers.IdentifierLookup]:
    """Parse a list of identifier lookup strings into IdentifierLookup objects."""
    try:
        return [
            destiny_sdk.identifiers.IdentifierLookup.parse(identifier_string)
            for identifier_string in identifier_query.identifier
        ]
    except ValueError as exc:
        raise ParseError(detail=str(exc)) from exc


@reference_router.get("/")
@experimental
async def lookup_references(
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    access_control_service: Annotated[
        ReferenceAccessControlService, Depends(reference_reader_access_control_service)
    ],
    identifiers: Annotated[
        list[destiny_sdk.identifiers.IdentifierLookup], Depends(parse_identifiers)
    ],
) -> list[destiny_sdk.references.Reference]:
    """Get references given identifiers."""
    identifier_lookups = anti_corruption_service.identifier_lookups_from_sdk(
        identifiers
    )
    return [
        await anti_corruption_service.reference_to_sdk(
            access_control_service.redact_reference(reference)
        )
        for reference in await reference_service.get_references_from_identifiers(
            identifier_lookups
        )
    ]


@enhancement_request_automation_router.post(
    path="/", status_code=status.HTTP_201_CREATED
)
async def add_robot_automation(
    robot_automation: destiny_sdk.robots.RobotAutomationIn,
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    robot_service: Annotated[RobotService, Depends(robot_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.robots.RobotAutomation:
    """Add a robot automation."""
    automation = anti_corruption_service.robot_automation_from_sdk(robot_automation)
    added_automation = await reference_service.add_robot_automation(
        robot_service=robot_service, automation=automation
    )
    return anti_corruption_service.robot_automation_to_sdk(added_automation)


@enhancement_request_automation_router.put(
    path="/{automation_id}/", status_code=status.HTTP_201_CREATED
)
async def update_robot_automation(
    automation_id: Annotated[
        destiny_sdk.UUID, Path(description="The ID of the automation.")
    ],
    robot_automation: destiny_sdk.robots.RobotAutomationIn,
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    robot_service: Annotated[RobotService, Depends(robot_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.robots.RobotAutomation:
    """Update a robot automation."""
    automation = anti_corruption_service.robot_automation_from_sdk(
        robot_automation, automation_id=automation_id
    )
    updated_automation = await reference_service.update_robot_automation(
        automation=automation, robot_service=robot_service
    )
    return anti_corruption_service.robot_automation_to_sdk(updated_automation)


@enhancement_request_automation_router.get(path="/", status_code=status.HTTP_200_OK)
async def get_robot_automations(
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> list[destiny_sdk.robots.RobotAutomation]:
    """Get all robot automations."""
    automations = await reference_service.get_robot_automations()
    return [
        anti_corruption_service.robot_automation_to_sdk(automation)
        for automation in automations
    ]


@robot_enhancement_batch_router.post(
    "/",
    response_model=destiny_sdk.robots.RobotEnhancementBatch,
    summary="Request a batch of references to enhance.",
    responses={204: {"model": None}},
)
async def request_robot_enhancement_batch(
    robot_id: Annotated[
        destiny_sdk.UUID,
        Query(description="The ID of the robot."),
    ],
    caller_robot_id: Annotated[
        destiny_sdk.UUID | None, Depends(authenticated_robot_id)
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    blob_repository: Annotated[BlobRepository, Depends(blob_repository)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService,
        Depends(reference_anti_corruption_service),
    ],
    access_control_service: Annotated[
        ReferenceAccessControlService,
        Depends(reference_hybrid_access_control_service),
    ],
    limit: Annotated[
        int,
        Query(
            description="The maximum number of pending enhancements to return.",
        ),
    ] = settings.max_pending_enhancements_batch_size,
    lease: Annotated[
        datetime.timedelta,
        Query(
            description="The duration to lease the pending enhancements for, "
            "provided in ISO 8601 duration format.",
        ),
    ] = settings.default_pending_enhancement_lease_duration,
) -> destiny_sdk.robots.RobotEnhancementBatch | Response:
    """
    Request a batch of references to enhance.

    This endpoint is used by robots to poll for new enhancement requests.
    """
    _check_robot_owns_batches(caller_robot_id, robot_id)
    if limit > settings.max_pending_enhancements_batch_size:
        limit = settings.max_pending_enhancements_batch_size
        logger.warning(
            "Pending enhancements limit exceeded. "
            "Using max_pending_enhancements_batch_size: %d",
            limit,
        )
    robot_enhancement_batch = (
        await reference_service.claim_and_create_robot_enhancement_batch(
            robot_id=robot_id,
            limit=limit,
            lease_duration=lease,
            blob_repository=blob_repository,
            access_control_service=access_control_service,
        )
    )

    if not robot_enhancement_batch:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return await anti_corruption_service.robot_enhancement_batch_to_sdk_robot(
        robot_enhancement_batch
    )


@robot_enhancement_batch_router.patch(
    "/{robot_enhancement_batch_id}/renew-lease/",
    response_model=Annotated[
        str,
        Field(
            description="The new lease expiry timestamp.",
            examples=[utc_now().isoformat()],
        ),
    ],
    summary="Renew the lease on an existing batch of references to enhance",
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_409_CONFLICT: {
            "model": Annotated[
                APIExceptionContent,
                Field(
                    examples=[
                        {
                            "detail": (
                                conflict_msg
                                := "This batch has no pending enhancements. "
                                "They may have already expired or been completed."
                            )
                        }
                    ]
                ),
            ]
        }
    },
)
async def renew_robot_enhancement_batch_lease(
    robot_enhancement_batch_id: Annotated[
        destiny_sdk.UUID, Depends(permitted_robot_enhancement_batch_id)
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    lease: Annotated[
        datetime.timedelta,
        Query(
            description="The duration to lease the pending enhancements for, "
            "provided in ISO 8601 duration format."
        ),
    ] = settings.default_pending_enhancement_lease_duration,
) -> Response:
    """
    Renew the lease on an existing batch of references to enhance.

    This endpoint is used by robots to extend the lease on enhancement batches.
    """
    updated, expiry = await reference_service.renew_robot_enhancement_batch_lease(
        robot_enhancement_batch_id=robot_enhancement_batch_id,
        lease_duration=lease,
    )
    if not updated:
        return APIExceptionResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=APIExceptionContent(detail=conflict_msg),
        )
    return Response(
        content=expiry.isoformat(),
        status_code=status.HTTP_200_OK,
    )


@robot_enhancement_batch_router.get(
    "/{robot_enhancement_batch_id}/",
    response_model=destiny_sdk.robots.RobotEnhancementBatch,
    summary="Get an existing batch of references to enhance",
)
async def get_robot_enhancement_batch(
    robot_enhancement_batch_id: Annotated[
        destiny_sdk.UUID, Depends(permitted_robot_enhancement_batch_id)
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.robots.RobotEnhancementBatch:
    """
    Request an existing batch of references to enhance.

    This endpoint is used by robots to refresh signed urls on enhancement batches.
    """
    robot_enhancement_batch = await reference_service.get_robot_enhancement_batch(
        robot_enhancement_batch_id
    )
    return await anti_corruption_service.robot_enhancement_batch_to_sdk_robot(
        robot_enhancement_batch
    )


enhancement_request_router.include_router(enhancement_request_automation_router)


@enhancement_request_router.post(
    "/",
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_enhancement(
    enhancement_request_in: destiny_sdk.robots.EnhancementRequestIn,
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.robots.EnhancementRequestRead:
    """Request the creation of an enhancement against a provided reference id."""
    enhancement_request = (
        await reference_service.register_reference_enhancement_request(
            enhancement_request=anti_corruption_service.enhancement_request_from_sdk(
                enhancement_request_in
            ),
        )
    )

    return await anti_corruption_service.enhancement_request_to_sdk(enhancement_request)


@enhancement_request_router.get(
    "/{enhancement_request_id}/",
)
async def check_enhancement_request_status(
    enhancement_request_id: Annotated[
        destiny_sdk.UUID, Path(description="The ID of the batch enhancement request.")
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.robots.EnhancementRequestRead:
    """Check the status of a batch enhancement request."""
    enhancement_request = (
        await reference_service.get_enhancement_request_with_calculated_status(
            enhancement_request_id
        )
    )

    return await anti_corruption_service.enhancement_request_to_sdk(enhancement_request)


@enhancement_request_search_router.post(
    "/",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=None,
    responses={
        status.HTTP_200_OK: {"model": destiny_sdk.search.SearchResultTotal},
        status.HTTP_202_ACCEPTED: {
            "model": destiny_sdk.robots.SearchEnhancementRequestRead
        },
    },
)
async def request_search_enhancement(
    request_in: destiny_sdk.robots.SearchEnhancementRequestIn,
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    robot_service: Annotated[RobotService, Depends(robot_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    response: Response,
    *,
    dry_run: bool = False,
) -> (
    destiny_sdk.robots.SearchEnhancementRequestRead
    | destiny_sdk.search.SearchResultTotal
):
    """
    Request enhancements for every reference matching a search.

    With ``dry_run=true`` the matching count is returned synchronously and nothing is
    created. Otherwise the request is queued and its pollable status is returned.
    """
    await robot_service.get_robot_standalone(request_in.robot_id)
    if dry_run:
        total = await reference_service.count_search_matches(
            SearchQuery(query_string=request_in.search_query)
        )
        response.status_code = status.HTTP_200_OK
        return destiny_sdk.search.SearchResultTotal(
            count=total.value, is_lower_bound=total.relation != "eq"
        )

    enhancement_request = await reference_service.register_search_enhancement_request(
        anti_corruption_service.search_enhancement_request_from_sdk(request_in)
    )
    try:
        await queue_task_with_trace(
            run_search_enhancement_request_task,
            long_running=True,
            otel_enabled=settings.otel_enabled,
            enhancement_request_id=enhancement_request.id,
        )
    except Exception as exc:
        logger.exception(
            "Failed to enqueue search enhancement request task",
            enhancement_request_id=str(enhancement_request.id),
        )
        await reference_service.fail_search_enhancement_request(
            enhancement_request.id, f"Failed to enqueue collection task: {exc}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not enqueue search enhancement request; please retry.",
        ) from exc

    return anti_corruption_service.search_enhancement_request_to_sdk(
        enhancement_request, {}
    )


@enhancement_request_search_router.get("/{enhancement_request_id}/")
async def check_search_enhancement_request_status(
    enhancement_request_id: Annotated[
        destiny_sdk.UUID, Path(description="The ID of the search enhancement request.")
    ],
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
) -> destiny_sdk.robots.SearchEnhancementRequestRead:
    """Check the search and enhancement progress of a search enhancement request."""
    (
        enhancement_request,
        status_counts,
    ) = await reference_service.get_search_enhancement_request(enhancement_request_id)
    return anti_corruption_service.search_enhancement_request_to_sdk(
        enhancement_request, status_counts
    )


enhancement_request_router.include_router(enhancement_request_search_router)


@robot_enhancement_batch_router.post(
    "/{robot_enhancement_batch_id}/results/",
    status_code=status.HTTP_202_ACCEPTED,
)
async def fulfill_robot_enhancement_batch(
    robot_enhancement_batch_id: Annotated[
        destiny_sdk.UUID, Depends(permitted_robot_enhancement_batch_id)
    ],
    robot_result: destiny_sdk.robots.RobotEnhancementBatchResult,
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    response: Response,
) -> destiny_sdk.robots.RobotEnhancementBatchRead:
    """Receive the robot result and kick off importing the enhancements."""
    if robot_result.request_id != robot_enhancement_batch_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Request ID mismatch"
        )

    if robot_result.error:
        robot_enhancement_batch = (
            await reference_service.mark_robot_enhancement_batch_failed(
                robot_enhancement_batch_id=robot_enhancement_batch_id,
                error=robot_result.error.message,
            )
        )

        response.status_code = status.HTTP_200_OK
        return await anti_corruption_service.robot_enhancement_batch_to_sdk(
            robot_enhancement_batch
        )

    robot_enhancement_batch = await reference_service.get_robot_enhancement_batch(
        robot_enhancement_batch_id
    )

    try:
        await reference_service.update_pending_enhancements_status_for_robot_enhancement_batch(  # noqa: E501
            robot_enhancement_batch_id=robot_enhancement_batch.id,
            status=PendingEnhancementStatus.IMPORTING,
        )
    except StateTransitionError as e:
        logger.warning(
            "Failed to start importing robot enhancement batch results.",
            robot_enhancement_batch_id=str(robot_enhancement_batch_id),
            error=str(e),
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Cannot process results: {e}",
        ) from e

    await queue_task_with_trace(
        validate_and_import_robot_enhancement_batch_result,
        long_running=True,
        robot_enhancement_batch_id=robot_enhancement_batch_id,
        otel_enabled=settings.otel_enabled,
    )

    return await anti_corruption_service.robot_enhancement_batch_to_sdk(
        robot_enhancement_batch
    )


@deduplication_router.post(
    "/invoke/",
    status_code=status.HTTP_202_ACCEPTED,
)
async def invoke_deduplication_for_references(
    reference_ids: ReferenceIds,
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
) -> None:
    """Invoke the deduplication process."""
    logger.info(
        "Invoking deduplication for references.",
        n_references=len(reference_ids.reference_ids),
    )
    await reference_service.invoke_deduplication_for_references(reference_ids)


@deduplication_router.post(
    "/",
    status_code=status.HTTP_201_CREATED,
)
async def make_duplicate_decisions(
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
    anti_corruption_service: Annotated[
        ReferenceAntiCorruptionService, Depends(reference_anti_corruption_service)
    ],
    reference_duplicate_decisions: Annotated[
        list[destiny_sdk.deduplication.MakeDuplicateDecision],
        Field(min_length=1, max_length=10),
    ],
) -> list[destiny_sdk.deduplication.MakeDuplicateDecisionResult]:
    """
    Manually resolve deduplication for references.

    Decisions are processed sequentially in the order provided.

    Any decisions with determination `duplicate` must point `canonical_reference_id`
    to a reference that is already canonical. If this is not the case, the request
    will fail with a 422 error.

    If declaring a canonical reference as well as its duplicates in the same request,
    the canonical reference must be listed before any duplicates that point to it.

    This endpoint bypasses the conflict check that would otherwise create a
    decoupled decision, allowing destructive changes (e.g. reassigning a duplicate
    to a different canonical).
    """
    logger.info(
        "Resolving deduplication for references.",
        n_references=len(reference_duplicate_decisions),
    )
    duplicate_decisions = [
        anti_corruption_service.duplicate_decision_from_sdk_make(decision)
        for decision in reference_duplicate_decisions
    ]
    try:
        results = await reference_service.make_duplicate_decisions(duplicate_decisions)
    except DeduplicationValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        ) from e
    return [
        anti_corruption_service.duplicate_decision_to_sdk_make_result(result)
        for result in results
    ]


reference_router.include_router(deduplication_router)


@candidate_selection_router.post(
    "/candidates/",
    status_code=status.HTTP_200_OK,
)
@experimental
async def get_deduplication_candidates(
    request: CandidateSelectionRequest,
    reference_service: Annotated[ReferenceService, Depends(reference_service)],
) -> CandidateSelectionResult:
    """
    Return ranked candidate canonicals for a reference, for dedup evaluation.

    This is a read-only endpoint: it performs no deduplication and writes no
    duplicate-decision or candidate state. It runs the same Elasticsearch
    candidate query used by the nomination path and, by default, unions exact
    identifier matches from Postgres.

    Provide either a stored ``reference_id`` or an inline candidate-search
    payload. Inputs that fail the searchability gate return an empty candidate
    list with a reason rather than an error.
    """
    logger.info(
        "Retrieving deduplication candidates.",
        k=request.k,
        retrieval_policy=request.retrieval_policy,
    )
    try:
        return await reference_service.get_deduplication_candidates(request)
    except DeduplicationValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        ) from e


reference_router.include_router(candidate_selection_router)
