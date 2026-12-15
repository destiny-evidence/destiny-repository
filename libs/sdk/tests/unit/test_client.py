"""Tests client authentication"""

import json
import time
from uuid import UUID, uuid7

import httpx2
import pytest
from destiny_sdk.auth import TOKEN_EXPIRED_MESSAGE
from destiny_sdk.client import (
    AzureOAuthMiddleware,
    KeycloakOAuthMiddleware,
    OAuthClient,
    OAuthMiddleware,
    RobotClient,
    create_signature,
)
from destiny_sdk.identifiers import IdentifierLookup
from destiny_sdk.references import Reference, ReferenceSearchResult
from destiny_sdk.robots import (
    EnhancementRequestSearchStatus,
    EnhancementRequestStatus,
    RobotEnhancementBatchRead,
    RobotEnhancementBatchResult,
    RobotError,
    SearchEnhancementRequestRead,
)
from destiny_sdk.search import AnnotationFilter, SearchResultTotal
from msal import (
    ConfidentialClientApplication,
    ManagedIdentityClient,
    PublicClientApplication,
)
from pydantic import HttpUrl, SecretStr
from pytest_httpx2 import HTTPXMock


@pytest.fixture
def frozen_time(monkeypatch):
    def frozen_timestamp():
        return 12345453.32423

    monkeypatch.setattr(time, "time", frozen_timestamp)


@pytest.fixture
def base_url():
    return "https://api.destiny.example.com"


@pytest.fixture
def test_reference_id():
    return uuid7()


@pytest.fixture
def mock_reference_response(test_reference_id):
    return {
        "id": str(test_reference_id),
        "visibility": "public",
        "identifiers": [],
        "enhancements": [],
    }


class TestRobotClient:
    """Tests for RobotClient HMAC authentication."""

    def test_verify_hmac_headers_sent(
        self,
        httpx2_mock: HTTPXMock,
        frozen_time,
    ) -> None:
        """Test that robot enhancement batch result request is authorized."""
        fake_secret_key = "asdfhjgji94523q0uflsjf349wjilsfjd9q23"
        fake_robot_id = uuid7()
        fake_destiny_repository_url = (
            "https://www.destiny-repository-lives-here.co.au/v1"
        )

        fake_batch_result = RobotEnhancementBatchResult(
            request_id=uuid7(),
            error=RobotError(message="Cannot process this batch"),
        )

        expected_response_body = RobotEnhancementBatchRead(
            id=uuid7(),
            robot_id=uuid7(),
            error="Cannot process this batch",
        )

        expected_signature = create_signature(
            secret_key=fake_secret_key,
            request_body=fake_batch_result.model_dump_json().encode(),
            client_id=fake_robot_id,
            timestamp=time.time(),
        )

        httpx2_mock.add_response(
            url=fake_destiny_repository_url
            + "/robot-enhancement-batches/"
            + f"{fake_batch_result.request_id}/results/",
            method="POST",
            match_headers={
                "Authorization": f"Signature {expected_signature}",
                "X-Client-Id": f"{fake_robot_id}",
                "X-Request-Timestamp": f"{time.time()}",
            },
            json=expected_response_body.model_dump(mode="json"),
        )

        RobotClient(
            base_url=HttpUrl(fake_destiny_repository_url),
            secret_key=fake_secret_key,
            client_id=fake_robot_id,
        ).send_robot_enhancement_batch_result(
            robot_enhancement_batch_result=fake_batch_result,
        )

        callback_request = httpx2_mock.get_requests()
        assert len(callback_request) == 1


