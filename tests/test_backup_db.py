"""Testes do backup do SQLite (src/backup_db.py)."""
import datetime
import gzip
import sqlite3
import stat

import pytest

from src.backup_db import BackupError, backup_database, prune_backups

NOW = datetime.datetime(2026, 12, 2, 2, 30, 0)


def _restore(gz_path, tmp_path):
    """Descompacta o backup como seria feito numa restauração real."""
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(gz_path.read_bytes()))
    return sqlite3.connect(restored)


@pytest.fixture
def wal_db(tmp_path):
    """
    Banco em modo WAL com uma conexão que continua aberta (como o webhook em
    produção): as linhas ficam no -wal, não no arquivo principal.
    """
    path = tmp_path / "cobrax.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")   # nada sai do WAL sozinho
    conn.execute("CREATE TABLE outbox_messages (id INTEGER PRIMARY KEY, recipient TEXT)")
    conn.executemany(
        "INSERT INTO outbox_messages (recipient) VALUES (?)",
        [("5567900000001",), ("5567900000002",)],
    )
    conn.commit()
    yield path
    conn.close()


def test_backup_inclui_escritas_que_so_estao_no_wal(wal_db, tmp_path):
    # Premissa: copiar só o arquivo principal (um `cp` ingênuo) perderia os dados
    naive = tmp_path / "naive.db"
    naive.write_bytes(wal_db.read_bytes())
    with pytest.raises(sqlite3.DatabaseError):
        sqlite3.connect(naive).execute("SELECT COUNT(*) FROM outbox_messages").fetchone()

    dest = tmp_path / "backups"
    out = backup_database(wal_db, dest, NOW)

    assert out.name == "cobrax-20261202-023000.db.gz"
    restored = _restore(out, tmp_path)
    assert restored.execute("SELECT COUNT(*) FROM outbox_messages").fetchone()[0] == 2
    # Arquivo único e autossuficiente: não depende de -wal ao lado
    assert restored.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_backup_tem_modo_600_e_nao_deixa_temporarios(wal_db, tmp_path):
    dest = tmp_path / "backups"
    out = backup_database(wal_db, dest, NOW)

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert [p.name for p in dest.iterdir()] == [out.name]


def test_origem_ausente_falha_sem_criar_banco_vazio(tmp_path):
    missing = tmp_path / "nao-existe.db"
    with pytest.raises(BackupError):
        backup_database(missing, tmp_path / "backups", NOW)
    assert not missing.exists()


def _touch_backup(dest, when: datetime.datetime):
    path = dest / f"cobrax-{when:%Y%m%d-%H%M%S}.db.gz"
    path.write_bytes(b"x")
    return path


def test_prune_remove_so_os_antigos(tmp_path):
    recent = [_touch_backup(tmp_path, NOW - datetime.timedelta(days=d)) for d in range(10)]
    old = [_touch_backup(tmp_path, NOW - datetime.timedelta(days=d)) for d in (31, 45)]
    other = tmp_path / "anotacoes.txt"
    other.write_text("não é backup")

    removed = prune_backups(tmp_path, NOW, keep_days=30, keep_min=7)

    assert sorted(removed) == sorted(old)
    assert all(p.exists() for p in recent)
    assert other.exists()


def test_prune_mantem_minimo_mesmo_se_todos_forem_antigos(tmp_path):
    """Se o timer parou por semanas, o histórico não pode sumir inteiro."""
    backups = [_touch_backup(tmp_path, NOW - datetime.timedelta(days=60 + d)) for d in range(9)]

    removed = prune_backups(tmp_path, NOW, keep_days=30, keep_min=7)

    assert sorted(removed) == sorted(backups[7:])   # os 2 mais velhos
    assert all(p.exists() for p in backups[:7])
