"""
Tools for authorising requests.

Authentication assistance methods.

This module is based on the following references :

- https://learn.microsoft.com/en-us/entra/identity-platform/access-tokens#validate-tokens
- https://learn.microsoft.com/en-us/entra/identity-platform/claims-validation
- https://github.com/Azure-Samples/ms-identity-python-webapi-azurefunctions/blob/master/Function/secureFlaskApp/__init__.py
- https://github.com/425show/fastapi_microsoft_identity/blob/main/fastapi_microsoft_identity/auth_service.py
"""

import hmac
import json
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from enum import StrEnum, auto
from typing import Annotated, Any, NamedTuple, Protocol
from uuid import UUID

import destiny_sdk
from cachetools import TTLCache
from fastapi import Depends, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from httpx2 import AsyncClient
from joserfc import errors as joserfc_errors
from joserfc import jws as joserfc_jws
from joserfc import jwt as joserfc_jwt
from joserfc.jwk import KeySet
from opentelemetry import trace

from app.core.config import get_settings
from app.core.entitlements import Entitlement
from app.core.exceptions import AuthError, NotFoundError
from app.core.telemetry.attributes import Attributes

CACHE_TTL = 60 * 60 * 24  # 24 hours

settings = get_settings()

# Dependency to get the token from the Authorization header
# `auto_error=False` allows us to provide a more meaningful error message
# when the token is missing.
# Also allows the ignoring bearer tokens when during testing
# or in development environments
security = HTTPBearer(auto_error=False)


class AuthRole(StrEnum):
    """Enum describing the available app roles that can be granted to applications."""

    ADMINISTRATOR = "administrator"
    IMPORT_WRITER = "import.writer"
    REFERENCE_READER = "reference.reader"
    REFERENCE_FULL_TEXT_READER = "reference.full_text.reader"
    REFERENCE_LARGE_EXPORT_REQUESTER = "reference.large_export.requester"
    REFERENCE_DEDUPLICATOR = "reference.deduplicator"
    ENHANCEMENT_REQUEST_WRITER = "enhancement_request.writer"
    ROBOT_WRITER = "robot.writer"
    ROBOT_ENTITLEMENT_WRITER = "robot.entitlement.writer"


class AuthScope(StrEnum):
    """Enum describing the available auth scopes can be granted to users."""

    ADMINISTRATOR = "administrator.all"
    IMPORT_WRITER = "import.writer.all"
    REFERENCE_READER = "reference.reader.all"
    REFERENCE_FULL_TEXT_READER = "reference.full_text.reader.all"
    REFERENCE_LARGE_EXPORT_REQUESTER = "reference.large_export.requester.all"
    REFERENCE_DEDUPLICATOR = "reference.deduplicator.all"
    ENHANCEMENT_REQUEST_WRITER = "enhancement_request.writer.all"
    ROBOT_WRITER = "robot.writer.all"
    ROBOT_ENTITLEMENT_WRITER = "robot.entitlement.writer.all"


class HMACClientType(StrEnum):
    """
    Enum describing the type of HMAC client.

    This is only used for telemetry purposes.
    """

    ROBOT = auto()


class SubjectType(StrEnum):
    """Enum describing the type of authenticated subject."""

    USER = auto()
    SERVICE = auto()
    ROBOT = auto()
    BYPASS = auto()


_ENTITLEMENT_TO_GRANTS: dict[Entitlement, frozenset[str]] = {
    Entitlement.FULL_TEXT: frozenset(
        {
            AuthScope.REFERENCE_FULL_TEXT_READER.value,
            AuthRole.REFERENCE_FULL_TEXT_READER.value,
        }
    ),
    Entitlement.ROBOT_ENTITLEMENT_WRITER: frozenset(
        {
            AuthScope.ROBOT_ENTITLEMENT_WRITER.value,
            AuthRole.ROBOT_ENTITLEMENT_WRITER.value,
        }
    ),
    Entitlement.LARGE_EXPORT_REQUESTER: frozenset(
        {
            AuthScope.REFERENCE_LARGE_EXPORT_REQUESTER.value,
            AuthRole.REFERENCE_LARGE_EXPORT_REQUESTER.value,
        }
    ),
}


