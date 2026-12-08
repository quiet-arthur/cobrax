"""Consultas de mensagens recebidas por contato (src/repositories/inbound.py). Dados fictícios."""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.domain.models import Base, InboundMessage
from src.repositories import inbound as inbound_repo

NOW = datetime.datetime(2026, 12, 8, 10, 0, 0)
A, B = "5567900000001", "5567900000002"


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def add(db, sender, minutes, wamid):
    at = NOW + datetime.timedelta(minutes=minutes)
    db.add(InboundMessage(wamid=wamid, sender=sender, kind="text", text=wamid, sent_at=at, received_at=at))
    db.flush()


def test_lista_e_ultima_por_remetente(db):
    add(db, A, 0, "a1")
    add(db, A, 2, "a2")
    add(db, B, 1, "b1")
    assert [m.wamid for m in inbound_repo.list_by_sender(db, A)] == ["a1", "a2"]
    last = inbound_repo.last_by_senders(db, [A, B, "5500000000000"])
    assert {k: v.wamid for k, v in last.items()} == {A: "a2", B: "b1"}
    assert inbound_repo.last_by_senders(db, []) == {}
