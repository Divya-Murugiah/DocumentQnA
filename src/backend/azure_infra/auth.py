"""Entra ID sign-in for the Azure backend.

This only kicks in when PLATFORM=azure and AUTH_ENABLED=true. The frontend signs
in with MSAL and sends us an access token. We check the signature (against
Entra's published keys), the audience, issuer and scope, then use the user's
object id (oid) to keep everyone's chat history separate. If sign-in is off,
every request is treated as the same shared "anonymous" user.
"""
from functools import lru_cache
from typing import Optional

from fastapi import HTTPException, Request

from core.config import Settings, settings

ANONYMOUS_USER = "anonymous"


class TokenValidator:
    # Entra can issue v1 or v2 tokens depending on how the app registration is set
    # up, and the audience and issuer look different in each. We accept both forms.

    def __init__(self, config: Settings) -> None:
        import jwt

        self._jwt = jwt
        tenant = config.auth_tenant_id
        self._keys = jwt.PyJWKClient(
            f"https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys", cache_keys=True,
        )
        self.audiences = [config.auth_api_client_id, f"api://{config.auth_api_client_id}"]
        self.issuers = [f"https://login.microsoftonline.com/{tenant}/v2.0",
                        f"https://sts.windows.net/{tenant}/"]
        self.scope = config.api_scope.rsplit("/", 1)[-1]

    def signing_key(self, token: str):
        return self._keys.get_signing_key_from_jwt(token).key

    def user_id(self, token: str) -> str:
        try:
            claims = self._jwt.decode(
                token, self.signing_key(token), algorithms=["RS256"],
                audience=self.audiences, issuer=self.issuers,
            )
        except Exception as error:
            raise HTTPException(status_code=401, detail="Sign-in expired or invalid. Please sign in again.") from error
        if self.scope not in str(claims.get("scp", "")).split():
            raise HTTPException(status_code=403, detail="This sign-in is not allowed to use the API.")
        user = claims.get("oid") or claims.get("sub")
        if not user:
            raise HTTPException(status_code=401, detail="The sign-in token has no user id.")
        return str(user)


@lru_cache(maxsize=1)
def validator() -> TokenValidator:
    return TokenValidator(settings)


def bearer_token(request: Request) -> Optional[str]:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def current_user(request: Request) -> str:
    """FastAPI dependency that gives you the signed-in user's id, or "anonymous" if sign-in is off."""
    if not settings.auth_required:
        return ANONYMOUS_USER
    token = bearer_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Please sign in to use Document QnA.")
    return validator().user_id(token)