def derive_entitlements(
    subject_type: SubjectType,
    granted: frozenset[str] = frozenset(),
) -> frozenset[Entitlement]:
    """
    Compute the entitlements granted to a JWT principal.

    ``granted`` is the set of grants carried in the token: scopes and
    app roles on the Azure path, client roles on the Keycloak path.
    Robots authenticate via HMAC and source their entitlements from the
    ``Robot`` record directly, bypassing this function.
    """
    if subject_type is SubjectType.BYPASS:
        return frozenset(Entitlement)
    return frozenset(
        entitlement
        for entitlement, grants in _ENTITLEMENT_TO_GRANTS.items()
        if grants & granted
    )


class AuthMethod(Protocol):
    """

    Protocol for auth methods, enforcing the implementation of __call__().

    Inherit from this class when adding an auth implementation.

    This allows FastAPI to call class instances as dependencies in FastAPI routes,
    see https://fastapi.tiangolo.com/advanced/advanced-dependencies

        .. code-block:: python

            auth = AuthMethod()

            router = APIRouter(
                prefix="/imports", tags=["imports"], dependencies=[Depends(auth)]
            )

    """

    async def __call__(
        self,
        request: Request,
        credentials: HTTPAuthorizationCredentials | None,
    ) -> frozenset[Entitlement]:
        """
        Callable interface to allow use as a dependency.

        :param credentials: The bearer token provided in the request (as a dependency)
        :type credentials: HTTPAuthorizationCredentials | None
        :raises NotImplementedError: __call__() method has not been implemented.
        :return: The entitlements granted to the authenticated principal.
        :rtype: frozenset[Entitlement]
        """
        raise NotImplementedError


class JwtAuth(AuthMethod, ABC):
    """Abstract base for JWT-based authentication methods."""

    @abstractmethod
    async def verify_token(self, token: str) -> dict[str, Any]:
        """Verify a JWT and return the decoded claims."""
        ...


class StrategyAuth(AuthMethod):
    """
    A meta-auth method which chooses the auth method at runtime.

    Calls the auth strategy selector every time the dependency is invoked.

        .. code-block:: python

            def auth_strategy():
                return AzureJwtAuth(
                    application_id=settings.application_id,
                    scope=AuthScopes.READ,
                )

            strategy_auth = StrategyAuth(selector=auth_strategy)

            router = APIRouter(
                prefix="/imports",
                tags=["imports"],
                dependencies=[Depends(strategy_auth)]
            )

    """

    _selector: Callable[[], AuthMethod]

    def __init__(
        self,
        selector: Callable[[], AuthMethod],
    ) -> None:
        """
        Initialise strategy.

        :param selector: A callable which returns the AuthMethod to be used.
        :type selector: Callable[[], AuthMethod]

        """
        self._selector = selector

    def _get_strategy(self) -> AuthMethod:
        return self._selector()

    async def __call__(
        self,
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    ) -> frozenset[Entitlement]:
        """Callable interface to allow use as a dependency."""
        return await self._get_strategy()(request=request, credentials=credentials)


class CachingStrategyAuth(StrategyAuth):
    """
    A subclass of StrategyAuth which caches the selected strategy across calls.

    .. code-block:: python

            def auth_strategy():
                return AzureJwtAuth(
                    application_id=settings.application_id,
                    scope=AuthScopes.READ,
                )

            caching_auth = CachingStrategyAuth(selector=auth_strategy)

            router = APIRouter(
                prefix="/imports",
                tags=["imports"],
                dependencies=[Depends(caching_auth)]
            )

    """

    _cached_strategy: AuthMethod | None

    def __init__(self, selector: Callable[[], AuthMethod]) -> None:
        """
        Initialise strategy.

        :param selector: A callable which returns the AuthMethod to be used.
        :type selector: Callable[[], AuthMethod]

        """
        super().__init__(selector)
        self._cached_strategy = None

    def _get_strategy(self) -> AuthMethod:
        if self._cached_strategy:
            return self._cached_strategy
        self._cached_strategy = super()._get_strategy()
        return self._cached_strategy

    def reset(self) -> None:
        """Reset the cached strategy so it is fetched at next call."""
        self._cached_strategy = None


