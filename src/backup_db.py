"""
Backup do banco SQLite do Cobrax.

Uso:
    uv run python -m src.backup_db              # grava em $COBRAX_BACKUP_DIR (padrão /var/backups/cobrax)

No servidor roda todo dia pelo cobrax-backup.timer e também no início de cada
deploy (deploy.sh), antes de qualquer mudança de código ou de schema.

Por que não um simples `cp data/cobrax.db`:
    O banco usa WAL. As escritas recentes ficam em `cobrax.db-wal` até um
    checkpoint, e o webhook mantém uma conexão aberta o tempo todo, então o
    arquivo principal pode estar dias atrasado. A API de backup do SQLite lê o
    arquivo principal + WAL e produz uma cópia consistente, mesmo com os
    serviços rodando.

Cada backup é um único arquivo `cobrax-AAAAMMDD-HHMMSS.db.gz` (modo 600: o
banco tem nomes e telefones de síndicos), verificado com `integrity_check`
antes de ser publicado. Ficam os backups dos últimos KEEP_DAYS dias, e
sempre pelo menos os KEEP_MIN mais recentes.

Restauração (no servidor):
    sudo systemctl stop cobrax-outbox.timer cobrax-hearings.timer cobrax-webhook.service
    sudo -u cobrax bash -c 'cd /opt/cobrax/data \\
        && mv cobrax.db cobrax.db.antes-restore && rm -f cobrax.db-wal cobrax.db-shm \\
        && gunzip -c /var/backups/cobrax/cobrax-AAAAMMDD-HHMMSS.db.gz > cobrax.db'
    sudo systemctl start cobrax-webhook.service cobrax-outbox.timer
    # (cobrax-hearings.timer só se ele já estava ligado)
"""
import datetime
import gzip
import logging
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

SOURCE_DB = Path("data/cobrax.db")
DEFAULT_BACKUP_DIR = Path("/var/backups/cobrax")
KEEP_DAYS = 30
KEEP_MIN = 7

_NAME_RE = re.compile(r"^cobrax-(\d{8}-\d{6})\.db\.gz$")
_TS_FORMAT = "%Y%m%d-%H%M%S"

logger = logging.getLogger(__name__)


class BackupError(Exception):
    """Falha que impede um backup confiável (origem ausente, cópia corrompida)."""


def backup_database(source: Path, dest_dir: Path, now: datetime.datetime) -> Path:
    """
    Copia `source` para `dest_dir` e devolve o caminho do .db.gz gerado.

    A cópia é feita em arquivos temporários e só ganha o nome final (rename
    atômico) depois de verificada: um backup interrompido nunca parece completo.
    """
    if not source.is_file():
        # Conectar num caminho inexistente criaria um banco vazio — e um
        # "backup" vazio é pior que nenhum.
        raise BackupError(f"Banco de origem não encontrado: {source}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / f"cobrax-{now.strftime(_TS_FORMAT)}.db.gz"
    raw_tmp = dest_dir / f".{final.name}.db.tmp"
    gz_tmp = dest_dir / f".{final.name}.tmp"

    old_umask = os.umask(0o077)   # temporários e final nascem com modo 600
    try:
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        dst = sqlite3.connect(raw_tmp)
        try:
            src.backup(dst)
            # A cópia herda o modo WAL; volta para DELETE para que o backup
            # seja um arquivo único, sem -wal/-shm ao lado.
            dst.execute("PRAGMA journal_mode=DELETE")
            result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
            src.close()
        if result != "ok":
            raise BackupError(f"integrity_check da cópia falhou: {result}")

        with open(raw_tmp, "rb") as f_in, gzip.open(gz_tmp, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        os.replace(gz_tmp, final)
    finally:
        os.umask(old_umask)
        raw_tmp.unlink(missing_ok=True)
        gz_tmp.unlink(missing_ok=True)
    return final


def prune_backups(
    dest_dir: Path,
    now: datetime.datetime,
    keep_days: int = KEEP_DAYS,
    keep_min: int = KEEP_MIN,
) -> list[Path]:
    """
    Apaga backups com mais de `keep_days` dias, preservando sempre os
    `keep_min` mais recentes (se o timer parar por semanas, o histórico não
    some inteiro). A data vem do nome do arquivo, não do mtime.
    Só toca em arquivos no formato cobrax-AAAAMMDD-HHMMSS.db.gz.
    """
    backups: list[tuple[datetime.datetime, Path]] = []
    for path in dest_dir.iterdir():
        match = _NAME_RE.match(path.name)
        if match:
            backups.append((datetime.datetime.strptime(match.group(1), _TS_FORMAT), path))
    backups.sort(reverse=True)

    cutoff = now - datetime.timedelta(days=keep_days)
    removed = []
    for taken_at, path in backups[keep_min:]:
        if taken_at < cutoff:
            path.unlink()
            removed.append(path)
    return removed


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    dest_dir = Path(os.getenv("COBRAX_BACKUP_DIR", str(DEFAULT_BACKUP_DIR)))
    now = datetime.datetime.now()
    try:
        path = backup_database(SOURCE_DB, dest_dir, now)
        removed = prune_backups(dest_dir, now)
    except (BackupError, sqlite3.Error, OSError) as e:
        logger.error(f"[Backup] Falhou: {e}")
        sys.exit(1)   # aparece em `systemctl --failed` e interrompe o deploy
    logger.info(
        f"[Backup] {path.name} ({path.stat().st_size / 1024:.0f} KiB); "
        f"{len(removed)} backup(s) antigo(s) removido(s)"
    )


if __name__ == "__main__":
    main()
