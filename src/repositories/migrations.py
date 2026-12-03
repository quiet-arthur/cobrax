"""
Migrações do banco (Alembic)
----------------------------
O schema evolui por arquivos versionados em migrations/versions/, aplicados
em ordem. O banco guarda em `alembic_version` qual foi o último aplicado.

Quem chama o quê:
  - deploy.sh → `python -m src.migrate` → upgrade_to_head(): aplica o que falta.
  - src/main.py → ensure_schema_current(): só CONFERE. Código novo com banco
    velho falha na hora, com a instrução, em vez de rodar com o schema errado.
  - Os testes criam o schema com create_all no :memory: (mais rápido); o teste
    tests/repositories/test_migrations.py garante que as migrações geram o
    MESMO schema que os models.

Bancos criados antes do Alembic (create_all, sem `alembic_version`) — como o
de produção até 12/2026 — são carimbados como BASELINE_REVISION: o schema
deles é exatamente o da baseline (conferido em 02/12/2026).

Regra para migrações novas: só ACRESCENTAR (tabela, coluna anulável ou com
default). O rollback do deploy volta o código, não o banco; código antigo
precisa continuar funcionando com colunas a mais.
"""
import logging
import pathlib

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect


logger = logging.getLogger(__name__)

BASELINE_REVISION: str = "0001"
_ALEMBIC_INI = pathlib.Path(__file__).resolve().parents[2] / "alembic.ini"

# Tabela que só existe num banco do Cobrax: indica "banco antigo, sem Alembic"
_LEGACY_MARKER_TABLE: str = "outbox_messages"


class SchemaOutdatedError(RuntimeError):
    """O banco não está na última migração do código."""


def _config() -> Config:
    return Config(str(_ALEMBIC_INI))


def head_revision() -> str:
    return ScriptDirectory.from_config(_config()).get_current_head()


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def upgrade_to_head(engine: Engine) -> str:
    """Aplica as migrações que faltam (carimba a baseline se o banco é anterior ao Alembic)."""
    tables = set(inspect(engine).get_table_names())
    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        if "alembic_version" not in tables and _LEGACY_MARKER_TABLE in tables:
            logger.warning(f"[Migrações] Banco anterior ao Alembic: carimbando como {BASELINE_REVISION}.")
            command.stamp(cfg, BASELINE_REVISION)
        command.upgrade(cfg, "head")
    revision = current_revision(engine)
    logger.info(f"[Migrações] Banco na revisão {revision}.")
    return revision


def ensure_schema_current(engine: Engine) -> None:
    current, head = current_revision(engine), head_revision()
    if current != head:
        raise SchemaOutdatedError(
            f"Banco na revisão {current or 'nenhuma'}, código espera {head}. "
            "Rode: uv run python -m src.migrate"
        )