def _unverified_claims(token: str) -> dict[str, Any]:
    """Read a token's claims without verifying its signature."""
    try:
        claims = json.loads(joserfc_jws.extract_compact(token.encode()).payload)
    # joserfc raises a bare TypeError for some malformed headers, e.g. a JSON list
    except (ValueError, TypeError) as exc:
        raise joserfc_errors.DecodeError from exc
    if not isinstance(claims, dict):
        raise joserfc_errors.DecodeError
    return claims


class AzureJwtAuth(JwtAuth):
    """
    AuthMethod for authorizing requests using the JWT provided by Azure.

    When using AzureJwtAuth implement your auth scopes as a StrEnum

    To use AzureJwtAuth you will need to have an Entra Id application registration
    with app roles configured for your auth scopes.

    Any client communicating with your service requires assignment to the app role
    that matches the auth scope it wishes to use. Azure will provide these scopes
    back in the JWT.

        .. code-block:: python

            class AuthScopes(StrEnum):
                READ = "read"

            def auth_strategy():
                return AzureJwtAuth(
                    application_id=settings.application_id,
                    scope=AuthScopes.READ,
                )

            caching_auth = CachingStrategyAuth(selector=auth_strategy)

            router = APIRouter(
                prefix="/imports",
                tags=["imports"],
                dependencies=[Depends(caching_auth)]
            )

    """

    def __init__(
        self,
        application_id: str,
        scope: StrEnum | None = None,
        role: StrEnum | None = None,
        cache_ttl: int = CACHE_TTL,
    ) -> None:
        """
        Initialize the dependency.

        Args:
        application_id (str): The Azure AD application ID
        scope (AuthScopes): The authorization scope for delegated (user) tokens
        role (AuthRoles): The authorization role for application tokens
        cache_ttl (int): Time to live for cache entries, defaults to 24 hours.

        """
        self.api_audience = application_id
        self.scope = scope
        self.role = role
        self.login_url = settings.azure_login_url.rstrip("/")
        self.issuer = f"{self.login_url}/v2.0"
        self.cache: TTLCache = TTLCache(maxsize=1, ttl=cache_ttl)

        self._claims_registry = joserfc_jwt.JWTClaimsRegistry(
            iss={"essential": True, "value": self.issuer},
            aud={"essential": True, "value": self.api_audience},
        )

    async def verify_token(self, token: str) -> dict[str, Any]:
        """
        Verify the token using the JWKS fetched from the Microsoft Entra endpoint.

        Args:
        token (str): The JWT to be verified

        """
        jwks = self.cache.get("jwks")
        cached_jwks = bool(jwks)

        if not jwks:
            try:
                jwks = await self._get_microsoft_keys()
            except Exception as exc:
                raise AuthError(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Unable to fetch signing keys from identity provider.",
                ) from exc
            self.cache["jwks"] = jwks

        try:
            decoded = joserfc_jwt.decode(token, jwks, algorithms=["RS256"])
            self._claims_registry.validate(decoded.claims)
            return dict(decoded.claims)

        except joserfc_errors.ExpiredTokenError as exc:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=destiny_sdk.auth.TOKEN_EXPIRED_MESSAGE,
            ) from exc

        except joserfc_errors.ClaimError as exc:
            unverified = _unverified_claims(token)
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    f"Incorrect claims ({exc.description}). "
                    f"Expected aud={self.api_audience}, got={unverified.get('aud')}. "
                    f"Expected iss={self.issuer}, got={unverified.get('iss')}"
                ),
            ) from exc

        # Only these can mean the cached keys are stale, so junk tokens don't refetch
        except (
            joserfc_errors.InvalidKeyIdError,
            joserfc_errors.BadSignatureError,
        ) as exc:
            if cached_jwks:
                self.cache.pop("jwks", None)
                return await self.verify_token(token)
            if isinstance(exc, joserfc_errors.InvalidKeyIdError):
                raise AuthError(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Unable to find appropriate key.",
                ) from exc
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to parse authentication token.",
            ) from exc

        # joserfc raises a bare TypeError for some malformed headers, e.g. a JSON list
        except (joserfc_errors.JoseError, TypeError) as exc:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to parse authentication token.",
            ) from exc

    async def _get_microsoft_keys(self) -> KeySet:
        async with AsyncClient() as client:
            response = await client.get(f"{self.login_url}/discovery/v2.0/keys")
            response.raise_for_status()
            return KeySet.import_key_set(response.json())

    def _require_scope_or_role(self, verified_claims: dict[str, Any]) -> SubjectType:
        # Delegated (user) token: check scopes
        if self.scope and verified_claims.get("scp"):
            scopes = verified_claims["scp"].split()
            if self.scope.value in scopes:
                return SubjectType.USER

            raise AuthError(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"IDW10203: The scope permissions (scp) claim does not contain the required scope {self.scope.value}",  # noqa: E501
            )

        # Application token: check roles
        if self.role and verified_claims.get("roles"):
            roles = verified_claims["roles"]
            if self.role.value in roles:
                return SubjectType.SERVICE

            raise AuthError(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"IDW10203: The role permissions (roles) claim does not contain the required role {self.role.value}",  # noqa: E501
            )

        raise AuthError(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="IDW10201: Neither scope or roles claim was found in the bearer token.",  # noqa: E501
        )

    async def __call__(
        self,
        request: Request,  # noqa: ARG002
        credentials: HTTPAuthorizationCredentials | None,
    ) -> frozenset[Entitlement]:
        """Authenticate the request."""
        if not credentials:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authorization HTTPBearer header missing.",
            )
        verified_claims = await self.verify_token(credentials.credentials)
        subject_type = self._require_scope_or_role(verified_claims)

        scopes = set(verified_claims.get("scp", "").split())
        roles = set(verified_claims.get("roles", []))

        span = trace.get_current_span()
        span.set_attribute(Attributes.USER_AUTH_METHOD, "azure-jwt")
        span.set_attribute(Attributes.USER_SUBJECT_TYPE, subject_type.value)
        if oid := verified_claims.get("oid"):
            span.set_attribute(Attributes.USER_ID, oid)
        if roles:
            span.set_attribute(Attributes.USER_ROLES, ",".join(roles))

        return derive_entitlements(subject_type, frozenset(scopes | roles))


