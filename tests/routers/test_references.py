"""Defines tests for the references router."""

import datetime
from collections.abc import AsyncGenerator
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from uuid import UUID, uuid7

import pytest
from destiny_sdk.enhancements import EnhancementType
from elasticsearch import AsyncElasticsearch
from fastapi import FastAPI, status
from httpx2 import ASGITransport, AsyncClient
from pydantic import HttpUrl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import InMemoryBroker

from app.api.exception_handlers import (
    es_exception_handler,
    invalid_payload_exception_handler,
    not_found_exception_handler,
    parse_error_exception_handler,
    sdk_to_domain_exception_handler,
)
from app.core.config import get_settings
from app.core.exceptions import (
    ESMalformedDocumentError,
    ESQueryError,
    InvalidPayloadError,
    NotFoundError,
    ParseError,
    SDKToDomainError,
)
from app.core.telemetry.taskiq import TaskPriority
from app.domain.references import routes as references
from app.domain.references.models.models import (
    DuplicateDecisionAuthority,
    DuplicateDecisionTrigger,
    DuplicateDetermination,
    EnhancementRequestSearchStatus,
    EnhancementRequestStatus,
    ExternalIdentifierAdapter,
    FacetResult,
    FacetTotals,
    LinkedExternalIdentifier,
    PendingEnhancementStatus,
    RobotEnhancementBatch,
    Visibility,
)
from app.domain.references.models.sql import Enhancement as SQLEnhancement
from app.domain.references.models.sql import EnhancementRequest as SQLEnhancementRequest
from app.domain.references.models.sql import (
    ExternalIdentifier,
)
from app.domain.references.models.sql import (
    PendingEnhancement as SQLPendingEnhancement,
)
from app.domain.references.models.sql import Reference as SQLReference
from app.domain.references.models.sql import (
    ReferenceDuplicateDecision as SQLReferenceDuplicateDecision,
)
from app.domain.references.models.sql import (
    RobotEnhancementBatch as SQLRobotEnhancementBatch,
)
from app.domain.references.models.sql import (
    SearchExport as SQLSearchExport,
)
from app.domain.references.service import ReferenceService
from app.domain.references.services.export_service import (
    ReferenceExportService,
    SearchExportService,
)
from app.domain.references.services.search_service import SearchService
from app.domain.robots.models.sql import Robot as SQLRobot
from app.persistence.blob.models import BlobSignedUrlType, BlobStorageFile
from app.persistence.blob.repository import BlobRepository
from app.persistence.es.persistence import (
    ESFacetBucket,
    ESHit,
    ESSearchResult,
    ESSearchTotal,
)
from app.tasks import broker
from app.utils.time_and_date import apply_positive_timedelta, iso8601_duration_adapter
from tests.factories import (
    ReferenceFactory,
    SearchEnhancementRequestFactory,
)

# Use the database session in all tests to set up the database manager.
pytestmark = pytest.mark.usefixtures("session")


@pytest.fixture
def app() -> FastAPI:
    """
    Create a FastAPI application instance for testing.

    Returns:
        FastAPI: FastAPI application instance.

    """
    app = FastAPI(
        exception_handlers={
            NotFoundError: not_found_exception_handler,
            SDKToDomainError: sdk_to_domain_exception_handler,
            InvalidPayloadError: invalid_payload_exception_handler,
            ESMalformedDocumentError: es_exception_handler,
            ESQueryError: es_exception_handler,
            ParseError: parse_error_exception_handler,
        }
    )

    app.include_router(references.reference_router, prefix="/v1")
    app.include_router(references.enhancement_request_router, prefix="/v1")
    app.include_router(references.robot_enhancement_batch_router, prefix="/v1")

    return app