class TestOAuthClient:
    """Tests for OAuthClient request handling."""

    @pytest.fixture
    def oauth_client(self, base_url):
        # Auth is required; use a no-op stand-in so tests focus on request shape,
        # not authentication. AzureOAuthMiddleware/KeycloakOAuthMiddleware are
        # exercised separately below.
        return OAuthClient(base_url=base_url, auth=httpx2.BasicAuth("user", "pass"))

    def test_search(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
        test_reference_id: UUID,
        mock_reference_response: dict,
    ) -> None:
        """Test that search builds the expected request and parses results."""
        httpx2_mock.add_response(
            url=f"{base_url}/v1/references/search/?q=test+query&page=1",
            method="GET",
            json={
                "references": [mock_reference_response],
                "page": {
                    "count": 1,
                    "number": 1,
                    "max_result_window": 10_000,
                },
                "total": {
                    "count": 1,
                    "is_lower_bound": False,
                },
            },
        )

        result = oauth_client.search(query="test query")

        assert isinstance(result, ReferenceSearchResult)
        assert len(result.references) == 1
        assert result.references[0].id == test_reference_id
        assert result.total.count == 1
        assert result.page.max_result_window == 10_000

    def test_search_with_filters(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
        mock_reference_response: dict,
    ) -> None:
        """Test search with year filters, annotations, and sorting."""
        httpx2_mock.add_response(
            url=f"{base_url}/v1/references/search/?q=test&page=2&start_year=2020&end_year=2023&annotation=inclusion:destiny&annotation=taxonomy/biology&annotation=inclusion/otherdomain@0.5&sort=-year",
            method="GET",
            json={
                "references": [mock_reference_response],
                "total": {
                    "count": 21,
                    "is_lower_bound": False,
                },
                "page": {
                    "count": 1,
                    "number": 2,
                    "max_result_window": 10_000,
                },
                "page_size": 10,
            },
        )

        result = oauth_client.search(
            query="test",
            start_year=2020,
            end_year=2023,
            annotations=[
                "inclusion:destiny",
                AnnotationFilter(scheme="taxonomy", label="biology"),
                AnnotationFilter(scheme="inclusion", label="otherdomain", score=0.5),
            ],
            sort="-year",
            page=2,
        )

        assert isinstance(result, ReferenceSearchResult)
        assert result.page.number == 2

    def test_search_with_concept_filters(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
        mock_reference_response: dict,
    ) -> None:
        """Concepts: strings pass through, tuples join with comma for OR semantics."""
        httpx2_mock.add_response(
            url=(
                f"{base_url}/v1/references/search/?q=test&page=1"
                "&concept=https://vocab.example.org/A"
                "&concept=https://vocab.example.org/B,https://vocab.example.org/C"
            ),
            method="GET",
            json={
                "references": [mock_reference_response],
                "total": {"count": 1, "is_lower_bound": False},
                "page": {"count": 1, "number": 1, "max_result_window": 10_000},
                "page_size": 10,
            },
        )

        result = oauth_client.search(
            query="test",
            concepts=[
                "https://vocab.example.org/A",
                ["https://vocab.example.org/B", "https://vocab.example.org/C"],
            ],
        )

        assert isinstance(result, ReferenceSearchResult)

    def test_search_with_country_filters_sorts_and_page_size(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
        mock_reference_response: dict,
    ) -> None:
        """Country filters OR within an entry, and sorts and page size pass through."""
        httpx2_mock.add_response(
            url=(
                f"{base_url}/v1/references/search/?q=test&page=3&page_size=50"
                "&country=KE&country=US,GB"
                "&country_wb_region=SSF"
                "&country_wb_income_group=LIC,LMC"
                "&sort=-publication_year&sort=relevance"
            ),
            method="GET",
            json={
                "references": [mock_reference_response],
                "total": {"count": 101, "is_lower_bound": False},
                "page": {"count": 1, "number": 3, "max_result_window": 10_000},
            },
        )

        result = oauth_client.search(
            query="test",
            page=3,
            page_size=50,
            countries=["KE", ("US", "GB")],
            country_wb_regions=["SSF"],
            country_wb_income_groups=[("LIC", "LMC")],
            sort=["-publication_year", "relevance"],
        )

        assert isinstance(result, ReferenceSearchResult)

    def test_lookup(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
        test_reference_id: UUID,
    ) -> None:
        """Test lookup references by identifiers."""
        httpx2_mock.add_response(
            url=f"{base_url}/v1/references/?identifier=doi%3A10.1234%2Ftest%2Cpm_id%3A123456%2C{test_reference_id}",
            method="GET",
            json=[
                {
                    "id": str(test_reference_id),
                    "visibility": "public",
                    "identifiers": [
                        {"identifier_type": "doi", "identifier": "10.1234/test"},
                        {"identifier_type": "pm_id", "identifier": "123456"},
                    ],
                    "enhancements": [],
                }
            ],
        )

        results = oauth_client.lookup(
            identifiers=[
                "doi:10.1234/test",
                IdentifierLookup(identifier="123456", identifier_type="pm_id"),
                IdentifierLookup(
                    identifier=str(test_reference_id),
                    identifier_type=None,
                ),
            ]
        )

        assert len(results) == 1
        assert isinstance(results[0], Reference)
        assert results[0].id == test_reference_id

    def test_request_search_enhancement(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
    ) -> None:
        """Submitting a search enhancement request returns the pollable status."""
        robot_id = uuid7()
        expected = SearchEnhancementRequestRead(
            id=uuid7(),
            robot_id=robot_id,
            search_status=EnhancementRequestSearchStatus.PENDING,
            request_status=EnhancementRequestStatus.RECEIVED,
        )
        httpx2_mock.add_response(
            url=f"{base_url}/v1/enhancement-requests/search/?dry_run=false",
            method="POST",
            status_code=202,
            json=expected.model_dump(mode="json"),
        )

        result = oauth_client.request_search_enhancement(
            robot_id=robot_id,
            search_query="climate AND health",
            source="test-source",
        )

        assert isinstance(result, SearchEnhancementRequestRead)
        assert result.id == expected.id
        assert result.search_status == EnhancementRequestSearchStatus.PENDING

    def test_request_search_enhancement_dry_run(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
    ) -> None:
        """A dry run returns the exact (uncapped) match count without creating one."""
        httpx2_mock.add_response(
            url=f"{base_url}/v1/enhancement-requests/search/?dry_run=true",
            method="POST",
            status_code=200,
            # The endpoint counts with track_total_hits, so the total is exact even
            # at scale — never a lower bound.
            json={"count": 5_000_000, "is_lower_bound": False},
        )

        result = oauth_client.request_search_enhancement(
            robot_id=uuid7(),
            search_query="climate AND health",
            dry_run=True,
        )

        assert isinstance(result, SearchResultTotal)
        assert result.count == 5_000_000
        assert result.is_lower_bound is False

    def test_get_search_enhancement_request(
        self,
        httpx2_mock: HTTPXMock,
        oauth_client: OAuthClient,
        base_url: str,
    ) -> None:
        """Fetching a search enhancement request returns its two-phase status."""
        request_id = uuid7()
        expected = SearchEnhancementRequestRead(
            id=request_id,
            robot_id=uuid7(),
            search_status=EnhancementRequestSearchStatus.COMPLETED,
            request_status=EnhancementRequestStatus.PROCESSING,
            n_matched=42,
            n_enhancements_requested=42,
            enhancement_status_counts={"pending": 40, "completed": 2},
        )
        httpx2_mock.add_response(
            url=f"{base_url}/v1/enhancement-requests/search/{request_id}/",
            method="GET",
            json=expected.model_dump(mode="json"),
        )

        result = oauth_client.get_search_enhancement_request(request_id)

        assert isinstance(result, SearchEnhancementRequestRead)
        assert result.n_matched == 42
        assert result.search_status == EnhancementRequestSearchStatus.COMPLETED

    def test_handles_error_responses(
        self, httpx2_mock: HTTPXMock, oauth_client: OAuthClient, base_url: str
    ) -> None:
        """Test that client properly handles error responses."""
        httpx2_mock.add_response(
            url=f"{base_url}/v1/references/search/?q=test&page=1",
            method="GET",
            status_code=400,
            json={"detail": "Invalid query parameter"},
        )

        with pytest.raises(httpx2.HTTPStatusError) as exc_info:
            oauth_client.search(query="test")

        assert "400" in str(exc_info.value)
        assert "Invalid query parameter" in str(exc_info.value)