class KeycloakJwtAuth(JwtAuth):
    """
    AuthMethod for authorizing requests using JWTs issued by Keycloak.

    Similar to AzureJwtAuth but configured for Keycloak's OIDC endpoints.
    Uses joserfc for JWT verification and JWKS handling.

    Authorization is the set of client roles held on ``client_id``.

    Example:
        .. code-block:: python

            def auth_strategy():
                return KeycloakJwtAuth(
                    keycloak_url="https://keycloak-deployment.org",
                    realm="destiny",
                    client_id="destiny-repository-client-id",
                    role=AuthRole.REFERENCE_READER,
                )

            caching_auth = CachingStrategyAuth(selector=auth_strategy)

            router = APIRouter(
                prefix="/references",
                tags=["references"],
                dependencies=[Depends(caching_auth)]
            )

    """

    def __init__(  # noqa: PLR0913
        self,
        keycloak_url: str,
        realm: str,
        client_id: str,
        scope: StrEnum | None = None,
        role: StrEnum | None = None,
        cache_ttl: int = CACHE_TTL,
        issuer_url: str | None = None,
    ) -> None:
        """
        Initialize the Keycloak JWT auth dependency.

        Args:
            keycloak_url: The base URL of the Keycloak server (used for JWKS fetching)
            realm: The Keycloak realm name
            client_id: The client ID (audience) for token validation, and the
                `resource_access` key authorization is read from.
            scope: Accepted for parity with `AzureJwtAuth` and ignored.
            role: The required role in `resource_access.{client_id}.roles`
            cache_ttl: Time to live for JWKS cache entries, defaults to 24 hours
            issuer_url: Optional separate URL for token issuer validation. Defaults to
                keycloak_url if not provided. Useful when tokens are issued with a
                different URL than the internal JWKS endpoint (e.g., in Docker).

        """
        self.keycloak_url = keycloak_url.rstrip("/")
        self.realm = realm
        self.client_id = client_id
        self.scope = scope
        self.role = role
        self.cache: TTLCache = TTLCache(maxsize=1, ttl=cache_ttl)

        issuer_base = (issuer_url or keycloak_url).rstrip("/")
        self.issuer = f"{issuer_base}/realms/{self.realm}"
        self.jwks_uri = (
            f"{self.keycloak_url}/realms/{self.realm}/protocol/openid-connect/certs"
        )

        self._claims_registry = joserfc_jwt.JWTClaimsRegistry(
            iss={"essential": True, "value": self.issuer},
            aud={"essential": True, "value": self.client_id},
        )

    async def verify_token(self, token: str) -> dict[str, Any]:
        """
        Verify the token using JWKS fetched from Keycloak.

        Uses joserfc for JWT decoding and JWKS key matching.

        Args:
            token: The JWT to be verified

        Returns:
            The decoded token payload

        Raises:
            AuthError: If token verification fails

        """
        jwks = self.cache.get("jwks")
        cached_jwks = bool(jwks)

        if not jwks:
            try:
                jwks = await self._get_keycloak_keys()
            except Exception as exc:
                raise AuthError(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Unable to fetch signing keys from identity provider.",
                ) from exc
            self.cache["jwks"] = jwks

        try:
            decoded = joserfc_jwt.decode(token, jwks, algorithms=["RS256"])
            self._claims_registry.validate(decoded.claims)
            return dict(decoded.claims)

        except joserfc_errors.ExpiredTokenError as exc:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=destiny_sdk.auth.TOKEN_EXPIRED_MESSAGE,
            ) from exc

        except joserfc_errors.InvalidClaimError as exc:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid token claims: {exc}",
            ) from exc

        except joserfc_errors.JoseError as exc:
            # If we had cached JWKS and verification failed,
            # try refreshing the keys (key rotation)
            if cached_jwks:
                self.cache.pop("jwks", None)
                return await self.verify_token(token)
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to parse authentication token.",
            ) from exc

        # joserfc raises a bare TypeError for some malformed headers, e.g. a JSON list
        except TypeError as exc:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to parse authentication token.",
            ) from exc

    async def _get_keycloak_keys(self) -> KeySet:
        """Fetch and import JWKS from Keycloak's OIDC endpoint."""
        async with AsyncClient() as client:
            response = await client.get(self.jwks_uri)
            response.raise_for_status()
            return KeySet.import_key_set(response.json())

    def _extract_roles(self, verified_claims: dict[str, Any]) -> frozenset[str]:
        """
        Collect the client roles granted on this deployment's Keycloak client.

        Take roles from its ``resource_access`` entry alone.
        """
        return frozenset(
            verified_claims.get("resource_access", {})
            .get(self.client_id, {})
            .get("roles", [])
        )

    def _subject_type(self, verified_claims: dict[str, Any]) -> SubjectType:
        """
        Classify the authenticated principal, for telemetry only.

        Keycloak names a service account's principal ``service-account-{azp}``;
        any other token carrying ``preferred_username`` belongs to a user.
        """
        username = verified_claims.get("preferred_username")
        azp = verified_claims.get("azp")
        if username and username != f"service-account-{azp}":
            return SubjectType.USER
        return SubjectType.SERVICE

    def _require_role(self, verified_claims: dict[str, Any]) -> SubjectType:
        """Check for the required client role in the Keycloak token."""
        if self.role and self.role.value in self._extract_roles(verified_claims):
            return self._subject_type(verified_claims)

        raise AuthError(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The token does not contain the required role.",
        )

    async def __call__(
        self,
        request: Request,  # noqa: ARG002
        credentials: HTTPAuthorizationCredentials | None,
    ) -> frozenset[Entitlement]:
        """Authenticate the request using Keycloak JWT."""
        if not credentials:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authorization HTTPBearer header missing.",
            )

        verified_claims = await self.verify_token(credentials.credentials)
        subject_type = self._require_role(verified_claims)

        roles = self._extract_roles(verified_claims)

        span = trace.get_current_span()
        span.set_attribute(Attributes.USER_AUTH_METHOD, "keycloak-jwt")
        span.set_attribute(Attributes.USER_SUBJECT_TYPE, subject_type.value)
        if sub := verified_claims.get("sub"):
            span.set_attribute(Attributes.USER_ID, sub)
        if roles:
            span.set_attribute(Attributes.USER_ROLES, ",".join(roles))

        return derive_entitlements(subject_type, roles)


