"""
Acesso a dados dos avisos de audiência (`hearing_notices`).

Como em outbox.py, as funções NÃO fazem commit: o serviço grava o aviso e a
mensagem do outbox na mesma transação.
"""
import datetime

from sqlalchemy.orm import Session

from src.domain.models import HearingNotice


def get_by_condo_and_date(db: Session, condo_id: int, hearing_date: datetime.date) -> HearingNotice | None:
    return (
        db.query(HearingNotice)
        .filter(HearingNotice.condo_id == condo_id, HearingNotice.hearing_date == hearing_date)
        .one_or_none()
    )


def get(db: Session, notice_id: int) -> HearingNotice | None:
    return db.get(HearingNotice, notice_id)


def add(db: Session, notice: HearingNotice) -> HearingNotice:
    db.add(notice)
    db.flush()
    return notice
