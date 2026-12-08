"""
Login do painel: Google (OpenID Connect) + regra de autorização do escritório.

A integração com o Google fica atrás de `IdentityProvider` (a fake dos testes
implementa a mesma interface). A DECISÃO de quem entra fica em `authorize`,
sem HTTP, e exige as três coisas:
  1. e-mail verificado pelo Google;
  2. conta do Google Workspace do escritório: claim `hd` == domínio permitido
     (o final do e-mail sozinho não basta — `hd` só existe em conta Workspace)
     e o e-mail termina com @domínio;
  3. e-mail cadastrado e ativo em painel_users.
"""
import logging
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.responses import Response

from src.domain.models import PainelUser
from src.repositories import painel_users


logger = logging.getLogger(__name__)

GOOGLE_DISCOVERY_URL = "https://accounts.google.com/.well-known/openid-configuration"


@dataclass
class Identity:
    email: str
    email_verified: bool
    hosted_domain: str | None          # claim "hd" do ID token (só contas Workspace)
    name: str | None = None


class IdentityError(Exception):
    """Falha no retorno do provedor (state inválido, código expirado, token inválido...)."""


class AccessDenied(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason            # "email_nao_verificado" | "dominio" | "nao_cadastrada"


class IdentityProvider(Protocol):
    async def login_redirect(self, request: Request, redirect_uri: str) -> Response: ...
    async def fetch_identity(self, request: Request) -> Identity: ...


def authorize(db: Session, identity: Identity, allowed_domain: str) -> PainelUser:
    """Decide se a identidade entra no painel. Levanta AccessDenied com o motivo."""
    email = (identity.email or "").strip().lower()
    domain = allowed_domain.strip().lower()
    if not identity.email_verified:
        raise AccessDenied("email_nao_verificado")
    if (identity.hosted_domain or "").lower() != domain or not email.endswith("@" + domain):
        raise AccessDenied("dominio")
    user = painel_users.get_active(db, email)
    if user is None:
        raise AccessDenied("nao_cadastrada")
    return user


class GoogleIdentityProvider:
    """
    OpenID Connect com o Google via Authlib: state e nonce na sessão, troca do
    código por token direto com o Google (HTTPS) e validação do ID token
    (assinatura, iss, aud, exp, nonce) pela própria Authlib.
    """

    def __init__(self, client_id: str, client_secret: str, allowed_domain: str):
        from authlib.integrations.starlette_client import OAuth

        self._domain = allowed_domain
        self._oauth = OAuth()
        self._oauth.register(
            name="google",
            client_id=client_id,
            client_secret=client_secret,
            server_metadata_url=GOOGLE_DISCOVERY_URL,
            client_kwargs={"scope": "openid email profile"},
        )

    async def login_redirect(self, request: Request, redirect_uri: str) -> Response:
        # hd= só filtra a tela de escolha de conta do Google; quem decide é authorize()
        return await self._oauth.google.authorize_redirect(
            request, redirect_uri, hd=self._domain, prompt="select_account"
        )

    async def fetch_identity(self, request: Request) -> Identity:
        from authlib.integrations.base_client.errors import OAuthError

        try:
            token = await self._oauth.google.authorize_access_token(request)
        except OAuthError as exc:
            raise IdentityError(f"OAuth: {exc.error}") from exc
        claims = token.get("userinfo") or {}
        if not claims.get("email"):
            raise IdentityError("ID token sem e-mail")
        return Identity(
            email=claims["email"],
            email_verified=bool(claims.get("email_verified")),
            hosted_domain=claims.get("hd"),
            name=claims.get("name"),
        )