class MultiIssuerJwtAuth(JwtAuth):
    """
    Accepts JWTs from both Azure AD and Keycloak.

    Routes tokens to the correct validator by peeking at the unverified
    ``iss`` claim. The peeked claim is used ONLY for routing — each
    delegated validator performs full cryptographic verification.
    """

    def __init__(
        self,
        azure_auth: AzureJwtAuth,
        keycloak_auth: KeycloakJwtAuth,
    ) -> None:
        """
        Initialize multi-issuer auth with both Azure AD and Keycloak validators.

        Issuer patterns are derived from the auth instances themselves:
        - Azure: ``{login_url}/v2.0`` (matching AzureJwtAuth.verify_token)
        - Keycloak: ``keycloak_auth.issuer`` (set during KeycloakJwtAuth.__init__)

        Args:
            azure_auth: The Azure AD JWT validator
            keycloak_auth: The Keycloak JWT validator

        """
        self._azure_auth = azure_auth
        self._keycloak_auth = keycloak_auth
        self._azure_issuer = azure_auth.issuer
        self._keycloak_issuer = keycloak_auth.issuer

    def _select_validator(self, token: str) -> JwtAuth:
        """
        Route to the correct validator based on the unverified issuer.

        The ``iss`` claim is peeked without cryptographic verification
        and is used solely for routing. The selected validator performs
        full token verification independently.
        """
        try:
            unverified = _unverified_claims(token)
        except joserfc_errors.JoseError as exc:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to parse authentication token.",
            ) from exc

        issuer = unverified.get("iss")
        if not issuer:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token does not contain an issuer claim.",
            )

        if issuer == self._azure_issuer:
            return self._azure_auth
        if issuer == self._keycloak_issuer:
            return self._keycloak_auth

        raise AuthError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token issuer is not recognized.",
        )

    async def verify_token(self, token: str) -> dict[str, Any]:
        """Route to the correct validator and verify the token."""
        validator = self._select_validator(token)
        return await validator.verify_token(token)

    async def __call__(
        self,
        request: Request,
        credentials: HTTPAuthorizationCredentials | None,
    ) -> frozenset[Entitlement]:
        """Authenticate by routing to the correct issuer-specific validator."""
        if not credentials:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authorization HTTPBearer header missing.",
            )
        validator = self._select_validator(credentials.credentials)
        return await validator(request=request, credentials=credentials)