class TestOAuthClientEnvShortcut:
    """Tests for the OAuthClient ``env`` constructor shortcut."""

    @pytest.mark.parametrize(
        ("env", "expected_base_url"),
        [
            ("development", "https://api.dev.evidence-repository.org"),
            ("staging", "https://api.staging.evidence-repository.org"),
            ("production", "https://api.evidence-repository.org"),
        ],
    )
    def test_env_derives_base_url_and_auth(
        self, env: str, expected_base_url: str
    ) -> None:
        """env fills in base_url from DEFAULT_API_URLS and builds OAuthMiddleware."""
        client = OAuthClient(env=env)  # type: ignore[arg-type]
        assert str(client._client.base_url) == f"{expected_base_url}/v1/"  # noqa: SLF001
        assert isinstance(client._client.auth, OAuthMiddleware)  # noqa: SLF001

    def test_explicit_base_url_overrides_env_default(self) -> None:
        """An explicit base_url is preserved when env is also provided."""
        client = OAuthClient(env="production", base_url="https://override.example.com")
        assert (
            str(client._client.base_url)  # noqa: SLF001
            == "https://override.example.com/v1/"
        )

    def test_explicit_auth_overrides_env_default(self, base_url: str) -> None:
        """An explicit auth is preserved when env is also provided."""
        custom_auth = httpx2.BasicAuth("user", "pass")
        client = OAuthClient(env="production", base_url=base_url, auth=custom_auth)
        assert client._client.auth is custom_auth  # noqa: SLF001

    def test_rejects_missing_auth_when_env_omitted(self) -> None:
        """Without env, auth must be provided explicitly."""
        with pytest.raises(ValueError, match=r"^auth required"):
            OAuthClient(base_url="https://example.com")

    def test_rejects_missing_base_url_when_env_omitted(self) -> None:
        """Without env, base_url must be provided explicitly even if auth is."""
        with pytest.raises(ValueError, match=r"^base_url required"):
            OAuthClient(auth=httpx2.BasicAuth("user", "pass"))

    def test_rejects_missing_auth_and_base_url(self) -> None:
        """When both are missing the error names both."""
        with pytest.raises(ValueError, match=r"^auth and base_url required"):
            OAuthClient()


