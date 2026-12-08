"""
Testes das migrações (Alembic) — src/repositories/migrations.py.

Contrato:
  - Banco vazio → `upgrade_to_head` cria o schema inteiro pelas migrações.
  - O schema criado pelas migrações é IGUAL ao dos models. Este é o teste que
    pega "mudei o model e esqueci a migração" no CI.
  - Banco antigo (criado por create_all, sem tabela alembic_version, como o de
    produção em 12/2026) → é carimbado como baseline, sem perder dados.
  - Rodar de novo não faz nada.
  - `ensure_schema_current` falha com mensagem clara se o banco não está na
    última versão (código novo com banco velho não roda em silêncio).

Usa arquivos SQLite temporários (tmp_path): é o mesmo caminho do servidor.
"""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

import src.domain.models  # noqa: F401 — registra as tabelas no metadata
from src.repositories.database import Base
from src.repositories.migrations import (
    BASELINE_REVISION,
    SchemaOutdatedError,
    current_revision,
    ensure_schema_current,
    head_revision,
    upgrade_to_head,
)


@pytest.fixture()
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'cobrax.db'}")
    yield eng
    eng.dispose()


def legacy_db(engine) -> None:
    """Banco como o de produção antes do Alembic: schema da baseline, sem alembic_version."""
    from alembic import command

    from src.repositories.migrations import _config

    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, BASELINE_REVISION)
        conn.execute(text("DROP TABLE alembic_version"))


def schema_diff(engine) -> list:
    with engine.connect() as conn:
        return compare_metadata(MigrationContext.configure(conn), Base.metadata)


def test_banco_vazio_recebe_o_schema_inteiro(engine):
    upgrade_to_head(engine)

    tables = set(inspect(engine).get_table_names())
    assert set(Base.metadata.tables) <= tables
    assert current_revision(engine) == head_revision()


def test_migracoes_e_models_estao_em_sincronia(engine):
    """Se falhar: um model mudou sem migração. Gere com `uv run alembic revision --autogenerate`."""
    upgrade_to_head(engine)
    assert schema_diff(engine) == []


def test_banco_antigo_e_carimbado_sem_perder_dados(engine):
    legacy_db(engine)                                                  # como produção até 02/12/2026
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO outbox_messages (channel, recipient, kind, status, attempts, created_at) "
            "VALUES ('whatsapp', '5567900001000', 'text', 'read', 1, :now)"
        ), {"now": "2026-12-02 08:00:00.000000"})

    upgrade_to_head(engine)

    assert current_revision(engine) == head_revision()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM outbox_messages")).scalar() == 1
    assert schema_diff(engine) == []


def test_rodar_de_novo_nao_faz_nada(engine):
    upgrade_to_head(engine)
    upgrade_to_head(engine)
    assert current_revision(engine) == head_revision()


def test_baseline_e_a_primeira_revisao():
    assert BASELINE_REVISION == "0001"


def test_banco_sem_versao_nao_passa_na_conferencia(engine):
    legacy_db(engine)
    with pytest.raises(SchemaOutdatedError, match="python -m src.migrate"):
        ensure_schema_current(engine)


def test_banco_em_dia_passa_na_conferencia(engine):
    upgrade_to_head(engine)
    ensure_schema_current(engine)                                      # não levanta


def test_banco_atrasado_nao_passa_na_conferencia(engine):
    upgrade_to_head(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = 'revisao_antiga'"))
    with pytest.raises(SchemaOutdatedError):
        ensure_schema_current(engine)


def test_main_recusa_rodar_com_banco_desatualizado(engine, monkeypatch):
    """Código novo + banco sem migração: o timer do outbox sai com erro, sem tocar em nada."""
    from src import main as cobrax_main

    Base.metadata.create_all(engine)
    monkeypatch.setattr(cobrax_main, "engine", engine)
    monkeypatch.setattr("sys.argv", ["src.main", "--send-outbox"])
    with pytest.raises(SystemExit) as exit_info:
        cobrax_main.main()
    assert exit_info.value.code == 1


def test_0002_avisos_existentes_viram_resumo(engine):
    legacy_db(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO hearing_notices (condo_id, condo_name, hearing_date, send_on, status, hearings, "
            "created_at, updated_at) VALUES (1, 'CONDOMINIO TESTE', '2026-12-09', '2026-12-02', 'queued', "
            "'[]', '2026-12-02 08:00:00', '2026-12-02 08:00:00')"
        ))

    upgrade_to_head(engine)

    with engine.connect() as conn:
        assert conn.execute(text("SELECT kind, writeback FROM hearing_notices")).one() == ("resumo", None)


def test_0003_cria_conversas_encerradas_para_quem_ja_escreveu(engine):
    from alembic import command

    from src.repositories.migrations import _config

    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0002")
        for wamid, sender, name, at in [
            ("w1", "5567900000001", "Fulano", "2026-12-01 08:00:00.000000"),
            ("w2", "5567900000001", "Fulano de Tal", "2026-12-02 09:00:00.000000"),
            ("w3", "5567900000002", None, "2026-12-03 10:00:00.000000"),
        ]:
            conn.execute(text(
                "INSERT INTO inbound_messages (wamid, sender, sender_name, kind, text, sent_at, received_at) "
                "VALUES (:w, :s, :n, 'text', 'oi', :at, :at)"
            ), {"w": wamid, "s": sender, "n": name, "at": at})

    upgrade_to_head(engine)

    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT contact, display_name, status, last_inbound_at, read_up_to_at FROM conversations ORDER BY contact"
        )).all()
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("5567900000001", "Fulano de Tal", "closed"),
        ("5567900000002", None, "closed"),
    ]
    assert rows[0][3].startswith("2026-12-02 09:00:00")
    assert rows[0][4] == rows[0][3]          # histórico entra como lido (revisão do #14)
