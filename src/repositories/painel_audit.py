"""Trilha de auditoria do painel. Nunca gravar aqui o texto das mensagens. Sem commit."""
import datetime

from sqlalchemy.orm import Session

from src.domain.models import PainelAudit


def record(
    db: Session,
    *,
    user_email: str,
    action: str,
    now: datetime.datetime,
    conversation_id: int | None = None,
    detail: str | None = None,
) -> PainelAudit:
    entry = PainelAudit(
        user_email=user_email,
        action=action,
        conversation_id=conversation_id,
        detail=detail,
        created_at=now,
    )
    db.add(entry)
    return entry