class TestAzureOAuthMiddleware:
    """Tests for AzureOAuthMiddleware authentication."""

    @pytest.fixture
    def mock_public_client_app(self):
        """Mock PublicClientApplication for testing."""
        mock_token = "test_access_token_123"

        class MockPublicClientApp(PublicClientApplication):
            def __init__(self, *args, **kwargs):
                # Don't call super().__init__ to avoid actual MSAL initialization
                pass

            def acquire_token_silent(self, scopes, account, *, force_refresh=False):
                if force_refresh:
                    return {"access_token": f"{mock_token}_refreshed"}
                return {"access_token": mock_token}

            def get_accounts(self):
                return []

        return MockPublicClientApp

    @pytest.fixture
    def mock_confidential_client_app(self):
        """Mock ConfidentialClientApplication for testing."""
        mock_token = "confidential_token_456"

        class MockConfidentialClientApp(ConfidentialClientApplication):
            def __init__(self, *args, **kwargs):
                # Don't call super().__init__ to avoid actual MSAL initialization
                pass

            def acquire_token_for_client(self, scopes):
                return {"access_token": mock_token}

        return MockConfidentialClientApp

    def test_public_client_auth_flow(self, monkeypatch, mock_public_client_app) -> None:
        """Test OAuth middleware auth flow with public client."""
        mock_token = "test_access_token_123"

        # Patch the class before instantiation
        monkeypatch.setattr(
            "destiny_sdk.client.PublicClientApplication",
            mock_public_client_app,
        )

        with pytest.warns(DeprecationWarning, match="public client"):
            middleware = AzureOAuthMiddleware(
                azure_login_url="test-url",
                azure_client_id="test-client",
                azure_application_id="test-app",
            )

        # Create a test request
        request = httpx2.Request("GET", "https://api.example.com/test")

        # Execute the auth flow
        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)

        assert "Authorization" in authenticated_request.headers
        assert authenticated_request.headers["Authorization"] == f"Bearer {mock_token}"

    def test_confidential_client_auth_flow(
        self, monkeypatch, mock_confidential_client_app
    ) -> None:
        """Test OAuth middleware auth flow with confidential client."""
        mock_token = "confidential_token_456"

        # Patch the class before instantiation
        monkeypatch.setattr(
            "destiny_sdk.client.ConfidentialClientApplication",
            mock_confidential_client_app,
        )

        with pytest.warns(DeprecationWarning, match="confidential-client"):
            middleware = AzureOAuthMiddleware(
                azure_login_url="test-url",
                azure_client_id="test-client",
                azure_application_id="test-app",
                azure_client_secret=SecretStr("test-secret"),
            )

        # Create a test request
        request = httpx2.Request("GET", "https://api.example.com/test")

        # Execute the auth flow
        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)

        assert "Authorization" in authenticated_request.headers
        assert authenticated_request.headers["Authorization"] == f"Bearer {mock_token}"

    def test_managed_identity_auth_flow(self, monkeypatch, recwarn) -> None:
        """Test OAuth middleware auth flow with managed identity.

        Also asserts that managed identity is NOT covered by the Azure
        deprecation warning — only the public/confidential flows are.
        """

        mock_token = "managed_identity_token_789"

        class MockManagedIdentityClient(ManagedIdentityClient):
            def __init__(self, *args, **kwargs):
                # Don't call super().__init__ to avoid actual MSAL initialization
                pass

            def acquire_token_for_client(self, resource):
                return {"access_token": mock_token}

        # Patch the class before instantiation
        monkeypatch.setattr(
            "destiny_sdk.client.ManagedIdentityClient",
            MockManagedIdentityClient,
        )

        middleware = AzureOAuthMiddleware(
            use_managed_identity=True,
            azure_client_id="test-client",
            azure_application_id="test-app",
        )

        deprecations = [
            w for w in recwarn.list if issubclass(w.category, DeprecationWarning)
        ]
        assert not deprecations

        # Create a test request
        request = httpx2.Request("GET", "https://api.example.com/test")

        # Execute the auth flow
        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)

        assert "Authorization" in authenticated_request.headers
        assert authenticated_request.headers["Authorization"] == f"Bearer {mock_token}"

    def test_token_refresh_on_expiry(self, monkeypatch, mock_public_client_app) -> None:
        """Test that middleware refreshes token when receiving 401."""
        mock_token = "test_access_token_123"
        mock_refreshed_token = f"{mock_token}_refreshed"
        call_count = {"count": 0}

        class MockPublicClientAppWithCount(mock_public_client_app):
            def acquire_token_silent(self, scopes, account, *, force_refresh=False):
                call_count["count"] += 1
                return super().acquire_token_silent(
                    scopes, account, force_refresh=force_refresh
                )

        monkeypatch.setattr(
            "destiny_sdk.client.PublicClientApplication",
            MockPublicClientAppWithCount,
        )

        with pytest.warns(DeprecationWarning, match="public client"):
            middleware = AzureOAuthMiddleware(
                azure_login_url="test-url",
                azure_client_id="test-client",
                azure_application_id="test-app",
            )

        request = httpx2.Request("GET", "https://api.example.com/test")

        # Execute the auth flow
        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)

        # Simulate token expiry response
        expired_response = httpx2.Response(
            status_code=401,
            json={"detail": TOKEN_EXPIRED_MESSAGE},
            request=authenticated_request,
        )

        # Send the expired response and get the retry request
        retry_request = flow.send(expired_response)

        # Verify token was refreshed
        assert (
            retry_request.headers["Authorization"] == f"Bearer {mock_refreshed_token}"
        )
        assert call_count["count"] == 2  # Initial + refresh


