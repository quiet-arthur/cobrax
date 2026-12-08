"""Quem pode entrar no painel. E-mails sempre em minúsculas. Sem commit."""
import datetime

from sqlalchemy.orm import Session

from src.domain.models import PainelUser


def get_active(db: Session, email: str) -> PainelUser | None:
    return (
        db.query(PainelUser)
        .filter(PainelUser.email == email.strip().lower(), PainelUser.active.is_(True))
        .one_or_none()
    )


def list_all(db: Session) -> list[PainelUser]:
    return db.query(PainelUser).order_by(PainelUser.email).all()


def upsert(db: Session, *, email: str, name: str | None, now: datetime.datetime) -> PainelUser:
    """Cadastra ou reativa (e atualiza o nome)."""
    email = email.strip().lower()
    user = db.query(PainelUser).filter(PainelUser.email == email).one_or_none()
    if user is None:
        user = PainelUser(email=email, name=name, active=True, created_at=now)
        db.add(user)
    else:
        user.active = True
        if name:
            user.name = name
    db.flush()
    return user


def deactivate(db: Session, email: str) -> bool:
    user = db.query(PainelUser).filter(PainelUser.email == email.strip().lower()).one_or_none()
    if user is None:
        return False
    user.active = False
    return True
