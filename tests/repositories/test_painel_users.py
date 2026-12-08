"""Quem pode entrar no painel (src/repositories/painel_users.py). Dados fictícios."""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.domain.models import Base
from src.repositories import painel_users

NOW = datetime.datetime(2026, 12, 8, 10, 0, 0)


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_cadastro_normaliza_email(db):
    painel_users.upsert(db, email="  Atendente@Exemplo.com.BR ", name="Atendente", now=NOW)
    assert painel_users.get_active(db, "atendente@exemplo.com.br").name == "Atendente"
    assert painel_users.get_active(db, "ATENDENTE@exemplo.com.br") is not None


def test_desativada_nao_entra_e_pode_ser_reativada(db):
    painel_users.upsert(db, email="a@exemplo.com.br", name=None, now=NOW)
    assert painel_users.deactivate(db, "a@exemplo.com.br") is True
    assert painel_users.get_active(db, "a@exemplo.com.br") is None
    painel_users.upsert(db, email="a@exemplo.com.br", name="Nome Novo", now=NOW)
    user = painel_users.get_active(db, "a@exemplo.com.br")
    assert user is not None and user.name == "Nome Novo"


def test_desativar_inexistente(db):
    assert painel_users.deactivate(db, "ninguem@exemplo.com.br") is False


def test_lista_em_ordem(db):
    for e in ["c@exemplo.com.br", "a@exemplo.com.br", "b@exemplo.com.br"]:
        painel_users.upsert(db, email=e, name=None, now=NOW)
    assert [u.email for u in painel_users.list_all(db)] == [
        "a@exemplo.com.br", "b@exemplo.com.br", "c@exemplo.com.br",
    ]