class SuccessAuth(AuthMethod):
    """
    A fake auth class that will always respond successfully.

    Intended for use in local environments and for testing.

    Not for production use!
    """

    _succeed: bool

    def __init__(self) -> None:
        """Initialize the fake auth callable."""

    async def __call__(
        self,
        request: Request,  # noqa: ARG002
        credentials: Annotated[  # noqa: ARG002
            HTTPAuthorizationCredentials | None,
            Depends(security),
        ],
    ) -> frozenset[Entitlement]:
        """Grant the full set of entitlements without verifying credentials."""
        span = trace.get_current_span()
        span.set_attribute(Attributes.USER_AUTH_METHOD, "bypass")
        span.set_attribute(Attributes.USER_SUBJECT_TYPE, SubjectType.BYPASS.value)

        return derive_entitlements(SubjectType.BYPASS)


def _build_jwt_auth(
    application_id: str,
    scope: AuthScope | None,
    role: AuthRole | None,
) -> JwtAuth:
    """Build the appropriate JWT auth based on the configured provider."""
    if settings.auth_provider == "azure":
        return AzureJwtAuth(
            application_id=application_id,
            scope=scope,
            role=role,
        )

    if not settings.keycloak_url or not settings.keycloak_client_id:
        msg = (
            f"auth_provider='{settings.auth_provider}' requires "
            "keycloak_url and keycloak_client_id"
        )
        raise ValueError(msg)

    keycloak_auth = KeycloakJwtAuth(
        keycloak_url=settings.keycloak_url,
        realm=settings.keycloak_realm,
        client_id=settings.keycloak_client_id,
        scope=scope,
        role=role,
        issuer_url=settings.keycloak_issuer_url,
    )

    if settings.auth_provider == "keycloak":
        return keycloak_auth

    return MultiIssuerJwtAuth(
        azure_auth=AzureJwtAuth(
            application_id=application_id,
            scope=scope,
            role=role,
        ),
        keycloak_auth=keycloak_auth,
    )


