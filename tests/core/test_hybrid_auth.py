"""
Test Known Robot Hybrid Auth.

Successful authentication is via HMAC on a registered robot,
or a successful JWT authentication.
"""

import datetime
from collections.abc import AsyncGenerator, Callable
from unittest.mock import AsyncMock
from uuid import uuid7

import destiny_sdk
import pytest
from elasticsearch import AsyncElasticsearch
from fastapi import FastAPI, status
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import AuthRole, AuthScope
from app.api.auth import settings as auth_settings
from app.core.config import Environment
from app.domain.references.models.models import (
    EnhancementRequestStatus,
    PendingEnhancementStatus,
)
from app.domain.references.models.sql import (
    EnhancementRequest as SQLEnhancementRequest,
)
from app.domain.references.models.sql import (
    PendingEnhancement as SQLPendingEnhancement,
)
from app.domain.references.models.sql import Reference as SQLReference
from app.domain.references.models.sql import (
    RobotEnhancementBatch as SQLRobotEnhancementBatch,
)
from app.domain.references.routes import (
    enhancement_request_router,
    robot_enhancement_batch_router,
)
from app.domain.references.service import ReferenceService
from app.domain.robots.models.sql import Robot as SQLRobot


@pytest.fixture
def hmac_app() -> FastAPI:
    """
    Create a FastAPI application instance for testing HMAC authentication.

    Returns:
        FastAPI: FastAPI app with test router configured with HMAC auth.

    """
    app = FastAPI(title="Test HMAC Auth")
    app.include_router(enhancement_request_router, prefix="/v1")
    app.include_router(robot_enhancement_batch_router, prefix="/v1")
    return app


@pytest.fixture
async def client(hmac_app: FastAPI) -> AsyncGenerator[AsyncClient]:
    """
    Create a test client for the FastAPI application.

    Args:
        app (FastAPI): FastAPI application instance.

    Returns:
        TestClient: Test client for the FastAPI application.

    """
    async with AsyncClient(
        transport=ASGITransport(app=hmac_app),
        base_url="http://test",
    ) as client:
        yield client


@pytest.fixture
async def registered_robot(session: AsyncSession) -> SQLRobot:
    """Create a registered robot for testing."""
    robot = SQLRobot(
        client_secret="secret-secret",
        description="it's a robot",
        name="robot",
        owner="owner",
    )
    session.add(robot)
    await session.commit()
    return robot


@pytest.fixture
def registered_robot_auth(
    registered_robot: SQLRobot,
) -> destiny_sdk.client.HMACSigningAuth:
    """Sign requests as the registered robot."""
    return destiny_sdk.client.HMACSigningAuth(
        client_id=registered_robot.id, secret_key=registered_robot.client_secret
    )


@pytest.fixture
async def other_robot(session: AsyncSession) -> SQLRobot:
    """Create a second registered robot for testing."""
    robot = SQLRobot(
        client_secret="other-secret",
        description="it's another robot",
        name="other robot",
        owner="owner",
    )
    session.add(robot)
    await session.commit()
    return robot


@pytest.fixture
async def reference(session: AsyncSession) -> SQLReference:
    """Create a reference for testing."""
    ref = SQLReference(visibility=destiny_sdk.visibility.Visibility.PUBLIC)
    session.add(ref)
    await session.commit()
    return ref


@pytest.fixture
async def enhancement_request(
    session: AsyncSession, registered_robot: SQLRobot, reference: SQLReference
) -> SQLEnhancementRequest:
    """Create an enhancement request for testing."""
    request = SQLEnhancementRequest(
        reference_ids=[reference.id],
        robot_id=registered_robot.id,
        request_status=EnhancementRequestStatus.ACCEPTED,
        enhancement_parameters={},
    )
    session.add(request)
    await session.commit()
    return request


@pytest.fixture
async def other_robots_work(
    session: AsyncSession, other_robot: SQLRobot, reference: SQLReference
) -> SQLPendingEnhancement:
    """Create a pending enhancement leased to the other robot in a batch."""
    pending_enhancement = SQLPendingEnhancement(
        reference_id=reference.id,
        robot_id=other_robot.id,
        status=PendingEnhancementStatus.PROCESSING,
        source="test",
        expires_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=1),
        robot_enhancement_batch=SQLRobotEnhancementBatch(robot_id=other_robot.id),
    )
    session.add(pending_enhancement)
    await session.commit()
    return pending_enhancement


