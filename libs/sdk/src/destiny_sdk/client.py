"""Send authenticated requests to Destiny Repository."""

import sys
import time
import warnings
from collections.abc import Collection, Generator
from typing import Literal, overload

import httpx2
from msal import (
    ConfidentialClientApplication,
    ManagedIdentityClient,
    PublicClientApplication,
    UserAssignedManagedIdentity,
)
from pydantic import HttpUrl, SecretStr, TypeAdapter

from destiny_sdk.auth import TOKEN_EXPIRED_MESSAGE, create_signature
from destiny_sdk.core import UUID, sdk_version
from destiny_sdk.identifiers import IdentifierLookup
from destiny_sdk.keycloak_auth import (
    KeycloakAuthCodeFlow,
    KeycloakClientCredentialsFlow,
    TokenResponse,
)
from destiny_sdk.references import Reference, ReferenceSearchResult
from destiny_sdk.robots import (
    EnhancementRequestRead,
    RobotEnhancementBatch,
    RobotEnhancementBatchRead,
    RobotEnhancementBatchResult,
    RobotResult,
    SearchEnhancementRequestIn,
    SearchEnhancementRequestRead,
)
from destiny_sdk.search import AnnotationFilter, SearchResultTotal

python_version = ".".join(map(str, sys.version_info[:3]))
user_agent = f"python@{python_version}/destiny-sdk@{sdk_version}"


_DEFAULT_API_URLS: dict[str, str] = {
    "development": "https://api.dev.evidence-repository.org",
    "staging": "https://api.staging.evidence-repository.org",
    "production": "https://api.evidence-repository.org",
}
_ENV_TYPE = Literal["development", "staging", "production"]


class HMACSigningAuth(httpx2.Auth):
    """Client that adds an HMAC signature to a request."""

    requires_request_body = True

    def __init__(self, secret_key: str, client_id: UUID) -> None:
        """
        Initialize the client.

        :param secret_key: the key to use when signing the request
        :type secret_key: str
        """
        self.secret_key = secret_key
        self.client_id = client_id

    def auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response]:
        """
        Add a signature to the given request.

        :param request: request to be sent with signature
        :type request: httpx2.Request
        :yield: Generator for Request with signature headers set
        :rtype: Generator[httpx2.Request, httpx2.Response]
        """
        timestamp = time.time()
        signature = create_signature(
            self.secret_key, request.content, self.client_id, timestamp
        )
        request.headers["Authorization"] = f"Signature {signature}"
        request.headers["X-Client-Id"] = f"{self.client_id}"
        request.headers["X-Request-Timestamp"] = f"{timestamp}"
        yield request