class TestKeycloakOAuthMiddleware:
    """Tests for KeycloakOAuthMiddleware authentication."""

    def test_client_credentials_auth_flow(self, httpx2_mock: HTTPXMock) -> None:
        """Test Keycloak middleware auth flow with client credentials."""
        mock_token = "keycloak_cc_token_789"

        # Mock the Keycloak token endpoint
        httpx2_mock.add_response(
            url="http://localhost:8080/realms/destiny/protocol/openid-connect/token",
            method="POST",
            json={
                "access_token": mock_token,
                "expires_in": 300,
                "token_type": "Bearer",
                "scope": "openid",
            },
        )

        middleware = KeycloakOAuthMiddleware(
            keycloak_url="http://localhost:8080",
            realm="destiny",
            client_id="test-service-client",
            client_secret=SecretStr("test-secret"),
        )

        request = httpx2.Request("GET", "https://api.example.com/test")

        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)

        assert "Authorization" in authenticated_request.headers
        assert authenticated_request.headers["Authorization"] == f"Bearer {mock_token}"

    @pytest.mark.httpx2_mock(can_send_already_matched_responses=True)
    def test_client_credentials_reacquires_on_expiry(
        self, httpx2_mock: HTTPXMock
    ) -> None:
        """Test that client credentials middleware re-acquires token on 401."""
        initial_token = "keycloak_cc_token_initial"
        refreshed_token = "keycloak_cc_token_refreshed"
        call_count = {"count": 0}

        def token_response(_request, **_kwargs):
            call_count["count"] += 1
            token = refreshed_token if call_count["count"] > 1 else initial_token
            return httpx2.Response(
                200,
                json={
                    "access_token": token,
                    "expires_in": 300,
                    "token_type": "Bearer",
                    "scope": "openid",
                },
            )

        httpx2_mock.add_callback(
            token_response,
            url="http://localhost:8080/realms/destiny/protocol/openid-connect/token",
            method="POST",
        )

        middleware = KeycloakOAuthMiddleware(
            keycloak_url="http://localhost:8080",
            realm="destiny",
            client_id="test-service-client",
            client_secret=SecretStr("test-secret"),
        )

        request = httpx2.Request("GET", "https://api.example.com/test")

        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)

        assert (
            authenticated_request.headers["Authorization"] == f"Bearer {initial_token}"
        )

        # Simulate token expiry
        expired_response = httpx2.Response(
            status_code=401,
            json={"detail": TOKEN_EXPIRED_MESSAGE},
            request=authenticated_request,
        )

        retry_request = flow.send(expired_response)

        assert retry_request.headers["Authorization"] == f"Bearer {refreshed_token}"
        assert call_count["count"] == 2