@pytest.fixture
def auth_settings_production():
    """Set auth settings to production and reset after test."""
    auth_settings.env = Environment.PRODUCTION
    yield
    auth_settings.__init__()  # type: ignore[call-args, misc]


@pytest.fixture
def configured_jwt_auth(fake_application_id: str):
    """Configure JWT auth settings for testing."""
    auth_settings.env = Environment.PRODUCTION
    auth_settings.auth_provider = "azure"  # Explicitly use Azure for these tests
    auth_settings.azure_application_id = fake_application_id
    yield
    auth_settings.__init__()  # type: ignore[call-args, misc]


async def test_hmac_multi_client_authentication_happy_path(
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001
    registered_robot: SQLRobot,
    enhancement_request: SQLEnhancementRequest,
) -> None:
    """Test authentication is successful when signature is correct."""
    auth = destiny_sdk.client.HMACSigningAuth(
        client_id=registered_robot.id, secret_key=registered_robot.client_secret
    )

    response = await client.get(
        f"/v1/enhancement-requests/{enhancement_request.id}/",
        auth=auth,
    )

    assert response.status_code == status.HTTP_200_OK


async def test_hmac_multi_client_authentication_robot_does_not_exist(
    client: AsyncClient,
    session: AsyncSession,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001,
    enhancement_request: SQLEnhancementRequest,
) -> None:
    """Test authentication fails when robot does not exist."""
    auth = destiny_sdk.client.HMACSigningAuth(client_id=uuid7(), secret_key="nonsense")

    response = await client.get(
        f"/v1/enhancement-requests/{enhancement_request.id}/",
        auth=auth,
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


async def test_hmac_multi_client_authentication_robot_secret_mismatch(
    client: AsyncClient,
    auth_settings_production: None,  # noqa: ARG001
    registered_robot: SQLRobot,
    enhancement_request: SQLEnhancementRequest,
) -> None:
    """Test authentication fails when signature is correct but secret is wrong."""
    auth = destiny_sdk.client.HMACSigningAuth(
        client_id=registered_robot.id, secret_key="wrong-secret"
    )

    response = await client.get(
        f"/v1/enhancement-requests/{enhancement_request.id}/",
        auth=auth,
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


async def test_jwt_authentication_happy_path(  # noqa: PLR0913
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    stubbed_jwks_response: None,  # noqa: ARG001
    generate_fake_token: Callable[
        [dict | None, AuthScope | None, AuthRole | None], str
    ],
    configured_jwt_auth: None,  # noqa: ARG001
    enhancement_request: SQLEnhancementRequest,
) -> None:
    """Test authentication is successful when JWT token is valid."""
    # Generate JWT token with appropriate scope
    token = generate_fake_token(
        {"sub": "test_user"}, None, AuthRole.ENHANCEMENT_REQUEST_WRITER
    )

    response = await client.get(
        f"/v1/enhancement-requests/{enhancement_request.id}/",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == status.HTTP_200_OK


async def test_jwt_authentication_failed_jwks_key_lookup(
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    generate_fake_token: Callable[[dict | None, str | None], str],
    configured_jwt_auth: None,  # noqa: ARG001
    enhancement_request: SQLEnhancementRequest,
) -> None:
    """Test authentication fails when JWKS key lookup fails."""
    # Generate JWT token with appropriate scope
    token = generate_fake_token({"sub": "test_user"}, "enhancement_request.writer")

    response = await client.get(
        f"/v1/enhancement-requests/{enhancement_request.id}/",
        headers={"Authorization": f"Bearer {token}"},
    )

    # This should fail because no JWKS keys are stubbed
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


async def test_robot_can_claim_its_own_batch(
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001
    registered_robot: SQLRobot,
    registered_robot_auth: destiny_sdk.client.HMACSigningAuth,
) -> None:
    """Test a robot can poll for its own pending enhancements."""
    response = await client.post(
        "/v1/robot-enhancement-batches/",
        params={"robot_id": str(registered_robot.id)},
        auth=registered_robot_auth,
    )

    assert response.status_code == status.HTTP_204_NO_CONTENT


async def test_robot_cannot_claim_another_robots_batch(  # noqa: PLR0913
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001
    registered_robot_auth: destiny_sdk.client.HMACSigningAuth,
    other_robot: SQLRobot,
) -> None:
    """Test a robot is refused another robot's pending enhancements."""
    claim = AsyncMock(return_value=None)
    monkeypatch.setattr(
        ReferenceService, "claim_and_create_robot_enhancement_batch", claim
    )

    response = await client.post(
        "/v1/robot-enhancement-batches/",
        params={"robot_id": str(other_robot.id)},
        auth=registered_robot_auth,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    claim.assert_not_awaited()


async def test_robot_check_does_not_apply_to_jwt_callers(  # noqa: PLR0913
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    stubbed_jwks_response: None,  # noqa: ARG001
    generate_fake_token: Callable[
        [dict | None, AuthScope | None, AuthRole | None], str
    ],
    configured_jwt_auth: None,  # noqa: ARG001
    registered_robot: SQLRobot,
    other_robot: SQLRobot,
) -> None:
    """Test the robot check ignores an HMAC client ID header sent with a JWT."""
    token = generate_fake_token(
        {"sub": "test_user"}, None, AuthRole.ENHANCEMENT_REQUEST_WRITER
    )

    response = await client.post(
        "/v1/robot-enhancement-batches/",
        params={"robot_id": str(other_robot.id)},
        headers={
            "Authorization": f"Bearer {token}",
            "X-Client-Id": str(registered_robot.id),
        },
    )

    assert response.status_code == status.HTTP_204_NO_CONTENT


async def test_robot_cannot_read_another_robots_batch(
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001
    registered_robot_auth: destiny_sdk.client.HMACSigningAuth,
    other_robots_work: SQLPendingEnhancement,
) -> None:
    """Test a robot is refused another robot's batch."""
    response = await client.get(
        f"/v1/robot-enhancement-batches/{other_robots_work.robot_enhancement_batch_id}/",
        auth=registered_robot_auth,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN


async def test_robot_cannot_renew_another_robots_batch(  # noqa: PLR0913
    client: AsyncClient,
    session: AsyncSession,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001
    registered_robot_auth: destiny_sdk.client.HMACSigningAuth,
    other_robots_work: SQLPendingEnhancement,
) -> None:
    """Test a robot cannot extend the lease on another robot's batch."""
    lease_expiry = other_robots_work.expires_at
    response = await client.patch(
        f"/v1/robot-enhancement-batches/{other_robots_work.robot_enhancement_batch_id}/renew-lease/",
        auth=registered_robot_auth,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    await session.refresh(other_robots_work)
    assert other_robots_work.expires_at == lease_expiry


async def test_robot_cannot_fail_another_robots_batch(  # noqa: PLR0913
    client: AsyncClient,
    session: AsyncSession,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001
    registered_robot_auth: destiny_sdk.client.HMACSigningAuth,
    other_robots_work: SQLPendingEnhancement,
) -> None:
    """Test a robot cannot fail another robot's batch."""
    batch_id = other_robots_work.robot_enhancement_batch_id
    response = await client.post(
        f"/v1/robot-enhancement-batches/{batch_id}/results/",
        json={"request_id": str(batch_id), "error": {"message": "failed"}},
        auth=registered_robot_auth,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    await session.refresh(other_robots_work)
    assert other_robots_work.status == PendingEnhancementStatus.PROCESSING


async def test_robot_can_renew_its_own_batch(
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    auth_settings_production: None,  # noqa: ARG001
    other_robot: SQLRobot,
    other_robots_work: SQLPendingEnhancement,
) -> None:
    """Test the robot a batch belongs to can still act on it."""
    auth = destiny_sdk.client.HMACSigningAuth(
        client_id=other_robot.id, secret_key=other_robot.client_secret
    )

    response = await client.patch(
        f"/v1/robot-enhancement-batches/{other_robots_work.robot_enhancement_batch_id}/renew-lease/",
        auth=auth,
    )

    assert response.status_code == status.HTTP_200_OK


async def test_jwt_can_renew_a_robots_batch(  # noqa: PLR0913
    client: AsyncClient,
    es_client: AsyncElasticsearch,  # noqa: ARG001
    stubbed_jwks_response: None,  # noqa: ARG001
    generate_fake_token: Callable[
        [dict | None, AuthScope | None, AuthRole | None], str
    ],
    configured_jwt_auth: None,  # noqa: ARG001
    other_robots_work: SQLPendingEnhancement,
) -> None:
    """Test the batch ownership check does not apply to JWT callers."""
    token = generate_fake_token(
        {"sub": "test_user"}, None, AuthRole.ENHANCEMENT_REQUEST_WRITER
    )

    response = await client.patch(
        f"/v1/robot-enhancement-batches/{other_robots_work.robot_enhancement_batch_id}/renew-lease/",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == status.HTTP_200_OK
