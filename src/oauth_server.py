#!/usr/bin/env python3
"""
Simple OAuth 2.1 Authorization Server for hAIveMind MCP

Provides a built-in OAuth server for development and small deployments
without requiring an external OAuth provider (Auth0, Okta, etc.).

Features:
- OAuth 2.1 Authorization Code flow with PKCE (mandatory)
- Client Credentials flow for machine-to-machine auth
- Refresh token rotation
- Basic client registration

WARNING: For production deployments with multiple users, consider using
a dedicated OAuth provider like Auth0, Okta, or Keycloak.

MCP Spec: https://modelcontextprotocol.io/specification/draft/basic/authorization
OAuth 2.1: https://datatracker.ietf.org/doc/html/draft-ietf-oauth-v2-1-07
"""

import time
import secrets
import hashlib
import base64
import logging
from typing import Optional, Dict, Any, Tuple, List
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from urllib.parse import urlencode, parse_qs, urlparse

import jwt
import bcrypt

logger = logging.getLogger(__name__)


@dataclass
class OAuthClient:
    """Registered OAuth client."""
    client_id: str
    client_secret_hash: Optional[str]  # bcrypt hash, None for public clients
    client_name: str
    redirect_uris: List[str]
    allowed_scopes: List[str]
    grant_types: List[str] = field(default_factory=lambda: ["authorization_code", "refresh_token"])
    is_confidential: bool = True  # False for public clients (mobile, SPA)
    created_at: float = field(default_factory=time.time)


@dataclass
class AuthorizationCode:
    """Temporary authorization code."""
    code: str
    client_id: str
    user_id: str
    redirect_uri: str
    scopes: List[str]
    code_challenge: str
    code_challenge_method: str
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 600)  # 10 min


@dataclass
class RefreshToken:
    """Refresh token for obtaining new access tokens."""
    token: str
    client_id: str
    user_id: str
    scopes: List[str]
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 86400 * 30)  # 30 days


