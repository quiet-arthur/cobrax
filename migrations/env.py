"""
Ambiente do Alembic: diz ONDE está o banco e QUAIS tabelas o código espera.

- Banco: a conexão passada pelo código (src/repositories/migrations.py) ou,
  na linha de comando, `-x db_url=...`; sem nada, o DB_URL do app.
- Tabelas esperadas: Base.metadata, com todos os models registrados.
- render_as_batch: o SQLite não altera colunas com ALTER TABLE; o Alembic
  recria a tabela por baixo (copia os dados) quando precisa.
"""
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

import src.domain.models  # noqa: F401 — registra as tabelas no metadata
from src.repositories.database import DB_URL, Base


config = context.config

# Pela linha de comando, configura o log do alembic.ini. Chamado pelo código,
# não mexe no logging de quem chamou.
if config.config_file_name is not None and config.attributes.get("connection") is None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _db_url() -> str:
    return context.get_x_argument(as_dictionary=True).get("db_url") or DB_URL


def _configure_and_run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Gera o SQL sem conectar (alembic upgrade --sql)."""
    context.configure(
        url=_db_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _configure_and_run(connection)
        return
    engine = create_engine(_db_url())
    try:
        with engine.begin() as conn:
            _configure_and_run(conn)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