def choose_auth_strategy(
    application_id: str,
    auth_scope: AuthScope | None = None,
    auth_role: AuthRole | None = None,
    *,
    bypass_auth: bool,
) -> AuthMethod:
    """Choose a strategy for our authorization based on configured provider."""
    if bypass_auth:
        return SuccessAuth()

    return _build_jwt_auth(application_id, auth_scope, auth_role)


class ClientAuthInfo(NamedTuple):
    """HMAC client credentials and entitlements as returned by the lookup callable."""

    secret: str
    entitlements: frozenset[Entitlement]


class HMACMultiClientAuth(AuthMethod):
    """
    Adds HMAC auth that supports authenticating with multiple clients.

    Uses a client auth info lookup function provided at initialisation,
    which is then called with the client_id provided in the request header
    and returns the client's secret and entitlements.
    """

    def __init__(
        self,
        get_client_auth_info: Callable[[UUID], Awaitable[ClientAuthInfo]],
        client_type: HMACClientType,
    ) -> None:
        """
        Initialize with a client auth info lookup callable.

        :param get_client_auth_info: Callable returning ``(secret, entitlements)``
            for a client id.
        :param client_type: The type of client this auth method is for.
            Only used for telemetry.
        """
        self.get_auth_info = get_client_auth_info
        self._type = client_type

    async def __call__(
        self,
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = None,  # noqa: ARG002
    ) -> frozenset[Entitlement]:
        """Perform Authorization check."""
        auth_headers = destiny_sdk.auth.HMACAuthorizationHeaders.from_request(request)

        span = trace.get_current_span()
        span.set_attribute(
            Attributes.USER_ID, f"{self._type.value}:{auth_headers.client_id}"
        )
        span.set_attribute(Attributes.USER_AUTH_METHOD, "hmac")
        span.set_attribute(Attributes.USER_SUBJECT_TYPE, SubjectType.ROBOT.value)

        request_body = await request.body()

        try:
            auth_info = await self.get_auth_info(auth_headers.client_id)
        except NotFoundError as exc:
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    f"{self._type} client {auth_headers.client_id} does not exist."
                ),
            ) from exc

        expected_signature = destiny_sdk.client.create_signature(
            secret_key=auth_info.secret,
            request_body=request_body,
            client_id=auth_headers.client_id,
            timestamp=auth_headers.timestamp,
        )

        if not hmac.compare_digest(auth_headers.signature, expected_signature):
            raise AuthError(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Signature is invalid."
            )

        request.state.hmac_client_id = auth_headers.client_id
        return auth_info.entitlements