class RobotClient:
    """
    Client for interaction with the Destiny API.

    Current implementation only supports robot results.
    """

    def __init__(self, base_url: HttpUrl, secret_key: str, client_id: UUID) -> None:
        """
        Initialize the client.

        :param base_url: The base URL for the Destiny Repository API.
        :type base_url: HttpUrl
        :param secret_key: The secret key for signing requests
        :type secret_key: str
        :param client_id: The client ID for signing requests
        :type client_id: UUID
        """
        self.session = httpx2.Client(
            base_url=str(base_url).removesuffix("/").removesuffix("/v1") + "/v1",
            headers={
                "Content-Type": "application/json",
                "User-Agent": user_agent,
            },
            auth=HMACSigningAuth(secret_key=secret_key, client_id=client_id),
        )

    def send_robot_result(self, robot_result: RobotResult) -> EnhancementRequestRead:
        """
        Send a RobotResult to destiny repository.

        Signs the request with the client's secret key.

        :param robot_result: The RobotResult to send
        :type robot_result: RobotResult
        :return: The EnhancementRequestRead object from the response.
        :rtype: EnhancementRequestRead
        """
        response = self.session.post(
            f"/enhancement-requests/{robot_result.request_id}/results/",
            json=robot_result.model_dump(mode="json"),
        )
        response.raise_for_status()
        return EnhancementRequestRead.model_validate(response.json())

    def send_robot_enhancement_batch_result(
        self, robot_enhancement_batch_result: RobotEnhancementBatchResult
    ) -> RobotEnhancementBatchRead:
        """
        Send a RobotEnhancementBatchResult to destiny repository.

        Signs the request with the client's secret key.

        :param robot_enhancement_batch_result: The RobotEnhancementBatchResult to send
        :type robot_enhancement_batch_result: RobotEnhancementBatchResult
        :return: The RobotEnhancementBatchRead object from the response.
        :rtype: RobotEnhancementBatchRead
        """
        response = self.session.post(
            f"/robot-enhancement-batches/{robot_enhancement_batch_result.request_id}/results/",
            json=robot_enhancement_batch_result.model_dump(mode="json"),
        )
        response.raise_for_status()
        return RobotEnhancementBatchRead.model_validate(response.json())

    def poll_robot_enhancement_batch(
        self,
        robot_id: UUID,
        limit: int = 10,
        lease: str | None = None,
        timeout: int = 60,
    ) -> RobotEnhancementBatch | None:
        """
        Poll for a robot enhancement batch.

        Signs the request with the client's secret key.

        :param robot_id: The ID of the robot to poll for
        :type robot_id: UUID
        :param limit: The maximum number of pending enhancements to return
        :type limit: int
        :param lease: The duration to lease the pending enhancements for,
            in ISO 8601 duration format eg PT10M. If not provided the repository will
            use a default lease duration.
        :type lease: str | None
        :return: The RobotEnhancementBatch object from the response, or None if no
            batches available
        :rtype: destiny_sdk.robots.RobotEnhancementBatch | None
        """
        params = {"robot_id": str(robot_id), "limit": limit}
        if lease:
            params["lease"] = lease
        response = self.session.post(
            "/robot-enhancement-batches/",
            params=params,
            timeout=timeout,
        )
        # HTTP 204 No Content indicates no batches available
        if response.status_code == httpx2.codes.NO_CONTENT:
            return None

        response.raise_for_status()
        return RobotEnhancementBatch.model_validate(response.json())

    def renew_robot_enhancement_batch_lease(
        self, robot_enhancement_batch_id: UUID, lease_duration: str | None = None
    ) -> None:
        """
        Renew the lease for a robot enhancement batch.

        Signs the request with the client's secret key.

        :param robot_enhancement_batch_id: The ID of the robot enhancement batch
        :type robot_enhancement_batch_id: UUID
        :param lease_duration: The duration to lease the pending enhancements for,
            in ISO 8601 duration format eg PT10M. If not provided the repository will
            use a default lease duration.
        :type lease_duration: str | None
        """
        response = self.session.patch(
            f"/robot-enhancement-batches/{robot_enhancement_batch_id}/renew-lease/",
            params={"lease": lease_duration} if lease_duration else None,
        )
        response.raise_for_status()


# Backward compatibility
Client = RobotClient