class TestOAuthMiddleware:
    """Tests for the OAuthMiddleware router."""

    def test_routes_to_keycloak_on_auth_url(self, httpx2_mock: HTTPXMock) -> None:
        """Keycloak kwargs route through to KeycloakOAuthMiddleware."""
        mock_token = "router_keycloak_token"
        httpx2_mock.add_response(
            url="http://localhost:8080/realms/destiny/protocol/openid-connect/token",
            method="POST",
            json={
                "access_token": mock_token,
                "expires_in": 300,
                "token_type": "Bearer",
                "scope": "openid",
            },
        )

        middleware = OAuthMiddleware(
            auth_url="http://localhost:8080",
            realm="destiny",
            client_id="test-service-client",
            client_secret=SecretStr("test-secret"),
        )

        assert isinstance(middleware._inner, KeycloakOAuthMiddleware)  # noqa: SLF001

        request = httpx2.Request("GET", "https://api.example.com/test")
        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)
        assert authenticated_request.headers["Authorization"] == f"Bearer {mock_token}"

    def test_routes_to_azure_with_deprecation_warning(self, monkeypatch) -> None:
        """Azure public-client kwargs route through with a deprecation warning."""

        class MockPublicClientApp(PublicClientApplication):
            def __init__(self, *args, **kwargs):
                pass

            def acquire_token_silent(self, scopes, account, *, force_refresh=False):
                return {"access_token": "azure_router_token"}

            def get_accounts(self):
                return []

        monkeypatch.setattr(
            "destiny_sdk.client.PublicClientApplication", MockPublicClientApp
        )

        with pytest.warns(DeprecationWarning, match="public client"):
            middleware = OAuthMiddleware(
                azure_login_url="test-url",
                azure_client_id="test-client",
                azure_application_id="test-app",
            )

        assert isinstance(middleware._inner, AzureOAuthMiddleware)  # noqa: SLF001

        request = httpx2.Request("GET", "https://api.example.com/test")
        flow = middleware.auth_flow(request)
        authenticated_request = next(flow)
        assert (
            authenticated_request.headers["Authorization"]
            == "Bearer azure_router_token"
        )

    def test_routes_to_managed_identity_without_warning(
        self, monkeypatch, recwarn
    ) -> None:
        """Managed identity is not deprecated; routing to it must not warn."""

        class MockManagedIdentityClient(ManagedIdentityClient):
            def __init__(self, *args, **kwargs):
                pass

            def acquire_token_for_client(self, resource):
                return {"access_token": "mi_token"}

        monkeypatch.setattr(
            "destiny_sdk.client.ManagedIdentityClient", MockManagedIdentityClient
        )

        middleware = OAuthMiddleware(
            use_managed_identity=True,
            azure_client_id="test-client",
            azure_application_id="test-app",
        )

        assert isinstance(middleware._inner, AzureOAuthMiddleware)  # noqa: SLF001
        deprecations = [
            w for w in recwarn.list if issubclass(w.category, DeprecationWarning)
        ]
        assert not deprecations

    def test_env_derives_client_id(self) -> None:
        """env derives client_id as destiny-auth-client-{env}."""
        middleware = OAuthMiddleware(env="staging")
        inner = middleware._inner  # noqa: SLF001
        assert isinstance(inner, KeycloakOAuthMiddleware)
        assert inner._auth_flow.client_id == "destiny-auth-client-staging"  # noqa: SLF001

    def test_explicit_client_id_overrides_env_derivation(self) -> None:
        """An explicit client_id is preserved when env is also provided."""
        middleware = OAuthMiddleware(env="production", client_id="my-explicit-client")
        inner = middleware._inner  # noqa: SLF001
        assert isinstance(inner, KeycloakOAuthMiddleware)
        assert inner._auth_flow.client_id == "my-explicit-client"  # noqa: SLF001

    def test_rejects_keycloak_without_env_or_client_id(self) -> None:
        """Keycloak path requires either env or client_id."""
        with pytest.raises(ValueError, match="client_id is required"):
            OAuthMiddleware()

    def test_rejects_client_secret_without_explicit_client_id(self) -> None:
        """client_secret with no explicit client_id is rejected.

        Without env, the existing client_id check would catch the missing
        client_id, but the more specific message tells the user what they
        actually got wrong (a secret on a public client).
        """
        with pytest.raises(ValueError, match="client_secret requires"):
            OAuthMiddleware(client_secret=SecretStr("foo"))
        with pytest.raises(ValueError, match="client_secret requires"):
            OAuthMiddleware(env="production", client_secret=SecretStr("foo"))

    def test_azure_takes_precedence_over_keycloak_kwargs(self, monkeypatch) -> None:
        """When Azure kwargs are present, Keycloak kwargs are ignored.

        The Azure deprecation warning makes it clear which backend was
        selected, so we don't emit a separate "kwargs ignored" warning.
        """

        class MockPublicClientApp(PublicClientApplication):
            def __init__(self, *args, **kwargs):
                pass

            def acquire_token_silent(self, scopes, account, *, force_refresh=False):
                return {"access_token": "azure_precedence_token"}

            def get_accounts(self):
                return []

        monkeypatch.setattr(
            "destiny_sdk.client.PublicClientApplication", MockPublicClientApp
        )

        with pytest.warns(DeprecationWarning, match="public client"):
            middleware = OAuthMiddleware(
                env="production",
                azure_login_url="test-url",
                azure_client_id="test-client",
                azure_application_id="test-app",
            )

        assert isinstance(middleware._inner, AzureOAuthMiddleware)  # noqa: SLF001


