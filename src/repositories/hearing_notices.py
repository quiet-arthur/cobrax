"""
Acesso a dados dos avisos de audiência (`hearing_notices`).

Como em outbox.py, as funções NÃO fazem commit: o serviço grava o aviso e a
mensagem do outbox na mesma transação.
"""
import datetime

from sqlalchemy.orm import Session

from src.domain.models import HearingNotice, HearingNoticeKind


def list_by_condo_and_date(
    db: Session, condo_id: int, hearing_date: datetime.date, *, kind: str = HearingNoticeKind.SUMMARY
) -> list[HearingNotice]:
    """Avisos já gravados do condomínio para a data e tipo (pode haver mais de um: etapas em dias diferentes)."""
    return (
        db.query(HearingNotice)
        .filter(
            HearingNotice.condo_id == condo_id,
            HearingNotice.hearing_date == hearing_date,
            HearingNotice.kind == kind,
        )
        .order_by(HearingNotice.id)
        .all()
    )


def get(db: Session, notice_id: int) -> HearingNotice | None:
    return db.get(HearingNotice, notice_id)


def add(db: Session, notice: HearingNotice) -> HearingNotice:
    db.add(notice)
    db.flush()
    return notice


def latest_for_recipient(db: Session, recipient: str) -> HearingNotice | None:
    """Último aviso enviado a este número (contexto do contato no painel)."""
    return (
        db.query(HearingNotice)
        .filter(HearingNotice.recipient == recipient)
        .order_by(HearingNotice.created_at.desc(), HearingNotice.id.desc())
        .first()
    )
