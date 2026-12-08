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
    needs_attention: bool = True,
) -> Conversation:
    """
    Registra que o contato escreveu.

    needs_attention=True (texto, mídia, "Falar com o escritório"...): cria a
    conversa ou reabre a encerrada, e ela aparece como não lida. "Em espera"
    continua em espera (o escritório decidiu aguardar).

    needs_attention=False (clique já resolvido automaticamente, reação): só
    atualiza a janela de 24 h; não reabre e não marca como não lida — mas
    também não esconde uma mensagem anterior que ainda não foi lida.

    Uma reentrega antiga do webhook não faz `last_inbound_at` voltar no tempo.
    """
    conv = get_by_contact(db, contact)
    if conv is None:
        conv = Conversation(
            contact=contact,
            display_name=name,
            status=ConversationStatus.OPEN if needs_attention else ConversationStatus.CLOSED,
            last_inbound_at=at,
            read_up_to_at=None if needs_attention else at,
            opened_at=now,
            closed_at=None if needs_attention else now,
            updated_at=now,
        )
        db.add(conv)
        db.flush()
        return conv

    was_unread = conv.last_inbound_at is not None and (
        conv.read_up_to_at is None or conv.last_inbound_at > conv.read_up_to_at
    )
    if name:
        conv.display_name = name
    if conv.last_inbound_at is None or at > conv.last_inbound_at:
        conv.last_inbound_at = at

    if needs_attention:
        if conv.status == ConversationStatus.CLOSED:
            conv.status = ConversationStatus.OPEN
            conv.opened_at = now
            conv.closed_at = None
    elif not was_unread:
        conv.read_up_to_at = conv.last_inbound_at
    conv.updated_at = now
    return conv


def list_by_status(db: Session, status: str) -> list[Conversation]:
    return db.query(Conversation).filter(Conversation.status == status).all()