class SimpleOAuthServer:
    """
    Simple OAuth 2.1 Authorization Server.

    Implements core OAuth flows for MCP authentication:
    - Authorization Code + PKCE (required by MCP spec)
    - Client Credentials (for service accounts)
    - Refresh Token rotation

    Storage is in-memory by default. Override for persistence.
    """

    def __init__(self, config: dict):
        """
        Initialize OAuth server.

        Args:
            config: OAuth configuration with structure:
                {
                    "issuer": str,
                    "scopes_supported": list[str],
                    "access_token_lifetime": int,  # seconds
                    "refresh_token_lifetime": int,  # seconds
                    "secret_key": str,  # For JWT signing
                    "clients": {
                        "registered_clients": [
                            {
                                "client_id": str,
                                "client_secret": str,  # plaintext, will be hashed
                                "client_name": str,
                                "redirect_uris": list[str],
                                "allowed_scopes": list[str]
                            }
                        ]
                    }
                }
        """
        self.issuer = config.get('issuer', 'https://haivemind.local')
        self.scopes_supported = config.get('scopes_supported', [])
        self.access_token_lifetime = config.get('access_token_lifetime', 3600)  # 1 hour
        self.refresh_token_lifetime = config.get('refresh_token_lifetime', 86400 * 30)  # 30 days
        self.secret_key = config.get('internal', {}).get('secret_key') or secrets.token_urlsafe(32)

        # In-memory storage (override for persistence)
        self.clients: Dict[str, OAuthClient] = {}
        self.auth_codes: Dict[str, AuthorizationCode] = {}
        self.refresh_tokens: Dict[str, RefreshToken] = {}

        # Load pre-registered clients
        self._load_clients(config.get('clients', {}))

        logger.info(f"OAuth server initialized: issuer={self.issuer}, "
                   f"clients={len(self.clients)}")

    def _load_clients(self, clients_config: dict):
        """Load pre-registered clients from config."""
        for client_data in clients_config.get('registered_clients', []):
            client_id = client_data.get('client_id')
            if not client_id:
                continue

            # Hash the secret if provided
            secret_hash = None
            if client_data.get('client_secret'):
                secret_hash = bcrypt.hashpw(
                    client_data['client_secret'].encode(),
                    bcrypt.gensalt(12)
                ).decode()

            client = OAuthClient(
                client_id=client_id,
                client_secret_hash=secret_hash,
                client_name=client_data.get('client_name', client_id),
                redirect_uris=client_data.get('redirect_uris', []),
                allowed_scopes=client_data.get('allowed_scopes', self.scopes_supported),
                grant_types=client_data.get('grant_types', ['authorization_code', 'refresh_token']),
                is_confidential=bool(secret_hash)
            )
            self.clients[client_id] = client
            logger.info(f"Loaded OAuth client: {client_id}")

    def register_client(
        self,
        client_id: str,
        client_secret: Optional[str],
        client_name: str,
        redirect_uris: List[str],
        allowed_scopes: Optional[List[str]] = None
    ) -> OAuthClient:
        """Register a new OAuth client."""
        secret_hash = None
        if client_secret:
            secret_hash = bcrypt.hashpw(
                client_secret.encode(),
                bcrypt.gensalt(12)
            ).decode()

        client = OAuthClient(
            client_id=client_id,
            client_secret_hash=secret_hash,
            client_name=client_name,
            redirect_uris=redirect_uris,
            allowed_scopes=allowed_scopes or self.scopes_supported,
            is_confidential=bool(secret_hash)
        )
        self.clients[client_id] = client
        logger.info(f"Registered OAuth client: {client_id}")
        return client

    def validate_client(self, client_id: str, client_secret: Optional[str] = None) -> Tuple[bool, Optional[OAuthClient]]:
        """Validate client credentials."""
        client = self.clients.get(client_id)
        if not client:
            return False, None

        # Public clients don't need secret validation
        if not client.is_confidential:
            return True, client

        # Confidential clients require secret
        if not client_secret or not client.client_secret_hash:
            return False, None

        if bcrypt.checkpw(client_secret.encode(), client.client_secret_hash.encode()):
            return True, client

        return False, None

    def create_authorization_code(
        self,
        client_id: str,
        user_id: str,
        redirect_uri: str,
        scopes: List[str],
        code_challenge: str,
        code_challenge_method: str = "S256"
    ) -> Optional[str]:
        """
        Create an authorization code for the Authorization Code flow.

        Args:
            client_id: The registered client ID
            user_id: The authenticated user ID
            redirect_uri: Must match registered redirect URI
            scopes: Requested scopes (validated against client's allowed scopes)
            code_challenge: PKCE code challenge (required)
            code_challenge_method: Must be "S256" (plain not allowed in OAuth 2.1)

        Returns:
            Authorization code or None if validation fails
        """
        client = self.clients.get(client_id)
        if not client:
            logger.warning(f"Unknown client: {client_id}")
            return None

        # Validate redirect URI
        if not self._validate_redirect_uri(redirect_uri, client.redirect_uris):
            logger.warning(f"Invalid redirect URI: {redirect_uri}")
            return None

        # Validate scopes
        valid_scopes = [s for s in scopes if s in client.allowed_scopes]
        if not valid_scopes:
            logger.warning(f"No valid scopes: {scopes}")
            return None

        # PKCE is mandatory in OAuth 2.1
        if code_challenge_method != "S256":
            logger.warning(f"Invalid code_challenge_method: {code_challenge_method}")
            return None

        # Generate code
        code = secrets.token_urlsafe(32)

        auth_code = AuthorizationCode(
            code=code,
            client_id=client_id,
            user_id=user_id,
            redirect_uri=redirect_uri,
            scopes=valid_scopes,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method
        )
        self.auth_codes[code] = auth_code

        logger.info(f"Created auth code for client={client_id}, user={user_id}, scopes={valid_scopes}")
        return code

    def exchange_code_for_tokens(
        self,
        code: str,
        client_id: str,
        client_secret: Optional[str],
        redirect_uri: str,
        code_verifier: str
    ) -> Optional[Dict[str, Any]]:
        """
        Exchange authorization code for access and refresh tokens.

        Args:
            code: The authorization code
            client_id: Must match the code's client
            client_secret: Required for confidential clients
            redirect_uri: Must match the original authorization request
            code_verifier: PKCE code verifier (required)

        Returns:
            Token response dict or None if validation fails
        """
        auth_code = self.auth_codes.get(code)
        if not auth_code:
            logger.warning(f"Unknown authorization code")
            return None

        # Check expiration
        if time.time() > auth_code.expires_at:
            del self.auth_codes[code]
            logger.warning(f"Authorization code expired")
            return None

        # Validate client
        if auth_code.client_id != client_id:
            logger.warning(f"Client ID mismatch")
            return None

        # Validate client credentials for confidential clients
        valid, client = self.validate_client(client_id, client_secret)
        if not valid:
            logger.warning(f"Invalid client credentials")
            return None

        # Validate redirect URI
        if auth_code.redirect_uri != redirect_uri:
            logger.warning(f"Redirect URI mismatch")
            return None

        # Verify PKCE code_verifier
        if not self._verify_pkce(code_verifier, auth_code.code_challenge, auth_code.code_challenge_method):
            logger.warning(f"PKCE verification failed")
            return None

        # Delete used code (one-time use)
        del self.auth_codes[code]

        # Generate tokens
        access_token = self._generate_access_token(
            subject=auth_code.user_id,
            client_id=client_id,
            scopes=auth_code.scopes
        )

        refresh_token = self._generate_refresh_token(
            user_id=auth_code.user_id,
            client_id=client_id,
            scopes=auth_code.scopes
        )

        logger.info(f"Tokens issued for client={client_id}, user={auth_code.user_id}")

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": self.access_token_lifetime,
            "refresh_token": refresh_token,
            "scope": " ".join(auth_code.scopes)
        }

    def refresh_access_token(
        self,
        refresh_token: str,
        client_id: str,
        client_secret: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """
        Refresh an access token using a refresh token.

        Implements refresh token rotation (OAuth 2.1 requirement for public clients).
        """
        token_data = self.refresh_tokens.get(refresh_token)
        if not token_data:
            logger.warning(f"Unknown refresh token")
            return None

        # Check expiration
        if time.time() > token_data.expires_at:
            del self.refresh_tokens[refresh_token]
            logger.warning(f"Refresh token expired")
            return None

        # Validate client
        if token_data.client_id != client_id:
            logger.warning(f"Client ID mismatch for refresh")
            return None

        valid, client = self.validate_client(client_id, client_secret)
        if not valid:
            logger.warning(f"Invalid client credentials for refresh")
            return None

        # Rotate refresh token (delete old, issue new)
        del self.refresh_tokens[refresh_token]

        # Generate new tokens
        access_token = self._generate_access_token(
            subject=token_data.user_id,
            client_id=client_id,
            scopes=token_data.scopes
        )

        new_refresh_token = self._generate_refresh_token(
            user_id=token_data.user_id,
            client_id=client_id,
            scopes=token_data.scopes
        )

        logger.info(f"Tokens refreshed for client={client_id}, user={token_data.user_id}")

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": self.access_token_lifetime,
            "refresh_token": new_refresh_token,
            "scope": " ".join(token_data.scopes)
        }

    def client_credentials_grant(
        self,
        client_id: str,
        client_secret: str,
        scopes: Optional[List[str]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Client Credentials grant for machine-to-machine authentication.

        No refresh token is issued (client can request new token with credentials).
        """
        valid, client = self.validate_client(client_id, client_secret)
        if not valid or not client:
            logger.warning(f"Invalid client credentials for client_credentials grant")
            return None

        if "client_credentials" not in client.grant_types:
            logger.warning(f"Client {client_id} not authorized for client_credentials grant")
            return None

        # Validate scopes
        requested_scopes = scopes or client.allowed_scopes
        valid_scopes = [s for s in requested_scopes if s in client.allowed_scopes]

        access_token = self._generate_access_token(
            subject=client_id,  # Client is the subject
            client_id=client_id,
            scopes=valid_scopes
        )

        logger.info(f"Client credentials token issued for {client_id}")

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": self.access_token_lifetime,
            "scope": " ".join(valid_scopes)
        }

    def _generate_access_token(
        self,
        subject: str,
        client_id: str,
        scopes: List[str]
    ) -> str:
        """Generate a JWT access token."""
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "sub": subject,
            "aud": self.issuer,
            "client_id": client_id,
            "scope": " ".join(scopes),
            "iat": now,
            "exp": now + self.access_token_lifetime,
            "jti": secrets.token_urlsafe(16)
        }
        return jwt.encode(claims, self.secret_key, algorithm="HS256")

    def _generate_refresh_token(
        self,
        user_id: str,
        client_id: str,
        scopes: List[str]
    ) -> str:
        """Generate and store a refresh token."""
        token = secrets.token_urlsafe(32)

        self.refresh_tokens[token] = RefreshToken(
            token=token,
            client_id=client_id,
            user_id=user_id,
            scopes=scopes,
            expires_at=time.time() + self.refresh_token_lifetime
        )

        return token

    def _verify_pkce(self, code_verifier: str, code_challenge: str, method: str) -> bool:
        """Verify PKCE code_verifier against code_challenge."""
        if method != "S256":
            return False

        # S256: BASE64URL(SHA256(code_verifier)) == code_challenge
        verifier_hash = hashlib.sha256(code_verifier.encode()).digest()
        computed_challenge = base64.urlsafe_b64encode(verifier_hash).rstrip(b'=').decode()

        return computed_challenge == code_challenge

    def _validate_redirect_uri(self, uri: str, allowed_uris: List[str]) -> bool:
        """Validate redirect URI against allowed patterns."""
        parsed = urlparse(uri)

        for allowed in allowed_uris:
            # Exact match
            if uri == allowed:
                return True

            # Wildcard localhost ports: http://localhost:*
            if allowed.endswith(":*"):
                base = allowed[:-1]  # Remove *
                if uri.startswith(base):
                    return True

            # Pattern matching (simple)
            if "*" in allowed:
                pattern = allowed.replace("*", "")
                if uri.startswith(pattern) or uri.endswith(pattern):
                    return True

        return False

    def get_authorization_server_metadata(self) -> Dict[str, Any]:
        """
        Generate Authorization Server Metadata (RFC 8414).

        Served at /.well-known/oauth-authorization-server
        """
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth/authorize",
            "token_endpoint": f"{self.issuer}/oauth/token",
            "token_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post"
            ],
            "grant_types_supported": [
                "authorization_code",
                "refresh_token",
                "client_credentials"
            ],
            "response_types_supported": ["code"],
            "scopes_supported": self.scopes_supported,
            "code_challenge_methods_supported": ["S256"],
            "service_documentation": "https://github.com/lancejames221b/agent-hivemind"
        }

    def cleanup_expired(self):
        """Remove expired codes and tokens."""
        now = time.time()

        # Clean auth codes
        expired_codes = [k for k, v in self.auth_codes.items() if v.expires_at < now]
        for code in expired_codes:
            del self.auth_codes[code]

        # Clean refresh tokens
        expired_tokens = [k for k, v in self.refresh_tokens.items() if v.expires_at < now]
        for token in expired_tokens:
            del self.refresh_tokens[token]

        if expired_codes or expired_tokens:
            logger.info(f"Cleaned up {len(expired_codes)} expired codes, {len(expired_tokens)} expired tokens")


def get_oauth_server(config: dict) -> SimpleOAuthServer:
    """Factory function to create OAuth server from config."""
    oauth_config = config.get('security', {}).get('oauth', {})
    return SimpleOAuthServer(oauth_config)