class AzureOAuthMiddleware(httpx2.Auth):
    """
    Auth middleware that handles Azure AD OAuth2 token retrieval and refresh.

    This is generally used in conjunction with
    :class:`OAuthClient <libs.sdk.src.destiny_sdk.client.OAuthClient>`.

    .. note::

        The interactive (public client) and confidential-client flows below are
        **deprecated** and will be removed in a future release; migrate to Keycloak
        via :class:`OAuthMiddleware`. **Managed identity remains supported** for
        Azure-hosted services.

    Supports three authentication flows:

    **Public Client Application (human login) — deprecated**

    Initial login will be interactive through a browser window. Subsequent token
    retrievals will use cached tokens and refreshes where possible, and only prompt
    for login again if necessary.

    .. code-block:: python

        auth = AzureOAuthMiddleware(
            azure_client_id="client-id",
            azure_application_id="application-id",
            azure_login_url="login-url",
        )

    **Confidential Client Application (client credentials) — deprecated**

    Suitable for service-to-service authentication where no user interaction is
    possible or desired. Reach out if you need help setting up a confidential client
    application. The secret must be stored securely.

    .. code-block:: python

        auth = AzureOAuthMiddleware(
            azure_client_id="client-id",
            azure_application_id="application-id",
            azure_login_url="login-url",
            azure_client_secret="your-azure-client-secret",
        )

    **Azure Managed Identity**

    Suitable for Azure environments that have had API permissions provisioned for
    their managed identity. Note that the ``azure_client_id`` here is the client ID of
    the managed identity, not the repository.

    .. code-block:: python

        auth = AzureOAuthMiddleware(
            azure_client_id="your-managed-identity-client-id",
            azure_application_id="application-id",
            use_managed_identity=True,
        )

    """

    def __init__(
        self,
        azure_client_id: str,
        azure_application_id: str,
        azure_login_url: HttpUrl | str | None = None,
        azure_client_secret: SecretStr | None = None,
        *,
        use_managed_identity: bool = False,
    ) -> None:
        """
        Initialize the auth middleware.

        :param azure_client_id: The OAuth2 client ID.
        :type azure_client_id: str
        :param azure_application_id: The application ID for the Destiny API.
        :type application_id: str
        :param azure_login_url: The Azure login URL.
        :type azure_login_url: str
        :param azure_client_secret: The Azure client secret.
        :type azure_client_secret: SecretStr | None
        :param use_managed_identity: Whether to use managed identity for authentication
        :type use_managed_identity: bool
        """
        if use_managed_identity:
            if (
                any(
                    [
                        azure_login_url,
                        azure_client_secret,
                    ]
                )
                or not azure_client_id
            ):
                msg = (
                    "azure_login_url and azure_client_secret must not be provided "
                    "when using managed identity authentication"
                )
                raise ValueError(msg)
            self._oauth_app = ManagedIdentityClient(
                UserAssignedManagedIdentity(client_id=azure_client_id),
                http_client=httpx2.Client(),
            )
            self._get_token = self._get_token_from_managed_identity
        elif azure_client_secret:
            if not azure_login_url:
                msg = (
                    "azure_login_url must be provided "
                    "when not using managed identity authentication"
                )
                raise ValueError(msg)
            warnings.warn(
                "Azure confidential-client (azure_client_secret) auth is deprecated "
                "and will be removed in a future release. Migrate to Keycloak via "
                "OAuthMiddleware. Azure managed identity remains supported.",
                DeprecationWarning,
                stacklevel=2,
            )
            self._oauth_app = ConfidentialClientApplication(
                client_id=azure_client_id,
                authority=str(azure_login_url),
                client_credential=azure_client_secret.get_secret_value(),
            )
            self._get_token = self._get_token_from_confidential_client
        else:
            if not azure_login_url:
                msg = (
                    "azure_login_url must be provided "
                    "when not using managed identity authentication"
                )
                raise ValueError(msg)
            warnings.warn(
                "Azure interactive (public client) auth is deprecated and will be "
                "removed in a future release. Migrate to Keycloak via "
                "OAuthMiddleware. Azure managed identity remains supported.",
                DeprecationWarning,
                stacklevel=2,
            )
            self._oauth_app = PublicClientApplication(
                azure_client_id,
                authority=str(azure_login_url),
                client_credential=None,
            )
            self._get_token = self._get_token_from_public_client

        self._scope = f"api://{azure_application_id}/.default"
        self._account = None

    def _parse_token(self, msal_response: dict) -> str:
        """
        Parse the OAuth2 token from an MSAL response.

        :param msal_response: The MSAL response containing the token.
        :type msal_response: dict
        :return: The OAuth2 token.
        :rtype: str
        """
        if not msal_response.get("access_token"):
            msg = (
                "Failed to acquire access token: "
                f"{msal_response.get('error', 'Unknown error')}"
            )
            raise RuntimeError(msg)

        return msal_response["access_token"]

    def _get_token_from_public_client(self, *, force_refresh: bool = False) -> str:
        """
        Get an OAuth2 token from a PublicClientApplication.

        :param force_refresh: Whether to force a token refresh.
        :type force_refresh: bool
        :return: The OAuth2 token.
        :rtype: str
        """
        if not isinstance(self._oauth_app, PublicClientApplication):
            msg = "oauth_app must be a PublicClientApplication for this method"
            raise TypeError(msg)

        # Uses msal cache if possible, else interactive login
        result = self._oauth_app.acquire_token_silent(
            scopes=[self._scope],
            account=self._account,
            force_refresh=force_refresh,
        )
        if not result:
            result = self._oauth_app.acquire_token_interactive(scopes=[self._scope])

        access_token = self._parse_token(result)

        # After first login, cache the account for silent token acquisition
        if not self._account and (accounts := self._oauth_app.get_accounts()):
            self._account = accounts[0]

        return access_token

    def _get_token_from_confidential_client(
        self,
        *,
        force_refresh: bool = False,  # noqa: ARG002 MSAL will handle refreshing
    ) -> str:
        """
        Get an OAuth2 token from a ConfidentialClientApplication.

        :param force_refresh: Whether to force a token refresh.
        :type force_refresh: bool
        :return: The OAuth2 token.
        :rtype: str
        """
        if not isinstance(self._oauth_app, ConfidentialClientApplication):
            msg = "oauth_app must be a ConfidentialClientApplication for this method"
            raise TypeError(msg)

        # Uses msal cache if possible, else client credentials flow
        result = self._oauth_app.acquire_token_for_client(scopes=[self._scope])

        return self._parse_token(result)

    def _get_token_from_managed_identity(
        self,
        *,
        force_refresh: bool = False,  # noqa: ARG002 MSAL will handle refreshing
    ) -> str:
        """
        Get an OAuth2 token from a ManagedIdentityClient.

        :param force_refresh: Whether to force a token refresh.
        :type force_refresh: bool
        :return: The OAuth2 token.
        :rtype: str
        """
        if not isinstance(self._oauth_app, ManagedIdentityClient):
            msg = "oauth_app must be a ManagedIdentityClient for this method"
            raise TypeError(msg)

        result = self._oauth_app.acquire_token_for_client(
            resource=self._scope.removesuffix("/.default")
        )

        return self._parse_token(result)

    def auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response]:
        """
        Add OAuth2 token to request and handle token refresh on expiration.

        :param request: The request to authenticate.
        :type request: httpx2.Request
        :yield: Authenticated request with token refresh handling.
        :rtype: Generator[httpx2.Request, httpx2.Response]
        """
        # Add initial token
        token = self._get_token()
        request.headers["Authorization"] = f"Bearer {token}"

        response = yield request

        # Check if token expired and retry once with fresh token
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            response.read()
            try:
                json_response: dict = response.json()
                error_detail: str = json_response.get("detail", {})
            except ValueError:
                error_detail = ""

            if error_detail == TOKEN_EXPIRED_MESSAGE:
                # Force refresh token and retry
                token = self._get_token(force_refresh=True)
                request.headers["Authorization"] = f"Bearer {token}"
                yield request


