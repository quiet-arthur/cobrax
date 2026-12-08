"""
Acesso a dados das conversas do painel de atendimento.

Como nos outros repositórios, nenhuma função faz commit: quem chama controla
a transação (o webhook grava a mensagem e atualiza a conversa juntos).
"""
import datetime

from sqlalchemy.orm import Session

from src.domain.models import Conversation, ConversationStatus


def get(db: Session, conversation_id: int) -> Conversation | None:
    return db.get(Conversation, conversation_id)


def get_by_contact(db: Session, contact: str) -> Conversation | None:
    return db.query(Conversation).filter(Conversation.contact == contact).one_or_none()


def touch_inbound(
    db: Session,
    *,
    contact: str,
    name: str | None,
    at: datetime.datetime,
    now: datetime.datetime,
) -> Conversation:
    """
    Registra que o contato escreveu: cria a conversa ou reabre a encerrada.

    "Em espera" continua em espera (o escritório decidiu aguardar); a mensagem
    nova só aparece como não lida. Uma reentrega antiga do webhook não faz
    `last_inbound_at` voltar no tempo.
    """
    conv = get_by_contact(db, contact)
    if conv is None:
        conv = Conversation(
            contact=contact,
            display_name=name,
            status=ConversationStatus.OPEN,
            last_inbound_at=at,
            opened_at=at,
            updated_at=now,
        )
        db.add(conv)
        db.flush()
        return conv

    if name:
        conv.display_name = name
    if conv.last_inbound_at is None or at > conv.last_inbound_at:
        conv.last_inbound_at = at
    if conv.status == ConversationStatus.CLOSED:
        conv.status = ConversationStatus.OPEN
        conv.opened_at = at
        conv.closed_at = None
    conv.updated_at = now
    return conv


def list_by_status(db: Session, status: str) -> list[Conversation]:
    return db.query(Conversation).filter(Conversation.status == status).all()
