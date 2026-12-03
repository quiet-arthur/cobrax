"""
Aplica as migrações pendentes no banco do Cobrax.

    uv run python -m src.migrate

Chamado pelo deploy.sh depois do `uv sync` (com o backup já feito) e, na
máquina local, uma vez depois de clonar ou de puxar código com migração nova.
Imprime só números de revisão: a saída do deploy é pública no GitHub Actions.
"""
import logging
import sys

from src.repositories.database import engine
from src.repositories.migrations import upgrade_to_head


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    upgrade_to_head(engine)
    return 0


if __name__ == "__main__":
    sys.exit(main())