class KeycloakOAuthMiddleware(httpx2.Auth):
    """
    Auth middleware that handles Keycloak OAuth2 token retrieval and refresh.

    This is the Keycloak equivalent of
    :class:`OAuthMiddleware <libs.sdk.src.destiny_sdk.client.OAuthMiddleware>`.

    **Public Client Application (human login)**

    Initial login will be interactive through a browser window. Subsequent token
    retrievals will use cached tokens and refreshes where possible.

    Authorization is the set of client roles held on the repository client of the
    environment being accessed, so the client ID names an environment and no
    scopes are requested.

    .. code-block:: python

        auth = KeycloakOAuthMiddleware(
            keycloak_url="https://auth.evidence-repository.org",
            realm="destiny",
            client_id="destiny-auth-client-staging",
        )

    **Confidential Client (machine-to-machine)**

    Uses client credentials for service-to-service authentication with no user
    interaction. Tokens are re-acquired on expiry (no refresh token).

    .. code-block:: python

        auth = KeycloakOAuthMiddleware(
            keycloak_url="https://auth.evidence-repository.org",
            realm="destiny",
            client_id="my-service-client",
            client_secret="my-secret",
        )

    """

    def __init__(
        self,
        keycloak_url: str,
        realm: str,
        client_id: str,
        client_secret: SecretStr | None = None,
        callback_port: int = 8400,
    ) -> None:
        """
        Initialize the Keycloak auth middleware.

        :param keycloak_url: The base URL of the Keycloak server.
        :type keycloak_url: str
        :param realm: The Keycloak realm name.
        :type realm: str
        :param client_id: The OAuth2 client ID, e.g. destiny-auth-client-staging.
        :type client_id: str
        :param client_secret: The OAuth2 client secret. When provided, uses
            client credentials flow instead of authorization code flow.
        :type client_secret: SecretStr | None
        :param callback_port: Port for local callback server during auth code flow.
        :type callback_port: int
        """
        self._auth_flow: KeycloakClientCredentialsFlow | KeycloakAuthCodeFlow
        if client_secret:
            self._auth_flow = KeycloakClientCredentialsFlow(
                keycloak_url=keycloak_url,
                realm=realm,
                client_id=client_id,
                client_secret=client_secret.get_secret_value(),
            )
            self._get_token = self._get_token_from_client_credentials
        else:
            self._auth_flow = KeycloakAuthCodeFlow(
                keycloak_url=keycloak_url,
                realm=realm,
                client_id=client_id,
                callback_port=callback_port,
            )
            self._get_token = self._get_token_from_auth_code
        self._token: TokenResponse | None = None

    def _get_token_from_auth_code(self, *, force_refresh: bool = False) -> str:
        """
        Get an OAuth2 token using the authorization code flow.

        :param force_refresh: Whether to force a token refresh.
        :type force_refresh: bool
        :return: The OAuth2 access token.
        :rtype: str
        """
        # If we have a token and a refresh token, try to refresh
        if self._token and self._token.refresh_token and force_refresh:
            if not isinstance(self._auth_flow, KeycloakAuthCodeFlow):
                msg = "Auth code flow required for token refresh"
                raise TypeError(msg)
            try:
                self._token = self._auth_flow.refresh_token(self._token.refresh_token)
            except httpx2.HTTPStatusError:
                # Refresh failed, will do full auth flow below
                pass
            else:
                return self._token.access_token
        elif self._token and not force_refresh:
            return self._token.access_token

        # Perform full authentication flow
        self._token = self._auth_flow.authenticate()
        return self._token.access_token

    def _get_token_from_client_credentials(
        self,
        *,
        force_refresh: bool = False,
    ) -> str:
        """
        Get an OAuth2 token using client credentials.

        Client credentials tokens have no refresh token, so on expiry
        we simply re-acquire a new token.

        :param force_refresh: Whether to force re-acquisition of the token.
        :type force_refresh: bool
        :return: The OAuth2 access token.
        :rtype: str
        """
        if self._token and not force_refresh:
            return self._token.access_token

        self._token = self._auth_flow.authenticate()
        return self._token.access_token

    def auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response]:
        """
        Add OAuth2 token to request and handle token refresh on expiration.

        :param request: The request to authenticate.
        :type request: httpx2.Request
        :yield: Authenticated request with token refresh handling.
        :rtype: Generator[httpx2.Request, httpx2.Response]
        """
        # Add initial token
        token = self._get_token()
        request.headers["Authorization"] = f"Bearer {token}"

        response = yield request

        # Check if token expired and retry once with fresh token
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            response.read()
            try:
                json_response: dict = response.json()
                error_detail: str = json_response.get("detail", {})
            except ValueError:
                error_detail = ""

            if error_detail == TOKEN_EXPIRED_MESSAGE:
                # Force refresh token and retry
                token = self._get_token(force_refresh=True)
                request.headers["Authorization"] = f"Bearer {token}"
                yield request