@pytest.fixture
async def client(
    app: FastAPI,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> AsyncGenerator[AsyncClient]:
    """
    Create a test client for the FastAPI application.

    Args:
        app (FastAPI): FastAPI application instance.

    Returns:
        TestClient: Test client for the FastAPI application.

    """
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client


@pytest.fixture
def mock_blob_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a mock blob repository for generating signed urls."""

    class MockBlobRepository(BlobRepository):
        async def get_signed_url(
            self,
            file: BlobStorageFile,
            interaction_type: BlobSignedUrlType,
            content_disposition: str | None = "attachment",
        ) -> HttpUrl:
            del content_disposition
            return HttpUrl(f"http://signed/{file.filename}/{interaction_type}")

    monkeypatch.setattr(
        references,
        "BlobRepository",
        MockBlobRepository,
    )


async def add_reference(session: AsyncSession) -> SQLReference:
    """Add a reference to the database."""
    reference = SQLReference(visibility=Visibility.RESTRICTED)
    session.add(reference)
    await session.commit()
    return reference


async def add_robot(session: AsyncSession) -> SQLRobot:
    """Add a robot to the database."""
    robot = SQLRobot(
        client_secret="secret-secret",
        description="description",
        name="name",
        owner="owner",
    )
    session.add(robot)
    await session.commit()
    return robot


async def add_enhancement_request(
    session: AsyncSession, robot: SQLRobot, reference: SQLReference
) -> SQLEnhancementRequest:
    """Add an enhancement request to the database."""
    enhancement_request = SQLEnhancementRequest(
        reference_ids=[reference.id],
        robot_id=robot.id,
        request_status=EnhancementRequestStatus.RECEIVED,
    )
    session.add(enhancement_request)
    await session.commit()
    return enhancement_request


async def add_pending_enhancement(
    session: AsyncSession,
    reference: SQLReference,
    enhancement_request: SQLEnhancementRequest,
) -> SQLPendingEnhancement:
    """Add a pending enhancement to the database."""
    pending_enhancement = SQLPendingEnhancement(
        reference_id=reference.id,
        robot_id=enhancement_request.robot_id,
        enhancement_request_id=enhancement_request.id,
        status=PendingEnhancementStatus.PENDING,
        expires_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=10),
    )
    session.add(pending_enhancement)
    await session.commit()
    return pending_enhancement


async def add_robot_enhancement_batch(
    session: AsyncSession, pending_enhancement: SQLPendingEnhancement
):
    """Add a robot enhancement batch to the database."""
    robot_enhancement_batch = SQLRobotEnhancementBatch(
        robot_id=pending_enhancement.robot_id,
        pending_enhancements=[pending_enhancement],
        reference_data_file="azure://destiny-repository/robot_enhancement_batch_reference_data/some_fake_reference_data.jsonl",
        result_file="azure://destiny-repository/enhancement_result/some_fake_enhancement_results.jsonl",
    )
    pending_enhancement.robot_enhancement_batch_id = robot_enhancement_batch.id

    session.add(robot_enhancement_batch)
    session.add(pending_enhancement)
    await session.commit()
    return robot_enhancement_batch.to_domain()


@pytest.fixture
async def robot_enhancement_batch(session: AsyncSession) -> RobotEnhancementBatch:
    """Create a robot enhancement batch with one pending enhancement."""
    robot = await add_robot(session)
    reference = await add_reference(session)
    enhancement_request = await add_enhancement_request(session, robot, reference)
    pending_enhancement = await add_pending_enhancement(
        session, reference, enhancement_request
    )
    return await add_robot_enhancement_batch(session, pending_enhancement)


async def add_enhancement(session: AsyncSession, reference_id: UUID):
    """Add a basic enhancement to a reference."""
    enhancement_id = uuid7()
    enhancement = SQLEnhancement(
        id=enhancement_id,
        root_id=enhancement_id,
        reference_id=reference_id,
        visibility=Visibility.PUBLIC,
        source="test_source",
        enhancement_type=EnhancementType.ANNOTATION,
        content={
            "enhancement_type": "annotation",
            "annotations": [
                {
                    "annotation_type": "boolean",
                    "scheme": "test:scheme",
                    "label": "test_label",
                    "value": True,
                }
            ],
        },
    )

    session.add(enhancement)
    await session.commit()
    return enhancement


async def test_get_reference_with_enhancements_happy_path(
    session: AsyncSession, client: AsyncClient
):
    """Test requesting a single reference by id."""
    reference = await add_reference(session)
    enhancement = await add_enhancement(session, reference.id)

    response = await client.get(f"/v1/references/{reference.id}/")

    response_data = response.json()

    assert UUID(response_data["id"]) == reference.id
    assert UUID(response_data["enhancements"][0]["id"]) == enhancement.id


async def test_request_batch_enhancement_happy_path(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Test requesting a enhancement for multiple references."""
    # Add references to the database
    reference_1 = await add_reference(session)
    reference_2 = await add_reference(session)
    robot = await add_robot(session)
    enhancement_request_create = {
        "reference_ids": [str(reference_1.id), str(reference_2.id)],
        "robot_id": f"{robot.id}",
    }

    with patch("app.core.telemetry.fastapi.bound_contextvars") as mock_bound:
        response = await client.post(
            "/v1/enhancement-requests/", json=enhancement_request_create
        )
        found = any(
            "robot_id" in call.kwargs and call.kwargs["robot_id"] == str(robot.id)
            for call in mock_bound.call_args_list
        )
        assert found, "Expected 'robot_id' to be set in structlog contextvars"
        assert response.status_code == status.HTTP_202_ACCEPTED
        response_data = response.json()
    assert "id" in response_data
    assert response_data["request_status"] == EnhancementRequestStatus.RECEIVED
    assert response_data["reference_ids"] == [str(reference_1.id), str(reference_2.id)]

    assert isinstance(broker, InMemoryBroker)
    await broker.wait_all()


async def test_request_batch_enhancement_rejects_duplicate_reference_ids(
    client: AsyncClient,
) -> None:
    """Duplicate reference_ids in a batch request are rejected before the handler."""
    ref_id = str(uuid7())
    response = await client.post(
        "/v1/enhancement-requests/",
        json={"reference_ids": [ref_id, ref_id], "robot_id": str(uuid7())},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_request_search_enhancement_dry_run(
    app: FastAPI, client: AsyncClient
) -> None:
    """A dry run returns the match count (200) and does not register a request."""
    service = AsyncMock()
    service.count_search_matches.return_value = ESSearchTotal(value=5, relation="eq")
    app.dependency_overrides[references.reference_service] = lambda: service
    app.dependency_overrides[references.robot_service] = lambda: AsyncMock()

    response = await client.post(
        "/v1/enhancement-requests/search/",
        params={"dry_run": "true"},
        json={"robot_id": str(uuid7()), "search_query": "title:climate"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"count": 5, "is_lower_bound": False}
    service.register_search_enhancement_request.assert_not_called()


async def test_request_search_enhancement_enqueues(
    app: FastAPI, client: AsyncClient
) -> None:
    """A real request registers, enqueues the collection task, and returns 202."""
    request = SearchEnhancementRequestFactory.build(
        search_status=EnhancementRequestSearchStatus.PENDING
    )
    service = AsyncMock()
    service.register_search_enhancement_request.return_value = request
    app.dependency_overrides[references.reference_service] = lambda: service
    app.dependency_overrides[references.robot_service] = lambda: AsyncMock()

    task = references.run_search_enhancement_request_task
    with (
        # Let the real queueing helper run so its default priority is applied.
        patch.object(task, "kiq", AsyncMock()) as kiq,
        # The task object is shared across tests; clear any priority an earlier
        # test set.
        patch.dict(task.labels, {"priority": None}),
    ):
        response = await client.post(
            "/v1/enhancement-requests/search/",
            json={"robot_id": str(request.robot_id), "search_query": "title:climate"},
        )
        queued_priority = task.labels["priority"]

    assert response.status_code == status.HTTP_202_ACCEPTED
    body = response.json()
    assert body["id"] == str(request.id)
    assert body["search_status"] == EnhancementRequestSearchStatus.PENDING
    # Match count is not known until the collection task runs.
    assert body["n_matched"] is None
    kiq.assert_awaited_once()
    assert kiq.await_args
    assert kiq.await_args.kwargs["enhancement_request_id"] == request.id
    assert queued_priority == TaskPriority.NORMAL.value


async def test_request_search_enhancement_broker_down_fails_request(
    app: FastAPI, client: AsyncClient
) -> None:
    """If the broker is unreachable the request is failed and 503 returned."""
    request = SearchEnhancementRequestFactory.build(
        search_status=EnhancementRequestSearchStatus.PENDING, n_matched=5
    )
    service = AsyncMock()
    service.register_search_enhancement_request.return_value = request
    app.dependency_overrides[references.reference_service] = lambda: service
    app.dependency_overrides[references.robot_service] = lambda: AsyncMock()

    with patch.object(
        references, "queue_task_with_trace", AsyncMock(side_effect=RuntimeError("down"))
    ):
        response = await client.post(
            "/v1/enhancement-requests/search/",
            json={"robot_id": str(request.robot_id), "search_query": "title:climate"},
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    service.fail_search_enhancement_request.assert_awaited_once()


async def test_request_search_enhancement_unknown_robot(
    app: FastAPI, client: AsyncClient
) -> None:
    """An unknown robot is rejected up front, before any work is done."""
    service = AsyncMock()
    app.dependency_overrides[references.reference_service] = lambda: service
    # The real robot_service runs against an empty DB, so the robot is not found.

    response = await client.post(
        "/v1/enhancement-requests/search/",
        json={"robot_id": str(uuid7()), "search_query": "title:climate"},
    )

    # A body-referenced robot that doesn't exist is unprocessable, not a missing URL.
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    service.count_search_matches.assert_not_called()
    service.register_search_enhancement_request.assert_not_called()


async def test_check_search_enhancement_request_status(
    app: FastAPI, client: AsyncClient
) -> None:
    """The status endpoint reports search progress and the enhancement rollup."""
    request = SearchEnhancementRequestFactory.build(
        search_status=EnhancementRequestSearchStatus.COMPLETED,
        n_matched=3,
        request_status=EnhancementRequestStatus.PROCESSING,
    )
    service = AsyncMock()
    service.get_search_enhancement_request.return_value = (
        request,
        {PendingEnhancementStatus.COMPLETED: 3},
    )
    app.dependency_overrides[references.reference_service] = lambda: service

    response = await client.get(f"/v1/enhancement-requests/search/{request.id}/")

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["search_status"] == EnhancementRequestSearchStatus.COMPLETED
    assert body["request_status"] == EnhancementRequestStatus.PROCESSING
    assert body["n_enhancements_requested"] == 3
    assert body["enhancement_status_counts"] == {PendingEnhancementStatus.COMPLETED: 3}


async def test_add_robot_automation_happy_path(
    session: AsyncSession,
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test adding a robot automation."""
    robot = await add_robot(session)

    robot_automation_create = {
        "robot_id": str(robot.id),
        "query": {"match": {"robot_id": str(robot.id)}},
    }

    with patch("app.core.telemetry.fastapi.bound_contextvars") as mock_bound:
        response = await client.post(
            "/v1/enhancement-requests/automations/", json=robot_automation_create
        )
        found = any(
            "robot_id" in call.kwargs and call.kwargs["robot_id"] == str(robot.id)
            for call in mock_bound.call_args_list
        )
        assert found, "Expected 'robot_id' to be set in structlog contextvars"
        assert response.status_code == status.HTTP_201_CREATED
        response_data = response.json()
    assert UUID(response_data["robot_id"]) == robot.id
    assert response_data["query"] == robot_automation_create["query"]


async def test_add_robot_automation_missing_robot(
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test adding a robot automation with a missing robot."""
    robot_automation_create = {
        "robot_id": str(uuid7()),
        "query": {"match": {"robot_id": "some-robot-id"}},
    }

    response = await client.post(
        "/v1/enhancement-requests/automations/", json=robot_automation_create
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "robot" in response.json()["detail"].casefold()


async def test_add_robot_automation_invalid_query(
    session: AsyncSession,
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test adding a robot automation with an invalid query."""
    robot = await add_robot(session)

    robot_automation_create = {
        "robot_id": str(robot.id),
        "query": {"invalid": "query"},
    }

    response = await client.post(
        "/v1/enhancement-requests/automations/", json=robot_automation_create
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "DSL class `invalid` does not exist in query" in response.json()["detail"]

    robot_automation_create = {
        "robot_id": str(robot.id),
        "query": {"match": {"invalid": "value"}},
    }

    response = await client.post(
        "/v1/enhancement-requests/automations/", json=robot_automation_create
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert (
        "No field mapping can be found for the field with name [invalid]"
        in response.json()["detail"]
    )


async def test_update_robot_automation_happy_path(
    session: AsyncSession,
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test updating a robot automation."""
    robot = await add_robot(session)

    # First create an automation
    robot_automation_create = {
        "robot_id": str(robot.id),
        "query": {"match": {"robot_id": str(robot.id)}},
    }

    create_response = await client.post(
        "/v1/enhancement-requests/automations/", json=robot_automation_create
    )
    assert create_response.status_code == status.HTTP_201_CREATED
    automation_id = create_response.json()["id"]

    # Now update the automation
    robot_automation_update = {
        "robot_id": str(robot.id),
        "query": {"match": {"robot_id": "updated_query"}},
    }

    response = await client.put(
        f"/v1/enhancement-requests/automations/{automation_id}/",
        json=robot_automation_update,
    )

    assert response.status_code == status.HTTP_201_CREATED
    response_data = response.json()
    assert UUID(response_data["robot_id"]) == robot.id
    assert response_data["query"] == robot_automation_update["query"]
    assert UUID(response_data["id"]) == UUID(automation_id)


async def test_update_robot_automation_nonexistent_automation(
    session: AsyncSession,
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test updating a nonexistent robot automation."""
    robot = await add_robot(session)
    fake_automation_id = uuid7()

    robot_automation_update = {
        "robot_id": str(robot.id),
        "query": {"match": {"name": "updated_query"}},
    }

    response = await client.put(
        f"/v1/enhancement-requests/automations/{fake_automation_id}/",
        json=robot_automation_update,
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "automation" in response.json()["detail"].casefold()


async def test_update_robot_automation_missing_robot(
    session: AsyncSession,
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test updating a robot automation with a missing robot."""
    robot = await add_robot(session)

    # First create an automation
    robot_automation_create = {
        "robot_id": str(robot.id),
        "query": {"match": {"robot_id": str(robot.id)}},
    }

    create_response = await client.post(
        "/v1/enhancement-requests/automations/", json=robot_automation_create
    )
    assert create_response.status_code == status.HTTP_201_CREATED
    automation_id = create_response.json()["id"]

    # Now try to update with a nonexistent robot
    fake_robot_id = uuid7()
    robot_automation_update = {
        "robot_id": str(fake_robot_id),
        "query": {"match": {"name": "updated_query"}},
    }

    response = await client.put(
        f"/v1/enhancement-requests/automations/{automation_id}/",
        json=robot_automation_update,
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "robot" in response.json()["detail"].casefold()


async def test_get_robot_automations_empty_list(
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test getting robot automations when there are none."""
    response = await client.get("/v1/enhancement-requests/automations/")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == []


async def test_get_robot_automations_with_automations(
    session: AsyncSession,
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
) -> None:
    """Test getting robot automations when there are some."""
    robot = await add_robot(session)

    # Create first automation
    robot_automation_create_1 = {
        "robot_id": str(robot.id),
        "query": {"match": {"robot_id": "robot uno"}},
    }

    create_response_1 = await client.post(
        "/v1/enhancement-requests/automations/", json=robot_automation_create_1
    )
    assert create_response_1.status_code == status.HTTP_201_CREATED

    # Create second automation
    robot_automation_create_2 = {
        "robot_id": str(robot.id),
        "query": {"match": {"robot_id": "robot dos"}},
    }

    create_response_2 = await client.post(
        "/v1/enhancement-requests/automations/", json=robot_automation_create_2
    )
    assert create_response_2.status_code == status.HTTP_201_CREATED

    # Get all automations
    response = await client.get("/v1/enhancement-requests/automations/")

    assert response.status_code == status.HTTP_200_OK
    response_data = response.json()
    assert len(response_data) == 2

    # Check that both automations are returned
    automation_ids = {automation["id"] for automation in response_data}
    expected_ids = {create_response_1.json()["id"], create_response_2.json()["id"]}
    assert automation_ids == expected_ids

    # Check robot IDs are correct
    robot_ids = {UUID(automation["robot_id"]) for automation in response_data}
    expected_robot_ids = {robot.id, robot.id}
    assert robot_ids == expected_robot_ids


async def test_request_robot_enhancement_batch(
    session: AsyncSession,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """Test requesting a batch of pending enhancements for a robot."""
    # Set up test data
    robot = await add_robot(session)
    reference = await add_reference(session)
    enhancement_request = await add_enhancement_request(session, robot, reference)
    pending_enhancement = await add_pending_enhancement(
        session, reference, enhancement_request
    )
    robot_enhancement_batch = await add_robot_enhancement_batch(
        session, pending_enhancement
    )

    mock_claim = AsyncMock(return_value=robot_enhancement_batch)
    monkeypatch.setattr(
        ReferenceService, "claim_and_create_robot_enhancement_batch", mock_claim
    )

    response = await client.post(
        f"/v1/robot-enhancement-batches/?robot_id={robot.id}&limit=10&lease=PT5M"
    )

    assert response.status_code == status.HTTP_200_OK
    mock_claim.assert_awaited_once_with(
        robot_id=robot.id,
        limit=10,
        lease_duration=datetime.timedelta(minutes=5),
        blob_repository=ANY,
        access_control_service=ANY,
    )


async def test_request_robot_enhancement_batch_no_pending_enhancements(
    session: AsyncSession,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test requesting a batch when there are no pending enhancements."""
    robot = await add_robot(session)

    mock_claim = AsyncMock(return_value=None)
    monkeypatch.setattr(
        ReferenceService, "claim_and_create_robot_enhancement_batch", mock_claim
    )

    response = await client.post(
        f"/v1/robot-enhancement-batches/?robot_id={robot.id}&limit=10"
    )

    assert response.status_code == status.HTTP_204_NO_CONTENT
    mock_claim.assert_awaited_once()


async def test_request_robot_enhancement_batch_limit_exceeded(
    session: AsyncSession,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test requesting a batch with limit exceeding maximum allowed."""
    robot = await add_robot(session)

    mock_claim = AsyncMock(return_value=None)
    monkeypatch.setattr(
        ReferenceService, "claim_and_create_robot_enhancement_batch", mock_claim
    )

    # Request with a very high limit
    response = await client.post(
        f"/v1/robot-enhancement-batches/?robot_id={robot.id}&limit=99999"
    )

    assert response.status_code == status.HTTP_204_NO_CONTENT
    # Should be called with the capped limit, not the requested limit
    mock_claim.assert_awaited_once()
    call_args = mock_claim.call_args
    assert call_args.kwargs["limit"] == 10000  # Should be capped at max limit


async def test_request_robot_enhancement_batch_invalid_robot_id(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test requesting a batch with invalid robot ID format."""
    mock_claim = AsyncMock(return_value=None)
    monkeypatch.setattr(
        ReferenceService, "claim_and_create_robot_enhancement_batch", mock_claim
    )

    response = await client.post(
        "/v1/robot-enhancement-batches/?robot_id=invalid-uuid&limit=10"
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    mock_claim.assert_not_awaited()


async def test_request_robot_enhancement_batch_missing_robot_id(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test requesting a batch without robot_id parameter."""
    mock_claim = AsyncMock(return_value=None)
    monkeypatch.setattr(
        ReferenceService, "claim_and_create_robot_enhancement_batch", mock_claim
    )

    response = await client.post("/v1/robot-enhancement-batches/?limit=10")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    mock_claim.assert_not_awaited()


async def test_get_robot_enhancement_batch_happy_path(
    client: AsyncClient,
    robot_enhancement_batch: RobotEnhancementBatch,
    mock_blob_repository: None,  # noqa: ARG001
):
    """Test getting an existing robot batch by id."""
    response = await client.get(
        f"/v1/robot-enhancement-batches/{robot_enhancement_batch.id}/"
    )

    assert response.status_code == status.HTTP_200_OK

    response_data = response.json()
    assert response_data["id"] == str(robot_enhancement_batch.id)
    assert "signed" in response_data["reference_storage_url"]


async def test_lookup_references_multiple_identifiers(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Test lookup_references with multiple identifiers of different types."""
    # Add a reference with a UUID
    reference = await add_reference(session)
    # Add a reference with a DOI identifier (simulate by setting external identifier)
    doi_identifier = "10.1000/abc123"
    reference_doi = SQLReference(visibility=Visibility.RESTRICTED)
    session.add(reference_doi)
    await session.commit()
    # Simulate ExternalIdentifier for DOI
    external_identifier = ExternalIdentifier(
        reference_id=reference_doi.id,
        identifier=doi_identifier,
        identifier_type="doi",
    )
    session.add(external_identifier)
    await session.commit()

    identifiers = [str(reference.id), f"doi:{doi_identifier}"]
    response = await client.get(
        "/v1/references/",
        params={
            "identifier": identifiers,
        },
    )
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    returned_ids = {item["id"] for item in data}
    assert str(reference.id) in returned_ids
    assert str(reference_doi.id) in returned_ids


async def test_lookup_references_accepts_csv(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Test lookup_references accepts comma-separated identifiers."""
    # Add a reference with a UUID
    reference = await add_reference(session)
    # Add a reference with a DOI identifier (simulate by setting external identifier)
    doi_identifier = "10.1000/abc123"
    reference_doi = SQLReference(visibility=Visibility.RESTRICTED)
    session.add(reference_doi)
    await session.commit()
    # Simulate ExternalIdentifier for DOI
    external_identifier = ExternalIdentifier(
        reference_id=reference_doi.id,
        identifier=doi_identifier,
        identifier_type="doi",
    )
    session.add(external_identifier)
    await session.commit()

    response = await client.get(
        "/v1/references/",
        params={
            "identifier": f"{reference.id},doi:{doi_identifier}",
        },
    )
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    returned_ids = {item["id"] for item in data}
    assert str(reference.id) in returned_ids
    assert str(reference_doi.id) in returned_ids


async def test_lookup_references_by_url(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """A reference whose only identifier is a URL is returned by that URL."""
    url = "https://theses.example.edu/handle/1234/5678"
    reference = SQLReference(visibility=Visibility.RESTRICTED)
    session.add(reference)
    await session.commit()
    session.add(
        ExternalIdentifier(
            reference_id=reference.id,
            identifier=url,
            identifier_type="url",
        )
    )
    await session.commit()

    response = await client.get(
        "/v1/references/",
        params={"identifier": f"url:{url}"},
    )
    assert response.status_code == status.HTTP_200_OK
    assert [item["id"] for item in response.json()] == [str(reference.id)]


async def add_reference_with_identifier(
    session: AsyncSession, identifier: dict[str, str]
) -> SQLReference:
    """Store a reference whose identifier went through the SDK's canonical form."""
    reference = SQLReference(visibility=Visibility.RESTRICTED)
    session.add(reference)
    await session.commit()
    session.add(
        ExternalIdentifier.from_domain(
            LinkedExternalIdentifier(
                reference_id=reference.id,
                identifier=ExternalIdentifierAdapter.validate_python(identifier),
            )
        )
    )
    await session.commit()
    return reference


@pytest.mark.parametrize(
    ("stored", "lookup"),
    [
        (
            {"identifier_type": "doi", "identifier": "10.18743/pub.00054728"},
            "doi:10.18743/pub.00054728",
        ),
        (
            {"identifier_type": "doi", "identifier": "10.18743/PUB.00054728"},
            "doi:10.18743/PUB.00054728",
        ),
        (
            {"identifier_type": "doi", "identifier": "10.18743/pub.00054728"},
            "doi:https://doi.org/10.18743/Pub.00054728",
        ),
        (
            {"identifier_type": "doi", "identifier": "10.1000/Édition"},
            "doi:10.1000/ÉDITION",
        ),
        (
            {"identifier_type": "url", "identifier": "https://example.org/"},
            "url:https://example.org/",
        ),
        (
            {"identifier_type": "url", "identifier": "https://example.org/"},
            "url:https://example.org",
        ),
        (
            {"identifier_type": "url", "identifier": "https://example.org/a/b"},
            "url:https://EXAMPLE.org:443/a/b",
        ),
        ({"identifier_type": "pm_id", "identifier": "123456"}, "pm_id:123456"),
        (
            {"identifier_type": "open_alex", "identifier": "W2741809807"},
            "open_alex:W2741809807",
        ),
        (
            {"identifier_type": "open_alex", "identifier": "W2741809807"},
            "open_alex:https://openalex.org/W2741809807",
        ),
        (
            {
                "identifier_type": "other",
                "other_identifier_name": "isbn",
                "identifier": "978-1:234:5",
            },
            "other:isbn:978-1:234:5",
        ),
    ],
)
async def test_lookup_references_canonicalizes_lookup(
    session: AsyncSession,
    client: AsyncClient,
    stored: dict[str, str],
    lookup: str,
) -> None:
    """Any accepted form of an identifier finds the reference stored with it."""
    reference = await add_reference_with_identifier(session, stored)

    response = await client.get("/v1/references/", params={"identifier": lookup})

    assert response.status_code == status.HTTP_200_OK
    assert [item["id"] for item in response.json()] == [str(reference.id)]


@pytest.mark.parametrize("malformed", ["doi:not-a-doi", "pm_id:abc", "eric:ed123"])
async def test_lookup_references_malformed_typed_identifier_finds_nothing(
    session: AsyncSession,
    client: AsyncClient,
    malformed: str,
) -> None:
    """A value invalid for its type matches nothing; other identifiers still match."""
    reference = await add_reference_with_identifier(
        session, {"identifier_type": "doi", "identifier": "10.1000/abc123"}
    )

    response = await client.get(
        "/v1/references/",
        params={"identifier": [malformed, "doi:10.1000/abc123"]},
    )

    assert response.status_code == status.HTTP_200_OK
    assert [item["id"] for item in response.json()] == [str(reference.id)]


async def test_lookup_references_only_malformed_typed_identifier(
    client: AsyncClient,
) -> None:
    """A request with nothing valid to look up returns an empty list."""
    response = await client.get("/v1/references/", params={"identifier": "pm_id:abc"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == []


async def test_lookup_references_too_many_identifiers(
    client: AsyncClient,
) -> None:
    """Test lookup_references with too many identifiers."""
    too_many_identifiers = [
        str(uuid7())
        for _ in range(get_settings().max_lookup_reference_query_length + 1)
    ]
    response = await client.get(
        "/v1/references/",
        params={"identifier": too_many_identifiers},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    response = await client.get(
        "/v1/references/",
        params={"identifier": ",".join(too_many_identifiers)},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_lookup_references_invalid_identifier_format(
    client: AsyncClient,
) -> None:
    """Test lookup_references with an invalid identifier format."""
    invalid_identifier = "not-a-uuid"
    response = await client.get(
        "/v1/references/",
        params={"identifier": invalid_identifier},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Must be UUID" in response.text


async def test_get_robot_enhancement_batch_nonexistent_batch(client: AsyncClient):
    """Test getting a robot enhancement batch that does not exist."""
    response = await client.get(f"/v1/robot-enhancement-batches/{uuid7()}/")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "RobotEnhancementBatch" in response.json()["detail"]


async def test_robot_enhancement_batch_renew_lease(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    robot_enhancement_batch: RobotEnhancementBatch,
):
    """Test renewing a lease on a robot enhancement batch."""
    dt = datetime.timedelta(minutes=5)
    dt_iso = iso8601_duration_adapter.dump_python(dt, mode="json")
    expiry = apply_positive_timedelta(dt)
    mock_renew_lease = AsyncMock(return_value=(5, expiry))
    monkeypatch.setattr(
        ReferenceService, "renew_robot_enhancement_batch_lease", mock_renew_lease
    )

    response = await client.patch(
        f"/v1/robot-enhancement-batches/{robot_enhancement_batch.id}/renew-lease/?lease={dt_iso}"
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.text == expiry.isoformat()

    mock_renew_lease.assert_awaited_once_with(
        robot_enhancement_batch_id=robot_enhancement_batch.id,
        lease_duration=dt,
    )


async def test_robot_enhancement_batch_renew_lease_empty_response(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    robot_enhancement_batch: RobotEnhancementBatch,
):
    """Test renewing a lease on a robot enhancement batch with no renewals left."""
    dt = datetime.timedelta(minutes=5)
    dt_iso = iso8601_duration_adapter.dump_python(dt, mode="json")
    expiry = apply_positive_timedelta(dt)
    mock_renew_lease = AsyncMock(return_value=(0, expiry))
    monkeypatch.setattr(
        ReferenceService, "renew_robot_enhancement_batch_lease", mock_renew_lease
    )

    response = await client.patch(
        f"/v1/robot-enhancement-batches/{robot_enhancement_batch.id}/renew-lease/?lease={dt_iso}"
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert (
        response.json()["detail"] == "This batch has no pending enhancements. "
        "They may have already expired or been completed."
    )

    mock_renew_lease.assert_awaited_once_with(
        robot_enhancement_batch_id=robot_enhancement_batch.id,
        lease_duration=dt,
    )


@pytest.mark.parametrize("match_count", [0, 10_001])
async def test_search_references_reports_the_exact_total_and_the_window(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    match_count: int,
) -> None:
    """The exact match count and the pageable window describe different quantities."""
    monkeypatch.setattr(
        ReferenceService,
        "search_references",
        AsyncMock(
            return_value=ESSearchResult(
                hits=[], total=ESSearchTotal(value=match_count, relation="eq"), page=1
            )
        ),
    )
    response = await client.get("/v1/references/search/", params={"q": "test"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["total"] == {"count": match_count, "is_lower_bound": False}
    assert response.json()["page"]["max_result_window"] == 10_000


@pytest.mark.parametrize(
    ("params", "expected_status"),
    [
        ({"page": 500}, status.HTTP_200_OK),
        ({"page": 501}, status.HTTP_422_UNPROCESSABLE_CONTENT),
        ({"page": 334, "page_size": 30}, status.HTTP_200_OK),
        ({"page": 335, "page_size": 30}, status.HTTP_422_UNPROCESSABLE_CONTENT),
        ({"page_size": 100}, status.HTTP_200_OK),
        ({"page_size": 101}, status.HTTP_422_UNPROCESSABLE_CONTENT),
        ({"page_size": 0}, status.HTTP_422_UNPROCESSABLE_CONTENT),
    ],
)
async def test_search_references_bounds_the_page_at_the_result_window(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    params: dict[str, int],
    expected_status: int,
) -> None:
    """Reachable pages start within the window, including a final partial page."""
    mock_search = AsyncMock(
        return_value=ESSearchResult(
            hits=[], total=ESSearchTotal(value=10_001, relation="eq"), page=1
        )
    )
    monkeypatch.setattr(ReferenceService, "search_references", mock_search)
    response = await client.get(
        "/v1/references/search/", params={"q": "test", **params}
    )

    assert response.status_code == expected_status
    if expected_status == status.HTTP_200_OK:
        assert mock_search.call_args.kwargs["page_size"] == params.get("page_size", 20)


async def test_search_endpoints_read_the_window_at_request_time(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both endpoints read the window rather than assuming its current value."""
    monkeypatch.setattr(SearchService, "MAX_RESULT_WINDOW", 50)
    mock_search = AsyncMock(
        return_value=ESSearchResult(
            hits=[], total=ESSearchTotal(value=120, relation="eq"), page=1
        )
    )
    monkeypatch.setattr(ReferenceService, "search_references", mock_search)

    response = await client.get("/v1/references/search/", params={"q": "test"})
    assert response.json()["page"]["max_result_window"] == 50

    await client.get("/v1/references/search/ids/", params={"q": "test"})
    assert mock_search.call_args.kwargs["page_size"] == 50


async def test_search_reference_ids_returns_ids_only(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ids endpoint returns matching IDs in order without fetching references."""
    ref_a = ReferenceFactory.build()
    ref_b = ReferenceFactory.build()

    mock_search_result = ESSearchResult(
        hits=[
            ESHit(id=ref_a.id, score=2.0),
            ESHit(id=ref_b.id, score=1.0),
        ],
        total=ESSearchTotal(value=2, relation="eq"),
        page=1,
    )
    mock_search = AsyncMock(return_value=mock_search_result)
    monkeypatch.setattr(ReferenceService, "search_references", mock_search)
    mock_get_dedup = AsyncMock()
    monkeypatch.setattr(ReferenceService, "get_deduplicated_references", mock_get_dedup)

    response = await client.get("/v1/references/search/ids/", params={"q": "test"})

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["reference_ids"] == [str(ref_a.id), str(ref_b.id)]
    assert data["total"] == {"count": 2, "is_lower_bound": False}

    # IDs are read straight off the search hits — references are never fetched.
    mock_get_dedup.assert_not_awaited()
    mock_search.assert_awaited_once()
    assert mock_search.call_args.kwargs["page_size"] == SearchService.MAX_RESULT_WINDOW


async def test_search_reference_ids_maps_gte_total_to_lower_bound(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `gte` total surfaces as `is_lower_bound: true`; no live path emits `gte`."""
    reference = ReferenceFactory.build()
    mock_search_result = ESSearchResult(
        hits=[ESHit(id=reference.id, score=1.0)],
        total=ESSearchTotal(value=10000, relation="gte"),
        page=1,
    )
    monkeypatch.setattr(
        ReferenceService,
        "search_references",
        AsyncMock(return_value=mock_search_result),
    )

    response = await client.get("/v1/references/search/ids/", params={"q": "test"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["total"] == {"count": 10000, "is_lower_bound": True}


async def test_search_references_with_annotation_filters(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that annotation filters are correctly parsed and passed to the service."""
    reference = ReferenceFactory.build()

    # Create a mock search result
    mock_search_result = ESSearchResult(
        hits=[ESHit(id=reference.id, score=1.0)],
        total=ESSearchTotal(value=1, relation="eq"),
        page=1,
    )

    # Mock the service methods
    mock_search = AsyncMock(return_value=mock_search_result)
    monkeypatch.setattr(ReferenceService, "search_references", mock_search)
    mock_get_dedup = AsyncMock(return_value=[reference])
    monkeypatch.setattr(ReferenceService, "get_deduplicated_references", mock_get_dedup)

    # Test with annotation filters
    response = await client.get(
        "/v1/references/search/",
        params={
            "q": "test",
            "annotation": [
                "test:scheme/test_label",
                "another:scheme/another_label@0.8",
                "just_a_scheme@0.8",
                "test:scheme/label/with/lots/of/slashes",
            ],
        },
    )

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["total"]["count"] == 1

    # Verify the service was called with the correct annotation filters
    mock_search.assert_awaited_once()
    search_query = mock_search.call_args.args[0]
    assert len(search_query.annotation_filters) == 4

    # Check first annotation filter
    assert search_query.annotation_filters[0].scheme == "test:scheme"
    assert search_query.annotation_filters[0].label == "test_label"
    assert search_query.annotation_filters[0].score is None

    # Check second annotation filter with score
    assert search_query.annotation_filters[1].scheme == "another:scheme"
    assert search_query.annotation_filters[1].label == "another_label"
    assert search_query.annotation_filters[1].score == 0.8

    # Check third annotation filter without label is ignored
    assert search_query.annotation_filters[2].scheme == "just_a_scheme"
    assert not search_query.annotation_filters[2].label
    assert search_query.annotation_filters[2].score == 0.8

    # Check fourth annotation filter with slashes in label
    assert search_query.annotation_filters[3].scheme == "test:scheme"
    assert search_query.annotation_filters[3].label == "label/with/lots/of/slashes"
    assert search_query.annotation_filters[3].score is None


def _patch_search_scan(monkeypatch: pytest.MonkeyPatch, *pages: ESSearchResult) -> None:
    async def scan(*_: object, **__: object) -> AsyncGenerator[ESSearchResult, None]:
        for page in pages:
            yield page

    monkeypatch.setattr(SearchService, "scan", scan)


async def test_request_search_export_happy_path(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """Test queuing a reference export, then polling its completed status."""
    fake_reference_id = uuid7()
    fake_result_file = BlobStorageFile(
        location="azure",
        container="destiny-repository",
        path="search_exports",
        filename="fake.jsonl",
    )

    _patch_search_scan(
        monkeypatch,
        ESSearchResult(
            hits=[ESHit(id=fake_reference_id, score=1.0)],
            total=ESSearchTotal(value=1, relation="eq"),
            page=1,
        ),
    )
    monkeypatch.setattr(SearchExportService, "count", AsyncMock(return_value=1))
    monkeypatch.setattr(
        ReferenceExportService,
        "stream_export_file",
        AsyncMock(return_value=fake_result_file),
    )

    response = await client.post(
        "/v1/references/search/exports/",
        params={"q": "climate", "start_year": 2020},
    )
    assert response.status_code == status.HTTP_202_ACCEPTED
    body = response.json()
    export_id = body["id"]
    assert body["status"] == "pending"
    assert body["n_references"] == 1
    assert body["result_url"] is None
    assert body["chunks"] == []

    assert isinstance(broker, InMemoryBroker)
    await broker.wait_all()

    status_response = await client.get(f"/v1/references/search/exports/{export_id}/")
    assert status_response.status_code == status.HTTP_200_OK
    status_body = status_response.json()
    assert status_body["status"] == "completed"
    assert status_body["n_references"] == 1
    assert status_body["result_url"] is not None
    assert status_body["error"] is None
    [chunk] = status_body["chunks"]
    assert chunk["status"] == "completed"
    assert chunk["chunk_index"] == 0
    assert chunk["n_references"] == 1
    assert chunk["result_url"] is not None


async def test_request_search_export_marks_failed_on_error(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """Test that a failure during the export job is reflected via the status API."""
    monkeypatch.setattr(
        SearchService, "scan", MagicMock(side_effect=RuntimeError("kaboom"))
    )

    response = await client.post(
        "/v1/references/search/exports/", params={"q": "climate"}
    )
    assert response.status_code == status.HTTP_202_ACCEPTED
    export_id = response.json()["id"]

    assert isinstance(broker, InMemoryBroker)
    await broker.wait_all()

    status_response = await client.get(f"/v1/references/search/exports/{export_id}/")
    status_body = status_response.json()
    assert status_body["status"] == "failed"
    assert status_body["result_url"] is None
    assert "kaboom" in status_body["error"]


async def test_search_export_chunk_failure_points_to_chunks(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """Test that a failed chunk fails the export and carries the real error."""
    _patch_search_scan(monkeypatch)
    monkeypatch.setattr(
        ReferenceExportService,
        "stream_export_file",
        AsyncMock(side_effect=RuntimeError("kaboom")),
    )

    response = await client.post(
        "/v1/references/search/exports/", params={"q": "climate"}
    )
    export_id = response.json()["id"]

    assert isinstance(broker, InMemoryBroker)
    await broker.wait_all()

    status_body = (
        await client.get(f"/v1/references/search/exports/{export_id}/")
    ).json()
    assert status_body["status"] == "failed"
    assert "see chunks" in status_body["error"]
    assert "kaboom" in status_body["chunks"][0]["error"]


async def test_request_search_export_over_single_file_requires_entitlement(
    session: AsyncSession,
    app: FastAPI,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers without the entitlement can't export more than a single file."""
    app.dependency_overrides[references.reference_reader_auth] = lambda: frozenset()
    monkeypatch.setattr(
        SearchExportService,
        "count",
        AsyncMock(
            return_value=references.settings.max_single_file_search_export_size + 1
        ),
    )

    response = await client.post(
        "/v1/references/search/exports/", params={"q": "climate"}
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert not (await session.execute(select(SQLSearchExport))).scalars().all()


async def test_request_search_export_rejects_over_max_size(
    session: AsyncSession,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entitled callers still can't export more than the configured maximum."""
    monkeypatch.setattr(
        SearchExportService,
        "count",
        AsyncMock(return_value=references.settings.max_search_export_size + 1),
    )

    response = await client.post(
        "/v1/references/search/exports/", params={"q": "climate"}
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not (await session.execute(select(SQLSearchExport))).scalars().all()


async def test_request_search_export_rejects_empty_query(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """Empty `q` returns 422 from FastAPI's min_length validation."""
    response = await client.post("/v1/references/search/exports/", params={"q": ""})
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_search_references_rejects_malformed_annotation(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
) -> None:
    """Search returns 400 on malformed annotation — was a 500 before parse hardening."""
    response = await client.get(
        "/v1/references/search/",
        params={"q": "climate", "annotation": "inclusion:destiny@notanumber"},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


async def test_search_references_rejects_inverted_year_range(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
) -> None:
    """Search returns 400 on end < start — was a 500 before parse hardening."""
    response = await client.get(
        "/v1/references/search/",
        params={"q": "climate", "start_year": 2025, "end_year": 2020},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


async def test_request_search_export_rejects_malformed_annotation(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """A malformed annotation filter returns 400 at request time, not job failure."""
    response = await client.post(
        "/v1/references/search/exports/",
        params={"q": "climate", "annotation": "inclusion:destiny@notanumber"},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


async def test_request_search_export_rejects_inverted_year_range(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """An inverted publication year range returns 400 at request time."""
    response = await client.post(
        "/v1/references/search/exports/",
        params={"q": "climate", "start_year": 2025, "end_year": 2020},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


async def test_request_search_export_marks_failed_when_enqueue_fails(
    session: AsyncSession,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """If queueing the task fails, the row is flipped to failed and 503 returned."""
    monkeypatch.setattr(
        references,
        "queue_task_with_trace",
        AsyncMock(side_effect=RuntimeError("broker down")),
    )

    response = await client.post(
        "/v1/references/search/exports/", params={"q": "climate"}
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    rows = (await session.execute(select(SQLSearchExport))).scalars().all()
    assert len(rows) == 1
    assert "broker down" in rows[0].error


@pytest.mark.parametrize(
    ("over_single_file_size", "expected_priority"),
    [(0, TaskPriority.HIGH), (1, TaskPriority.NORMAL)],
)
async def test_request_search_export_priority_depends_on_size(
    session: AsyncSession,  # noqa: ARG001
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    over_single_file_size: int,
    expected_priority: TaskPriority,
) -> None:
    """Only exports that fit in a single file are queued at high priority."""
    monkeypatch.setattr(
        SearchExportService,
        "count",
        AsyncMock(
            return_value=references.settings.max_single_file_search_export_size
            + over_single_file_size
        ),
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(references, "queue_task_with_trace", enqueue)

    response = await client.post(
        "/v1/references/search/exports/", params={"q": "climate"}
    )

    assert response.status_code == status.HTTP_202_ACCEPTED
    enqueue.assert_awaited_once()
    assert enqueue.await_args
    assert enqueue.await_args.kwargs["priority"] == expected_priority


async def test_get_search_export_pending_has_no_url(
    session: AsyncSession,
    client: AsyncClient,
    mock_blob_repository: None,  # noqa: ARG001
) -> None:
    """A pending export exposes no signed URL until the file is ready."""
    export = SQLSearchExport(query="climate")
    session.add(export)
    await session.commit()

    response = await client.get(f"/v1/references/search/exports/{export.id}/")
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["status"] == "pending"
    assert body["result_url"] is None
    assert body["n_references"] is None
    assert body["chunks"] == []


async def test_make_duplicate_decisions_mark_canonical_and_duplicate(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Test marking one reference canonical, then another as its duplicate."""
    canonical_ref = await add_reference(session)
    duplicate_ref = await add_reference(session)

    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(canonical_ref.id),
                "duplicate_determination": "canonical",
            }
        ],
    )
    assert response.status_code == status.HTTP_201_CREATED
    results = response.json()
    assert len(results) == 1
    assert results[0]["reference_id"] == str(canonical_ref.id)
    assert results[0]["outcome"] == "canonical"
    assert results[0]["active_decision"] is True
    assert results[0]["canonical_reference_id"] is None
    assert results[0]["decision_authority"] == DuplicateDecisionAuthority.PERSON
    assert results[0]["decision_trigger"] == DuplicateDecisionTrigger.MANUAL_API

    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(duplicate_ref.id),
                "duplicate_determination": "duplicate",
                "canonical_reference_id": str(canonical_ref.id),
            }
        ],
    )
    assert response.status_code == status.HTTP_201_CREATED
    results = response.json()
    assert len(results) == 1
    assert results[0]["reference_id"] == str(duplicate_ref.id)
    assert results[0]["outcome"] == "duplicate"
    assert results[0]["active_decision"] is True
    assert results[0]["canonical_reference_id"] == str(canonical_ref.id)


async def test_make_duplicate_decisions_multiple_in_one_call(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """
    Test that multiple decisions can be submitted in a single call.

    Canonical must appear before the duplicate that references it.
    """
    canonical_ref = await add_reference(session)
    duplicate_ref = await add_reference(session)

    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(canonical_ref.id),
                "duplicate_determination": "canonical",
            },
            {
                "reference_id": str(duplicate_ref.id),
                "duplicate_determination": "duplicate",
                "canonical_reference_id": str(canonical_ref.id),
            },
        ],
    )

    assert response.status_code == status.HTTP_201_CREATED
    results = response.json()
    assert len(results) == 2
    outcomes = {r["reference_id"]: r["outcome"] for r in results}
    assert outcomes[str(canonical_ref.id)] == "canonical"
    assert outcomes[str(duplicate_ref.id)] == "duplicate"


async def test_make_duplicate_decisions_multiple_wrong_order(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Duplicate before its canonical in the same request should fail."""
    canonical_ref = await add_reference(session)
    duplicate_ref = await add_reference(session)

    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(duplicate_ref.id),
                "duplicate_determination": "duplicate",
                "canonical_reference_id": str(canonical_ref.id),
            },
            {
                "reference_id": str(canonical_ref.id),
                "duplicate_determination": "canonical",
            },
        ],
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "non-canonical" in response.json()["detail"]


async def test_make_duplicate_decisions_not_a_canonical_reference(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Test making a duplicate decision pointing to a non-canonical reference."""
    target_ref = await add_reference(session)
    duplicate_ref = await add_reference(session)

    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(duplicate_ref.id),
                "duplicate_determination": "duplicate",
                "canonical_reference_id": str(target_ref.id),
            }
        ],
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "non-canonical" in response.json()["detail"]


async def test_make_duplicate_decisions_nonexistent_reference(
    client: AsyncClient,
) -> None:
    """Test making a decision for a reference that doesn't exist."""
    fake_id = uuid7()
    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(fake_id),
                "duplicate_determination": "canonical",
            }
        ],
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert str(fake_id) in response.json()["detail"]


async def test_make_duplicate_decisions_duplicate_without_canonical_id(
    client: AsyncClient,
) -> None:
    """Test duplicate without canonical_reference_id fails validation."""
    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(uuid7()),
                "duplicate_determination": "duplicate",
            }
        ],
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_make_duplicate_decisions_empty_list(
    client: AsyncClient,
) -> None:
    """Test that an empty list of decisions fails validation."""
    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[],
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_make_duplicate_decisions_resolve_duplicate_to_canonical(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Manual endpoint can override a DUPLICATE decision to CANONICAL."""
    canonical_ref = await add_reference(session)
    duplicate_ref = await add_reference(session)

    # Set up canonical_ref as CANONICAL
    session.add(
        SQLReferenceDuplicateDecision(
            reference_id=canonical_ref.id,
            duplicate_determination=DuplicateDetermination.CANONICAL,
            active_decision=True,
            candidate_canonical_ids=[],
        )
    )
    # Set up duplicate_ref as DUPLICATE of canonical_ref
    session.add(
        SQLReferenceDuplicateDecision(
            reference_id=duplicate_ref.id,
            duplicate_determination=DuplicateDetermination.DUPLICATE,
            canonical_reference_id=canonical_ref.id,
            active_decision=True,
            candidate_canonical_ids=[],
        )
    )
    await session.commit()

    # Resolve: mark the duplicate as canonical
    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(duplicate_ref.id),
                "duplicate_determination": "canonical",
            }
        ],
    )
    assert response.status_code == status.HTTP_201_CREATED
    results = response.json()
    assert len(results) == 1
    assert results[0]["reference_id"] == str(duplicate_ref.id)
    assert results[0]["outcome"] == "canonical"
    assert results[0]["active_decision"] is True
    assert results[0]["canonical_reference_id"] is None


async def test_make_duplicate_decisions_resolve_duplicate_to_different_canonical(
    session: AsyncSession,
    client: AsyncClient,
) -> None:
    """Manual endpoint can change which canonical a DUPLICATE points to."""
    canonical_a = await add_reference(session)
    canonical_b = await add_reference(session)
    duplicate_ref = await add_reference(session)

    # Set up both canonicals
    session.add(
        SQLReferenceDuplicateDecision(
            reference_id=canonical_a.id,
            duplicate_determination=DuplicateDetermination.CANONICAL,
            active_decision=True,
            candidate_canonical_ids=[],
        )
    )
    session.add(
        SQLReferenceDuplicateDecision(
            reference_id=canonical_b.id,
            duplicate_determination=DuplicateDetermination.CANONICAL,
            active_decision=True,
            candidate_canonical_ids=[],
        )
    )
    # Set up duplicate_ref as DUPLICATE of canonical_a
    session.add(
        SQLReferenceDuplicateDecision(
            reference_id=duplicate_ref.id,
            duplicate_determination=DuplicateDetermination.DUPLICATE,
            canonical_reference_id=canonical_a.id,
            active_decision=True,
            candidate_canonical_ids=[],
        )
    )
    await session.commit()

    # Resolve: change duplicate to point to canonical_b
    response = await client.post(
        "/v1/references/duplicate-decisions/",
        json=[
            {
                "reference_id": str(duplicate_ref.id),
                "duplicate_determination": "duplicate",
                "canonical_reference_id": str(canonical_b.id),
            }
        ],
    )
    assert response.status_code == status.HTTP_201_CREATED
    results = response.json()
    assert len(results) == 1
    assert results[0]["reference_id"] == str(duplicate_ref.id)
    assert results[0]["outcome"] == "duplicate"
    assert results[0]["active_decision"] is True
    assert results[0]["canonical_reference_id"] == str(canonical_b.id)


FACET_VOCAB_URI = "https://vocab.evidence-repository.org/vocabulary/v1"


async def test_search_facets_concepts_happy_path(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concept facet counts are surfaced under `facets.concepts`."""
    from app.domain.references.models.models import FacetType

    buckets = [
        ESFacetBucket(key="http://example.org/concept/a", count=5),
        ESFacetBucket(key="http://example.org/concept/b", count=2),
    ]
    mock_aggregate = AsyncMock(
        return_value=FacetResult(buckets={FacetType.CONCEPTS: buckets})
    )
    monkeypatch.setattr(ReferenceService, "aggregate_facets", mock_aggregate)

    response = await client.get(
        "/v1/references/search/facets/",
        params={"q": "climate", "facet": "concepts", "vocabulary": FACET_VOCAB_URI},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body == {
        "concepts": [
            {"concept": "http://example.org/concept/a", "count": 5},
            {"concept": "http://example.org/concept/b", "count": 2},
        ],
    }

    # Service was called with the parsed SearchQuery and the requested facets.
    mock_aggregate.assert_awaited_once()
    search_query, facets = mock_aggregate.call_args.args
    assert search_query.query_string == "climate"
    assert list(facets) == [FacetType.CONCEPTS]


async def test_search_facets_concepts_and_countries(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concept and country facets are surfaced together under their own keys."""
    from app.domain.references.models.models import FacetType

    mock_aggregate = AsyncMock(
        return_value=FacetResult(
            buckets={
                FacetType.CONCEPTS: [
                    ESFacetBucket(key="http://example.org/c/a", count=7)
                ],
                FacetType.COUNTRIES: [
                    ESFacetBucket(key="KE", count=3),
                    ESFacetBucket(key="UG", count=1),
                ],
            },
            totals=FacetTotals(
                search=ESSearchTotal(value=12, relation="eq"),
                mapped=ESSearchTotal(value=4, relation="eq"),
            ),
        )
    )
    monkeypatch.setattr(ReferenceService, "aggregate_facets", mock_aggregate)

    response = await client.get(
        "/v1/references/search/facets/",
        params=[
            ("q", "climate"),
            ("facet", "concepts"),
            ("facet", "countries"),
            ("vocabulary", FACET_VOCAB_URI),
            ("totals", "true"),
        ],
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "totals": {
            "search": {"count": 12, "is_lower_bound": False},
            "mapped": {"count": 4, "is_lower_bound": False},
        },
        "concepts": [{"concept": "http://example.org/c/a", "count": 7}],
        "countries": [
            {"country": "KE", "count": 3},
            {"country": "UG", "count": 1},
        ],
    }

    _, facets = mock_aggregate.call_args.args
    assert list(facets) == [FacetType.CONCEPTS, FacetType.COUNTRIES]
    assert mock_aggregate.call_args.kwargs["include_totals"] is True


async def test_search_facets_unrequested_keys_omitted(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Facet keys not asked for are stripped from the response (not set to null)."""
    from app.domain.references.models.models import FacetType

    mock_aggregate = AsyncMock(
        return_value=FacetResult(buckets={FacetType.CONCEPTS: []})
    )
    monkeypatch.setattr(ReferenceService, "aggregate_facets", mock_aggregate)

    response = await client.get(
        "/v1/references/search/facets/",
        params={"q": "climate", "facet": "concepts", "vocabulary": FACET_VOCAB_URI},
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"concepts": []}


async def test_search_facets_requires_facet_param(client: AsyncClient) -> None:
    """Missing `facet=` is rejected by FastAPI validation."""
    response = await client.get(
        "/v1/references/search/facets/", params={"q": "climate"}
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_search_facets_rejects_unknown_facet(client: AsyncClient) -> None:
    """An unsupported `facet=` value is rejected at the enum boundary."""
    response = await client.get(
        "/v1/references/search/facets/",
        params={"q": "climate", "facet": "bogus"},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_search_facets_rejects_empty_query(client: AsyncClient) -> None:
    """The shared `q` validation (min_length=1) applies to the facets endpoint too."""
    response = await client.get(
        "/v1/references/search/facets/",
        params={"q": "", "facet": "concepts"},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
