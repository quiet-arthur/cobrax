"""CLI de usuárias do painel (src/painel/usuarios.py). Dados fictícios."""
from sqlalchemy.orm import sessionmaker

from src.painel import usuarios
from src.repositories import painel_users


def run(engine, *argv) -> int:
    return usuarios.main(list(argv), session_factory=sessionmaker(bind=engine))


def test_adicionar_listar_desativar(engine, db, capsys):
    assert run(engine, "add", "Atendente@Exemplo.com.br", "Maria Exemplo") == 0
    assert painel_users.get_active(db, "atendente@exemplo.com.br").name == "Maria Exemplo"

    assert run(engine, "list") == 0
    out = capsys.readouterr().out
    assert "atendente@exemplo.com.br" in out and "ativa" in out

    assert run(engine, "disable", "atendente@exemplo.com.br") == 0
    db.expire_all()
    assert painel_users.get_active(db, "atendente@exemplo.com.br") is None


def test_desativar_inexistente_sai_com_erro(engine):
    assert run(engine, "disable", "ninguem@exemplo.com.br") == 1


def test_email_invalido(engine):
    assert run(engine, "add", "sem-arroba") == 2