class OAuthMiddleware(httpx2.Auth):
    """
    Auth middleware that routes to either Keycloak or Azure OAuth backends.

    The backend is selected by which kwargs are provided:

    - **Keycloak** (default): the routing target unless any Azure kwarg is given.
      ``env`` (recommended) or ``client_id`` is required.
    - **Azure AD**: pass any ``azure_*`` kwarg or ``use_managed_identity=True``.
      Managed identity is supported. The interactive (public-client) and
      confidential-client (``azure_client_secret``) flows are **deprecated** and
      will be removed in a future release; migrate those callers to Keycloak.

    .. code-block:: python

        # Interactive login for user accounts
        auth = OAuthMiddleware(env="production")

        # Client credentials flow for service accounts
        auth = OAuthMiddleware(
            client_id="your-client-id",
            client_secret="your-client-secret"
        )

    """

    def __init__(  # noqa: PLR0913
        self,
        env: _ENV_TYPE | None = None,
        auth_url: str = "https://auth.evidence-repository.org",
        realm: str = "destiny",
        client_id: str | None = None,
        client_secret: SecretStr | None = None,
        callback_port: int = 8400,
        azure_client_id: str | None = None,
        azure_application_id: str | None = None,
        azure_login_url: HttpUrl | str | None = None,
        azure_client_secret: SecretStr | None = None,
        *,
        use_managed_identity: bool = False,
    ) -> None:
        """Initialize the OAuth middleware."""
        azure_args_present = any(
            [
                azure_client_id,
                azure_application_id,
                azure_login_url,
                azure_client_secret,
                use_managed_identity,
            ]
        )
        self._inner: httpx2.Auth
        if azure_args_present:
            if not azure_client_id or not azure_application_id:
                msg = (
                    "azure_client_id and azure_application_id are required for "
                    "Azure AD authentication."
                )
                raise ValueError(msg)
            self._inner = AzureOAuthMiddleware(
                azure_client_id=azure_client_id,
                azure_application_id=azure_application_id,
                azure_login_url=azure_login_url,
                azure_client_secret=azure_client_secret,
                use_managed_identity=use_managed_identity,
            )
        else:
            if client_secret and not client_id:
                msg = (
                    "client_secret requires an explicit client_id; the "
                    "env-derived client_id is a public client and cannot use "
                    "client credentials. Supply your own client_id, or omit "
                    "client_secret for interactive login."
                )
                raise ValueError(msg)
            if env and not client_id:
                client_id = f"destiny-auth-client-{env}"
            if not client_id:
                msg = "client_id is required if env is not provided"
                raise ValueError(msg)
            self._inner = KeycloakOAuthMiddleware(
                keycloak_url=auth_url,
                realm=realm,
                client_id=client_id,
                client_secret=client_secret,
                callback_port=callback_port,
            )

    def auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response]:
        """Delegate authentication to the routed inner middleware."""
        return self._inner.auth_flow(request)


