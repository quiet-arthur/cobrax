"""
Quem pode entrar no painel (além de ter conta Google do escritório).

No servidor, tudo como o usuário cobrax (o `cd` fica DENTRO do sudo: /opt/cobrax
só abre para o cobrax, e o banco é aberto pelo caminho relativo data/cobrax.db):
    sudo -u cobrax bash -c 'cd /opt/cobrax && .venv/bin/python -m src.painel.usuarios add nome@laeltonrenato.com.br "Nome"'
    sudo -u cobrax bash -c 'cd /opt/cobrax && .venv/bin/python -m src.painel.usuarios list'
    sudo -u cobrax bash -c 'cd /opt/cobrax && .venv/bin/python -m src.painel.usuarios disable nome@laeltonrenato.com.br'

Desativar corta o acesso na próxima requisição (a sessão é reconferida sempre).
"""
import argparse
import datetime
import sys

from src.repositories import painel_users


def main(argv: list[str] | None = None, session_factory=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.painel.usuarios",
                                     description="Usuárias do painel de atendimento")
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="cadastrar ou reativar")
    add.add_argument("email")
    add.add_argument("nome", nargs="?")
    sub.add_parser("list", help="listar")
    dis = sub.add_parser("disable", help="desativar")
    dis.add_argument("email")
    args = parser.parse_args(argv)

    if session_factory is None:
        from src.repositories.database import SessionLocal
        session_factory = SessionLocal

    with session_factory() as db:
        if args.cmd == "add":
            email = args.email.strip().lower()
            if "@" not in email or email.startswith("@") or email.endswith("@"):
                print(f"E-mail inválido: {args.email}", file=sys.stderr)
                return 2
            user = painel_users.upsert(db, email=email, name=args.nome, now=datetime.datetime.now())
            db.commit()
            print(f"OK: {user.email} ativa.")
            return 0
        if args.cmd == "list":
            for u in painel_users.list_all(db):
                print(f"{u.email:40} {'ativa' if u.active else 'desativada':10} {u.name or ''}")
            return 0
        if args.cmd == "disable":
            if not painel_users.deactivate(db, args.email):
                print(f"Não encontrada: {args.email}", file=sys.stderr)
                return 1
            db.commit()
            print(f"OK: {args.email.strip().lower()} desativada.")
            return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
