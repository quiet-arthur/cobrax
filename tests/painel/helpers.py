"""
Auxiliares dos testes do painel web (src/painel).

- Banco SQLite em memória com StaticPool: o TestClient atende em outra thread.
- FakeIdentityProvider no lugar do Google: o teste escolhe quem "fez login".
- FakeSender no lugar da Cloud API: registra os send_now pedidos pelo painel.
- base_url https: o cookie de sessão é Secure (__Host-) e não iria em http.

Dados fictícios (repositório público).
"""
import datetime
from contextlib import contextmanager

import pytest
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.domain.models import Base, InboundMessage
from src.painel.app import create_painel_app
from src.painel.auth import Identity, IdentityError
from src.painel.config import PainelConfig
from src.repositories import conversations as conversations_repo
from src.repositories import painel_users


NOW = datetime.datetime(2026, 12, 8, 10, 0, 0)
DOMAIN = "exemplo.com.br"
USER = f"atendente@{DOMAIN}"
CONTACT = "5567900000001"

CONFIG = PainelConfig(
    google_client_id="cliente-teste",
    google_client_secret="segredo-teste",
    session_secret="s" * 48,
    base_url="https://painel.exemplo.com.br",
    allowed_domain=DOMAIN,
)


class FakeIdentityProvider:
    def __init__(self):
        self.identity: Identity | None = Identity(email=USER, email_verified=True, hosted_domain=DOMAIN, name="Atendente")
        self.error: str | None = None

    async def login_redirect(self, request, redirect_uri: str):
        return RedirectResponse(f"/auth/callback?code=fake&state=fake", status_code=302)

    async def fetch_identity(self, request) -> Identity:
        if self.error:
            raise IdentityError(self.error)
        return self.identity


class FakeSender:
    def __init__(self):
        self.sent: list[int] = []

    def send_now(self, db, msg_id, *, now=None):
        self.sent.append(msg_id)
        return True


class Clock:
    def __init__(self, now: datetime.datetime):
        self.now = now

    def __call__(self) -> datetime.datetime:
        return self.now


def login(client: TestClient) -> None:
    r = client.get("/auth/google")
    assert r.status_code == 302
    r = client.get(r.headers["location"])
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/"


def csrf_token(client: TestClient) -> str:
    """O token CSRF vai em <meta name="csrf-token"> em toda página autenticada."""
    import re
    html = client.get("/conversas").text
    match = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert match, "página sem meta csrf-token"
    return match.group(1)


def incoming(db, *, sender: str = CONTACT, text: str = "Bom dia", at: datetime.datetime = NOW,
             name: str | None = "Fulano de Tal", wamid: str | None = None) -> int:
    db.add(InboundMessage(wamid=wamid or f"wamid.{sender}.{at.isoformat()}", sender=sender, sender_name=name,
                          kind="text", text=text, sent_at=at, received_at=at))
    conv = conversations_repo.touch_inbound(db, contact=sender, name=name, at=at, now=at)
    db.commit()
    return conv.id