def _build_keycloak_middleware(_monkeypatch) -> KeycloakOAuthMiddleware:
    return KeycloakOAuthMiddleware(
        keycloak_url="http://localhost:8080",
        realm="destiny",
        client_id="test-service-client",
        client_secret=SecretStr("test-secret"),
    )


def _build_azure_middleware(monkeypatch) -> AzureOAuthMiddleware:
    class _NoOpPublicClientApp(PublicClientApplication):
        def __init__(self, *_args, **_kwargs) -> None:
            pass

    monkeypatch.setattr(
        "destiny_sdk.client.PublicClientApplication", _NoOpPublicClientApp
    )
    # Return the routed inner middleware: the test patches ``_get_token`` on the
    # returned object, and it is the inner middleware whose ``auth_flow`` runs.
    return OAuthMiddleware(  # noqa: SLF001
        azure_login_url="test-url",
        azure_client_id="test-client",
        azure_application_id="test-app",
    )._inner


@pytest.mark.parametrize(
    "build_middleware",
    [_build_keycloak_middleware, _build_azure_middleware],
    ids=["keycloak", "azure"],
)
def test_token_refresh_through_real_client(monkeypatch, build_middleware) -> None:
    """
    Renewal must work through httpx2's full auth flow on a streamed response.

    This drives a real ``httpx2.Client`` with an unread, streamed response to
    catch that regression, across both OAuth middlewares.
    """

    class _Stream(httpx2.SyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        def __iter__(self):
            yield self._data

        def close(self) -> None:
            pass

    def streamed(status_code: int, payload: dict) -> httpx2.Response:
        return httpx2.Response(
            status_code,
            headers={"Content-Type": "application/json"},
            stream=_Stream(json.dumps(payload).encode()),
        )

    server_requests = {"count": 0}

    def handler(_request: httpx2.Request) -> httpx2.Response:
        server_requests["count"] += 1
        if server_requests["count"] == 1:
            return streamed(401, {"detail": TOKEN_EXPIRED_MESSAGE})
        return streamed(200, {"ok": True})

    middleware = build_middleware(monkeypatch)

    token_calls = {"count": 0, "force_refresh": 0}

    def fake_get_token(*, force_refresh: bool = False) -> str:
        token_calls["count"] += 1
        if force_refresh:
            token_calls["force_refresh"] += 1
            return "refreshed-token"
        return "initial-token"

    # Bypass real token acquisition; only the auth_flow retry logic is under test.
    middleware._get_token = fake_get_token  # noqa: SLF001

    client = httpx2.Client(transport=httpx2.MockTransport(handler), auth=middleware)
    response = client.get("https://api.example.com/test")

    assert response.status_code == 200
    assert server_requests["count"] == 2
    assert token_calls["force_refresh"] == 1