def choose_hmac_auth_strategy(
    get_client_auth_info: Callable[[UUID], Awaitable[ClientAuthInfo]],
    client_type: HMACClientType,
) -> AuthMethod:
    """Choose an HMAC auth method."""
    if settings.running_locally:
        return SuccessAuth()

    return HMACMultiClientAuth(
        get_client_auth_info=get_client_auth_info, client_type=client_type
    )


class HybridAuth(AuthMethod):
    """
    An auth method that accepts both JWT (Bearer token) and HMAC authentication.

    This class tries JWT authentication first (if Bearer token is present),
    then falls back to HMAC authentication if no Bearer token or JWT fails.

    Example:
        .. code-block:: python

            def hybrid_auth_dependency(
                request: Request,
                robot_service: Annotated[RobotService, Depends(robot_service)],
                credentials: Annotated[
                    HTTPAuthorizationCredentials | None,
                    Depends(security)
                ],
            ) -> bool:
                hybrid_auth = HybridAuth(
                    jwt_auth=AzureJwtAuth(
                        application_id=settings.application_id,
                        scope=AuthScopes.READ,
                    ),
                    hmac_auth=HMACMultiClientAuth(
                        get_client_auth_info=robot_service.get_robot_auth_info
                    ),
                )
                return await hybrid_auth.authenticate(request, credentials)

            @router.get("/", dependencies=[Depends(hybrid_auth_dependency)])
            async def get_data():
                pass

    """

    def __init__(
        self,
        jwt_auth: JwtAuth,
        hmac_auth: HMACMultiClientAuth,
    ) -> None:
        """
        Initialize hybrid auth with both JWT and HMAC auth methods.

        Note both methods use the Authentication header, so we will never
        attempt to use both at the same time.

        :param jwt_auth: The JWT authentication method to use
        :param hmac_auth: The HMAC authentication method to use
        """
        self._jwt_auth = jwt_auth
        self._hmac_auth = hmac_auth

    async def __call__(
        self,
        request: Request,
        credentials: HTTPAuthorizationCredentials | None,
    ) -> frozenset[Entitlement]:
        """Authenticate using either JWT or HMAC."""
        if credentials and credentials.credentials:
            return await self._jwt_auth(request=request, credentials=credentials)

        return await self._hmac_auth(request=request, credentials=credentials)


def choose_hybrid_auth_strategy(  # noqa: PLR0913
    application_id: str,
    jwt_scope: AuthScope | None,
    jwt_role: AuthRole | None,
    get_client_auth_info: Callable[[UUID], Awaitable[ClientAuthInfo]],
    hmac_client_type: HMACClientType,
    *,
    bypass_auth: bool,
) -> AuthMethod:
    """
    Create a hybrid auth dependency function.

    :param application_id: Azure application ID for JWT validation
    :param jwt_scope: The required JWT scope/role
    :param get_client_auth_info: Function to get HMAC client secret + entitlements
    :param bypass_auth: Whether to bypass auth (for local development)
    :return: FastAPI dependency function
    """
    if bypass_auth:
        return SuccessAuth()

    return HybridAuth(
        jwt_auth=_build_jwt_auth(application_id, jwt_scope, jwt_role),
        hmac_auth=HMACMultiClientAuth(
            get_client_auth_info=get_client_auth_info,
            client_type=hmac_client_type,
        ),
    )
