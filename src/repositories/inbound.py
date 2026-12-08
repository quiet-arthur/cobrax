"""
Acesso a dados das mensagens recebidas (webhook da Cloud API).

Como em `outbox.py`, nenhuma função faz commit: quem chama controla a
transação.
"""
import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.domain.models import InboundMessage


def exists(db: Session, wamid: str) -> bool:
    """True se a mensagem já foi registrada (reentrega do webhook)."""
    return (
        db.query(InboundMessage.id).filter(InboundMessage.wamid == wamid).first()
        is not None
    )


def add(db: Session, message: InboundMessage) -> InboundMessage:
    db.add(message)
    db.flush()
    return message


def last_inbound_at(db: Session, sender: str) -> datetime.datetime | None:
    """
    Momento da última mensagem do contato. Texto livre só é aceito pela Meta
    até 24h depois disso; fora da janela, só template.
    """
    return (
        db.query(func.max(InboundMessage.sent_at))
        .filter(InboundMessage.sender == sender)
        .scalar()
    )


def list_by_sender(db: Session, sender: str) -> list[InboundMessage]:
    """Mensagens do contato, da mais antiga para a mais nova."""
    return (
        db.query(InboundMessage)
        .filter(InboundMessage.sender == sender)
        .order_by(InboundMessage.sent_at, InboundMessage.id)
        .all()
    )


def last_by_senders(db: Session, senders: list[str]) -> dict[str, InboundMessage]:
    """Última mensagem de cada contato, numa consulta só (lista do painel)."""
    if not senders:
        return {}
    ranked = (
        select(
            InboundMessage.id,
            func.row_number().over(
                partition_by=InboundMessage.sender,
                order_by=(InboundMessage.sent_at.desc(), InboundMessage.id.desc()),
            ).label("rn"),
        )
        .where(InboundMessage.sender.in_(senders))
        .subquery()
    )
    rows = (
        db.query(InboundMessage)
        .join(ranked, ranked.c.id == InboundMessage.id)
        .filter(ranked.c.rn == 1)
        .all()
    )
    return {m.sender: m for m in rows}
