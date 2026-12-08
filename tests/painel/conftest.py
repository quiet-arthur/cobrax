"""Fixtures do painel web. Auxiliares e constantes em tests/painel/helpers.py."""
from contextlib import contextmanager
import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.domain.models import Base
from src.painel.app import create_painel_app
from src.repositories import painel_users
from tests.painel.helpers import CONFIG, NOW, USER, Clock, FakeIdentityProvider, FakeSender


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def db(engine):
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def provider():
    return FakeIdentityProvider()


@pytest.fixture()
def sender():
    return FakeSender()


@pytest.fixture()
def clock():
    return Clock(NOW + datetime.timedelta(minutes=10))


@pytest.fixture()
def app(engine, provider, sender, clock):
    @contextmanager
    def sender_factory():
        yield sender

    return create_painel_app(CONFIG, engine, provider=provider, sender_factory=sender_factory, clock=clock)


@pytest.fixture()
def client(app):
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        yield c


@pytest.fixture()
def allowed_user(db):
    painel_users.upsert(db, email=USER, name="Atendente", now=NOW)
    db.commit()
    return USER