class OAuthClient:
    """
    Client for interaction with the Destiny API using OAuth2.

    This will apply the provided authentication, usually
    :class:`OAuthMiddleware <libs.sdk.src.destiny_sdk.client.OAuthMiddleware>`,
    to all requests. Some API endpoints are supported directly through methods on this
    class, while others can be accessed through the underlying ``httpx2`` client.

    Example usage:

    .. code-block:: python

        from destiny_sdk.client import OAuthClient

        # Either use env for defaults or provide explicit auth and base_url
        client = OAuthClient(env="production")
        client = OAuthClient(
            base_url="https://destiny-repository.example.com",
            auth=OAuthMiddleware(...),
        )

        # Supported method
        response = client.search(query="example")

        # Unsupported method, use underlying httpx2 client
        response = client.get_client().get("/system/healthcheck/")
    """

    def __init__(
        self,
        base_url: HttpUrl | str | None = None,
        auth: httpx2.Auth | None = None,
        timeout: int = 10,
        *,
        env: _ENV_TYPE | None = None,
    ) -> None:
        """
        Initialize the client.

        :param base_url: The base URL for the Destiny Repository API. Required
            unless ``env`` is provided, in which case it defaults to the API URL
            for that environment.
        :type base_url: HttpUrl | str | None
        :param auth: The middleware for authentication. If not provided and
            ``env`` is given, an :class:`OAuthMiddleware` configured for that
            environment is used.
        :type auth: httpx2.Auth | None
        :param timeout: The timeout for requests, in seconds. Defaults to 10 seconds.
        :type timeout: int
        :param env: The Destiny environment. When set, fills in
            defaults for ``base_url`` and ``auth`` if either is omitted.
        :type env: _ENV_TYPE | None
        :raises ValueError: If neither ``base_url`` nor ``env`` is provided.
        """
        if env is not None:
            base_url = base_url or _DEFAULT_API_URLS[env]
            auth = auth or OAuthMiddleware(env=env)
        elif auth is None or base_url is None:
            missing = [
                name
                for name, value in (("auth", auth), ("base_url", base_url))
                if value is None
            ]
            msg = f"{' and '.join(missing)} required when env is not provided"
            raise ValueError(msg)

        self._client = httpx2.Client(
            base_url=str(base_url).removesuffix("/").removesuffix("/v1") + "/v1",
            headers={
                "Content-Type": "application/json",
                "User-Agent": user_agent,
            },
            timeout=timeout,
        )

        self._client.auth = auth

    def _raise_for_status(self, response: httpx2.Response) -> None:
        """
        Raise an error if the response status is not successful.

        :param response: The HTTP response to check.
        :type response: httpx2.Response
        :raises httpx2.HTTPStatusError: If the response status is not successful.
        """
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError as exc:
            msg = (
                f"Error response {exc.response.status_code} from "
                f"{exc.request.url}: {exc.response.text}"
            )
            raise httpx2.HTTPStatusError(
                msg, request=exc.request, response=exc.response
            ) from exc

    def search(  # noqa: PLR0913
        self,
        query: str,
        start_year: int | None = None,
        end_year: int | None = None,
        annotations: list[str | AnnotationFilter] | None = None,
        concepts: list[str | Collection[str]] | None = None,
        sort: str | list[str] | None = None,
        page: int = 1,
        timeout: int | None = None,
        *,
        countries: list[str | Collection[str]] | None = None,
        country_wb_regions: list[str | Collection[str]] | None = None,
        country_wb_income_groups: list[str | Collection[str]] | None = None,
        page_size: int | None = None,
    ) -> ReferenceSearchResult:
        """
        Send a search request to the Destiny Repository API.

        See also: :ref:`search-procedure`.

        :param query: The search query string.
        :type query: str
        :param start_year: The start year for filtering results.
        :type start_year: int | None
        :param end_year: The end year for filtering results.
        :type end_year: int | None
        :param annotations: A list of annotation filters to apply.
        :type annotations: list[str | libs.sdk.src.destiny_sdk.search.AnnotationFilter] | None
        :param concepts: A list of linked-data concept filters. Each entry ANDs
            with the others. Pass a single URI string for a single match, or a
            collection of URIs to OR them within a single filter.
        :type concepts: list[str | collections.abc.Collection[str]] | None
        :param sort: The field or fields to sort the results by, applied in order.
        :type sort: str | list[str] | None
        :param page: The page number of results to retrieve.
        :type page: int
        :param timeout: The timeout for the request, in seconds. If provided, this
            will override the client timeout.
        :type timeout: int | None
        :param countries: A list of country filters, as ISO 3166-1 alpha-2 codes.
            Each entry ANDs with the others; pass a collection of codes to OR them.
        :type countries: list[str | collections.abc.Collection[str]] | None
        :param country_wb_regions: A list of World Bank region filters. Each entry
            ANDs with the others; pass a collection of region IDs to OR them.
        :type country_wb_regions: list[str | collections.abc.Collection[str]] | None
        :param country_wb_income_groups: A list of World Bank income group filters.
            Each entry ANDs with the others; pass a collection of group IDs to OR
            them.
        :type country_wb_income_groups: list[str | collections.abc.Collection[str]] | None
        :param page_size: The number of results per page. Don't change it while
            paging through a search.
        :type page_size: int | None
        :return: The response from the API.
        :rtype: libs.sdk.src.destiny_sdk.references.ReferenceSearchResult
        """  # noqa: E501
        params = {"q": query, "page": page}
        if page_size is not None:
            params["page_size"] = page_size
        if start_year:
            params["start_year"] = start_year
        if end_year:
            params["end_year"] = end_year
        if annotations:
            params["annotation"] = [str(annotation) for annotation in annotations]
        for param, filters in (
            ("concept", concepts),
            ("country", countries),
            ("country_wb_region", country_wb_regions),
            ("country_wb_income_group", country_wb_income_groups),
        ):
            if filters:
                params[param] = [
                    value if isinstance(value, str) else ",".join(value)
                    for value in filters
                ]
        if sort:
            params["sort"] = sort
        response = self._client.get(
            "/references/search/",
            params=params,
            timeout=timeout or httpx2.USE_CLIENT_DEFAULT,
        )
        self._raise_for_status(response)
        return ReferenceSearchResult.model_validate(response.json())

    def lookup(
        self,
        identifiers: list[str | IdentifierLookup],
        timeout: int | None = None,
    ) -> list[Reference]:
        """
        Lookup references by identifiers.

        See also: :ref:`lookup-procedure`.

        :param identifiers: The identifiers to look up.
        :type identifiers: list[str | libs.sdk.src.destiny_sdk.identifiers.IdentifierLookup]
        :param timeout: The timeout for the request, in seconds. If provided, this
            will override the client timeout.
        :type timeout: int | None
        :return: The list of references matching the identifiers.
        :rtype: list[libs.sdk.src.destiny_sdk.references.Reference]
        """  # noqa: E501
        response = self._client.get(
            "/references/",
            params={
                "identifier": ",".join([str(identifier) for identifier in identifiers])
            },
            timeout=timeout or httpx2.USE_CLIENT_DEFAULT,
        )
        self._raise_for_status(response)
        return TypeAdapter(list[Reference]).validate_python(response.json())

    @overload
    def request_search_enhancement(
        self,
        robot_id: UUID | str,
        search_query: str,
        source: str | None = None,
        *,
        dry_run: Literal[False] = False,
        timeout: int | None = None,
    ) -> SearchEnhancementRequestRead: ...

    @overload
    def request_search_enhancement(
        self,
        robot_id: UUID | str,
        search_query: str,
        source: str | None = None,
        *,
        dry_run: Literal[True],
        timeout: int | None = None,
    ) -> SearchResultTotal: ...

    def request_search_enhancement(
        self,
        robot_id: UUID | str,
        search_query: str,
        source: str | None = None,
        *,
        dry_run: bool = False,
        timeout: int | None = None,
    ) -> SearchEnhancementRequestRead | SearchResultTotal:
        """
        Request enhancements for every reference matching a search.

        The ``search_query`` uses the same Lucene syntax as :meth:`search`; see
        :ref:`search-procedure`.

        See also: :ref:`search-enhancement-procedure`.

        :param robot_id: The robot to be used to create the enhancements.
        :type robot_id: libs.sdk.src.destiny_sdk.core.UUID | str
        :param search_query: The Lucene query string selecting references to enhance.
        :type search_query: str
        :param source: An optional source identifier for the enhancement request.
        :type source: str | None
        :param dry_run: If ``True``, synchronously return the number of matching
            references without creating a request. Defaults to ``False``.
        :type dry_run: bool
        :param timeout: The timeout for the request, in seconds. If provided, this
            will override the client timeout.
        :type timeout: int | None
        :return: The pollable request status, or the match count for a dry run.
        :rtype: libs.sdk.src.destiny_sdk.robots.SearchEnhancementRequestRead | libs.sdk.src.destiny_sdk.search.SearchResultTotal
        """  # noqa: E501
        request_in = SearchEnhancementRequestIn(
            robot_id=robot_id,
            search_query=search_query,
            source=source,
        )
        response = self._client.post(
            "/enhancement-requests/search/",
            params={"dry_run": dry_run},
            json=request_in.model_dump(mode="json"),
            timeout=timeout or httpx2.USE_CLIENT_DEFAULT,
        )
        self._raise_for_status(response)
        if dry_run:
            return SearchResultTotal.model_validate(response.json())
        return SearchEnhancementRequestRead.model_validate(response.json())

    def get_search_enhancement_request(
        self,
        enhancement_request_id: UUID | str,
        timeout: int | None = None,
    ) -> SearchEnhancementRequestRead:
        """
        Get the current status of a search-based enhancement request.

        The returned model tracks two phases: ``search_status`` for scanning the
        search and requesting enhancements, and ``request_status`` for the downstream
        processing of those enhancements.

        See also: :ref:`search-enhancement-procedure`.

        :param enhancement_request_id: The ID of the search enhancement request, as
            returned by :meth:`request_search_enhancement`.
        :type enhancement_request_id: libs.sdk.src.destiny_sdk.core.UUID | str
        :param timeout: The timeout for the request, in seconds. If provided, this
            will override the client timeout.
        :type timeout: int | None
        :return: The current status of the search enhancement request.
        :rtype: libs.sdk.src.destiny_sdk.robots.SearchEnhancementRequestRead
        """
        response = self._client.get(
            f"/enhancement-requests/search/{enhancement_request_id}/",
            timeout=timeout or httpx2.USE_CLIENT_DEFAULT,
        )
        self._raise_for_status(response)
        return SearchEnhancementRequestRead.model_validate(response.json())

    def get_client(self) -> httpx2.Client:
        """
        Get the underlying ``httpx2`` client.

        This can be used to make custom requests not covered by the SDK methods.

        :return: The underlying ``httpx2`` client with authentication attached.
        :rtype: `httpx2.Client <https://pydantic.dev/docs/httpx2/advanced/clients/>`_
        """
        return self._client
