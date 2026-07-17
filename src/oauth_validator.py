#!/usr/bin/env python3
"""
OAuth 2.1 Token Validator for hAIveMind MCP Server

Supports:
- External OAuth provider validation (Auth0, Okta, Google, etc.)
- Internal token validation (simple built-in mode)
- JWT validation with JWKS key rotation
- Resource Indicator (RFC 8707) enforcement
- Scope-based access control

MCP Spec Reference: https://modelcontextprotocol.io/specification/draft/basic/authorization
"""

import time
import logging
import hashlib
import secrets
from typing import Optional, Dict, Any, Tuple
from datetime import datetime, timedelta

import jwt
import httpx

logger = logging.getLogger(__name__)


class OAuthValidator:
    """
    OAuth 2.1 compliant token validator for MCP servers.

    Validates access tokens from external OAuth providers or internal issuance.
    Enforces audience binding (RFC 8707) to prevent token reuse across services.
    """

    def __init__(self, config: dict):
        """
        Initialize OAuth validator with configuration.

        Args:
            config: OAuth configuration dict with structure:
                {
                    "enabled": bool,
                    "issuer": str,  # For internal mode
                    "scopes_supported": list[str],
                    "external_provider": {
                        "enabled": bool,
                        "issuer": str,
                        "jwks_uri": str,
                        "audience": str
                    },
                    "internal": {
                        "secret_key": str,  # For HS256 signing
                        "token_lifetime": int  # seconds
                    }
                }
        """
        self.enabled = config.get('enabled', False)
        self.issuer = config.get('issuer', '')
        self.scopes_supported = config.get('scopes_supported', [])
        self.external = config.get('external_provider', {})
        self.internal = config.get('internal', {})

        # JWKS cache
        self._jwks_cache: Optional[Dict] = None
        self._jwks_cache_time: float = 0
        self._jwks_cache_ttl: int = 3600  # 1 hour

        # Internal token storage (for simple built-in mode)
        self._internal_tokens: Dict[str, Dict] = {}

        logger.info(f"OAuth validator initialized: enabled={self.enabled}, "
                   f"external={self.external.get('enabled', False)}")

    async def validate_token(
        self,
        token: str,
        required_scope: Optional[str] = None,
        resource: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Validate OAuth access token.

        Args:
            token: The Bearer token to validate
            required_scope: Optional scope that must be present
            resource: Expected resource/audience (for RFC 8707 validation)

        Returns:
            {
                "valid": bool,
                "claims": dict,  # JWT claims if valid
                "error": str,    # Error message if invalid
                "scopes": list   # List of granted scopes
            }
        """
        if not self.enabled:
            return {"valid": False, "error": "OAuth not enabled"}

        if not token:
            return {"valid": False, "error": "No token provided"}

        try:
            # Check if using external provider
            if self.external.get('enabled', False):
                return await self._validate_external_token(token, required_scope, resource)
            else:
                return await self._validate_internal_token(token, required_scope, resource)

        except jwt.ExpiredSignatureError:
            logger.warning("Token expired")
            return {"valid": False, "error": "Token expired"}
        except jwt.InvalidAudienceError:
            logger.warning("Invalid token audience")
            return {"valid": False, "error": "Invalid audience - token not intended for this resource"}
        except jwt.InvalidIssuerError:
            logger.warning("Invalid token issuer")
            return {"valid": False, "error": "Invalid issuer"}
        except jwt.InvalidTokenError as e:
            logger.warning(f"Invalid token: {e}")
            return {"valid": False, "error": f"Invalid token: {str(e)}"}
        except Exception as e:
            logger.error(f"Token validation error: {e}")
            return {"valid": False, "error": "Token validation failed"}

    async def _validate_external_token(
        self,
        token: str,
        required_scope: Optional[str],
        resource: Optional[str]
    ) -> Dict[str, Any]:
        """
        Validate token from external OAuth provider (Auth0, Okta, etc.)

        Uses JWKS (JSON Web Key Set) for RS256 signature verification.
        """
        # Decode header to get key ID (kid)
        try:
            unverified_header = jwt.get_unverified_header(token)
            kid = unverified_header.get('kid')
        except jwt.exceptions.DecodeError as e:
            return {"valid": False, "error": f"Malformed token: {e}"}

        # Get JWKS and find the signing key
        jwks = await self._get_jwks()
        if not jwks:
            return {"valid": False, "error": "Failed to fetch JWKS"}

        # Find the key matching the kid
        signing_key = None
        for key in jwks.get('keys', []):
            if key.get('kid') == kid:
                signing_key = jwt.algorithms.RSAAlgorithm.from_jwk(key)
                break

        if not signing_key:
            logger.warning(f"No matching key found for kid: {kid}")
            return {"valid": False, "error": "No matching signing key found"}

        # Validate the token
        audience = resource or self.external.get('audience')
        issuer = self.external.get('issuer')

        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256", "RS384", "RS512"],
            audience=audience,
            issuer=issuer,
            options={
                "verify_aud": bool(audience),
                "verify_iss": bool(issuer),
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True
            }
        )

        # Extract scopes
        scopes = self._extract_scopes(claims)

        # Check required scope
        if required_scope and required_scope not in scopes:
            return {
                "valid": False,
                "error": f"Missing required scope: {required_scope}",
                "scopes": scopes
            }

        logger.info(f"External token validated: sub={claims.get('sub')}, scopes={scopes}")

        return {
            "valid": True,
            "claims": claims,
            "scopes": scopes,
            "provider": "external"
        }

    async def _validate_internal_token(
        self,
        token: str,
        required_scope: Optional[str],
        resource: Optional[str]
    ) -> Dict[str, Any]:
        """
        Validate internally-issued token (simple built-in mode).

        Uses HS256 symmetric signing with configured secret key.
        """
        secret_key = self.internal.get('secret_key')
        if not secret_key:
            # Fall back to checking token storage
            if token in self._internal_tokens:
                token_data = self._internal_tokens[token]
                if token_data.get('exp', 0) > time.time():
                    scopes = token_data.get('scopes', [])
                    if required_scope and required_scope not in scopes:
                        return {"valid": False, "error": f"Missing scope: {required_scope}"}
                    return {
                        "valid": True,
                        "claims": token_data,
                        "scopes": scopes,
                        "provider": "internal"
                    }
                else:
                    del self._internal_tokens[token]
                    return {"valid": False, "error": "Token expired"}
            return {"valid": False, "error": "Invalid token"}

        # Validate JWT with symmetric key
        claims = jwt.decode(
            token,
            secret_key,
            algorithms=["HS256"],
            audience=resource or self.issuer,
            issuer=self.issuer,
            options={
                "verify_aud": bool(resource or self.issuer),
                "verify_iss": True,
                "verify_exp": True
            }
        )

        scopes = self._extract_scopes(claims)

        if required_scope and required_scope not in scopes:
            return {"valid": False, "error": f"Missing scope: {required_scope}"}

        logger.info(f"Internal token validated: sub={claims.get('sub')}, scopes={scopes}")

        return {
            "valid": True,
            "claims": claims,
            "scopes": scopes,
            "provider": "internal"
        }

    def _extract_scopes(self, claims: dict) -> list:
        """Extract scopes from JWT claims (handles various formats)."""
        # Standard OAuth: space-separated string in 'scope' claim
        scope_str = claims.get('scope', '')
        if isinstance(scope_str, str) and scope_str:
            return scope_str.split()

        # Auth0 style: 'permissions' array
        permissions = claims.get('permissions', [])
        if isinstance(permissions, list):
            return permissions

        # Azure AD style: 'roles' array
        roles = claims.get('roles', [])
        if isinstance(roles, list):
            return roles

        # Fallback: 'scopes' array
        scopes = claims.get('scopes', [])
        if isinstance(scopes, list):
            return scopes

        return []

    async def _get_jwks(self) -> Optional[Dict]:
        """Fetch and cache JWKS from external provider."""
        # Return cached if still valid
        if self._jwks_cache and (time.time() - self._jwks_cache_time) < self._jwks_cache_ttl:
            return self._jwks_cache

        jwks_uri = self.external.get('jwks_uri')
        if not jwks_uri:
            logger.error("No JWKS URI configured")
            return None

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(jwks_uri)
                response.raise_for_status()

                self._jwks_cache = response.json()
                self._jwks_cache_time = time.time()

                logger.info(f"JWKS fetched from {jwks_uri}: {len(self._jwks_cache.get('keys', []))} keys")
                return self._jwks_cache

        except httpx.HTTPError as e:
            logger.error(f"Failed to fetch JWKS from {jwks_uri}: {e}")
            return self._jwks_cache  # Return stale cache if available
        except Exception as e:
            logger.error(f"JWKS fetch error: {e}")
            return self._jwks_cache

    def issue_internal_token(
        self,
        subject: str,
        scopes: list,
        client_id: str,
        expires_in: int = None
    ) -> Tuple[str, int]:
        """
        Issue an internal access token (for built-in OAuth server mode).

        Args:
            subject: User or client identifier
            scopes: List of granted scopes
            client_id: OAuth client ID
            expires_in: Token lifetime in seconds

        Returns:
            Tuple of (access_token, expires_in)
        """
        expires_in = expires_in or self.internal.get('token_lifetime', 3600)
        exp = int(time.time()) + expires_in

        secret_key = self.internal.get('secret_key')

        if secret_key:
            # Issue JWT
            claims = {
                "sub": subject,
                "iss": self.issuer,
                "aud": self.issuer,
                "client_id": client_id,
                "scope": " ".join(scopes),
                "iat": int(time.time()),
                "exp": exp,
                "jti": secrets.token_urlsafe(16)
            }
            token = jwt.encode(claims, secret_key, algorithm="HS256")
        else:
            # Issue opaque token (stored in memory)
            token = f"haiv_{secrets.token_urlsafe(32)}"
            self._internal_tokens[token] = {
                "sub": subject,
                "client_id": client_id,
                "scopes": scopes,
                "iat": int(time.time()),
                "exp": exp
            }

        logger.info(f"Internal token issued: sub={subject}, scopes={scopes}, expires_in={expires_in}")
        return token, expires_in

    def revoke_token(self, token: str) -> bool:
        """Revoke an internal token."""
        if token in self._internal_tokens:
            del self._internal_tokens[token]
            logger.info(f"Token revoked: {token[:20]}...")
            return True
        return False

    def get_protected_resource_metadata(self, resource_uri: str) -> Dict[str, Any]:
        """
        Generate Protected Resource Metadata (RFC 9728).

        This is served at /.well-known/oauth-protected-resource
        """
        # Determine authorization server
        if self.external.get('enabled'):
            auth_servers = [self.external.get('issuer')]
        else:
            auth_servers = [self.issuer]

        return {
            "resource": resource_uri,
            "authorization_servers": [s for s in auth_servers if s],
            "scopes_supported": self.scopes_supported,
            "bearer_methods_supported": ["header"],
            "resource_documentation": "https://github.com/lancejames221b/agent-hivemind"
        }


def get_oauth_validator(config: dict) -> OAuthValidator:
    """Factory function to create OAuth validator from config."""
    oauth_config = config.get('security', {}).get('oauth', {})
    return OAuthValidator(oauth_config)
