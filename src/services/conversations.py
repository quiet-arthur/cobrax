"""
Conversas do painel de atendimento
----------------------------------
Regras de negócio do painel (a camada web só chama estas funções):

  - Janela de atendimento da Meta: texto livre só até SERVICE_WINDOW depois da
    última mensagem DO CONTATO. Fora dela a Meta recusa (erro 131047); aqui a
    resposta é recusada antes, sem ir para o outbox — inclusive nos últimos
    REPLY_SAFETY_MARGIN, para dar tempo às retentativas.
  - Toda resposta vai pelo outbox (retentativa, status de entrega, trilha) com
    `sent_by` e uma linha em painel_audit — sem o texto, que já está no outbox.
  - As mensagens continuam em inbound_messages / outbox_messages, ligadas pelo
    número do contato; a conversa guarda só o estado de atendimento.

Nenhuma função faz commit: quem chama controla a transação.
"""
import datetime
import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from src.domain.models import (
    Conversation,
    ConversationStatus,
    InboundMessage,
    OutboxMessage,
)
from src.repositories import conversations as conversations_repo
from src.repositories import hearing_notices as notices_repo
from src.repositories import inbound as inbound_repo
from src.repositories import outbox as outbox_repo
from src.repositories import painel_audit


# ── Regras ────────────────────────────────────────────────────────────────────
SERVICE_WINDOW: datetime.timedelta = datetime.timedelta(hours=24)   # janela da Meta
# Folga para a resposta chegar à Meta antes de a janela fechar: o timer roda a
# cada 30 s e as retentativas do outbox somam ~15 min (1+2+4+8).
REPLY_SAFETY_MARGIN: datetime.timedelta = datetime.timedelta(minutes=15)
LIST_LIMIT: int = 100                                               # conversas por aba
MAX_TEXT_LEN: int = 4096                                            # limite da Cloud API para texto
PREVIEW_LEN: int = 80

REPLY_REF_TYPE = "painel"

# Mensagens recebidas sem texto (mídia etc.): o painel mostra um marcador
_MEDIA_LABELS: dict[str, str] = {
    "audio": "[áudio recebido]",
    "voice": "[áudio recebido]",
    "image": "[imagem recebida]",
    "video": "[vídeo recebido]",
    "document": "[documento recebido]",
    "sticker": "[figurinha recebida]",
    "location": "[localização recebida]",
    "contacts": "[contato recebido]",
    "reaction": "[reação]",
}


class ConversationNotFound(LookupError):
    pass


class WindowClosed(Exception):
    """Mais de 24 h desde a última mensagem do contato: só template."""


class InvalidReply(ValueError):
    pass


@dataclass(frozen=True)
class WindowStatus:
    open: bool
    closes_at: datetime.datetime | None


@dataclass(frozen=True)
class ConversationSummary:
    id: int
    contact: str
    display_name: str | None
    status: str
    last_message_at: datetime.datetime | None
    last_message_preview: str
    unread: bool
    window: WindowStatus


@dataclass(frozen=True)
class TimelineItem:
    direction: str                      # "in" | "out"
    at: datetime.datetime
    text: str
    kind: str
    status: str | None = None           # só "out": pending/sending/sent/delivered/read/failed
    sent_by: str | None = None          # só "out" enviado pelo painel
    error: str | None = None


@dataclass(frozen=True)
class ContactContext:
    condo_name: str
    person_name: str | None
    role: str | None                    # "sindico" | "condominio" | "teste"


# ── Janela ────────────────────────────────────────────────────────────────────

def window_status(db: Session, contact: str, *, now: datetime.datetime) -> WindowStatus:
    last = inbound_repo.last_inbound_at(db, contact)
    return _window(last, now)


def _window(last_inbound: datetime.datetime | None, now: datetime.datetime) -> WindowStatus:
    if last_inbound is None:
        return WindowStatus(open=False, closes_at=None)
    closes_at = last_inbound + SERVICE_WINDOW
    return WindowStatus(open=now < closes_at, closes_at=closes_at)


# ── Ações ─────────────────────────────────────────────────────────────────────

def reply(
    db: Session,
    *,
    user_email: str,
    conversation_id: int,
    text: str,
    now: datetime.datetime,
) -> OutboxMessage:
    """Enfileira a resposta do atendente. Levanta WindowClosed fora da janela."""
    conv = _get(db, conversation_id)
    text = (text or "").strip()
    if not text:
        raise InvalidReply("Mensagem vazia.")
    if len(text) > MAX_TEXT_LEN:
        raise InvalidReply(f"Mensagem maior que {MAX_TEXT_LEN} caracteres.")
    window = window_status(db, conv.contact, now=now)
    if not window.open:
        raise WindowClosed(
            "Janela de 24 h fechada: o contato não escreve há mais de 24 h. Só é possível enviar modelo aprovado."
        )
    if window.closes_at - now < REPLY_SAFETY_MARGIN:
        raise WindowClosed(
            "Janela de 24 h fechando: a mensagem poderia chegar à Meta depois do prazo. "
            "Use um modelo aprovado ou aguarde o contato escrever."
        )

    msg = outbox_repo.enqueue_text(
        db,
        recipient=conv.contact,
        text=text,
        ref_type=REPLY_REF_TYPE,
        ref_id=str(conv.id),
        sent_by=user_email,
        now=now,
    )
    if conv.status == ConversationStatus.CLOSED:
        _apply_status(conv, ConversationStatus.OPEN, now)
    conv.read_up_to_at = now          # quem responde leu a conversa
    conv.updated_at = now
    painel_audit.record(db, user_email=user_email, action="reply", conversation_id=conv.id,
                        detail=f"outbox:{msg.id}", now=now)
    return msg


def set_status(
    db: Session,
    *,
    user_email: str,
    conversation_id: int,
    status: str,
    now: datetime.datetime,
) -> Conversation:
    if status not in ConversationStatus.ALL:
        raise ValueError(f"Status inválido: {status!r}")
    conv = _get(db, conversation_id)
    _apply_status(conv, status, now)
    painel_audit.record(db, user_email=user_email, action=f"status:{status}",
                        conversation_id=conv.id, now=now)
    return conv


def mark_read(db: Session, *, conversation_id: int, now: datetime.datetime) -> None:
    conv = _get(db, conversation_id)
    if conv.read_up_to_at is None or now > conv.read_up_to_at:
        conv.read_up_to_at = now


# ── Consultas ─────────────────────────────────────────────────────────────────

def list_conversations(
    db: Session,
    *,
    status: str,
    now: datetime.datetime,
    unread_only: bool = False,
    q: str | None = None,
    limit: int = LIST_LIMIT,
) -> list[ConversationSummary]:
    """
    Conversas de um status, da mais recente para a mais antiga (até `limit`).

    Busca por nome (sem diferenciar maiúsculas) ou por número em qualquer
    formato ("+55 (67) 9…" compara só os dígitos). A última mensagem de cada
    contato vem de duas consultas agrupadas, não de duas por conversa.
    """
    convs = conversations_repo.list_by_status(db, status)

    text_needle = (q or "").strip().lower()
    digit_needle = re.sub(r"\D", "", text_needle)
    if text_needle:
        convs = [c for c in convs
                 if text_needle in (c.display_name or "").lower()
                 or (digit_needle and digit_needle in c.contact)]
    if unread_only:
        convs = [c for c in convs if _is_unread(c)]

    contacts = [c.contact for c in convs]
    last_in = inbound_repo.last_by_senders(db, contacts)
    last_out = outbox_repo.last_by_recipients(db, contacts)

    summaries = []
    for conv in convs:
        last_at, preview = _last_message(last_in.get(conv.contact), last_out.get(conv.contact))
        summaries.append(ConversationSummary(
            id=conv.id,
            contact=conv.contact,
            display_name=conv.display_name,
            status=conv.status,
            last_message_at=last_at,
            last_message_preview=preview,
            unread=_is_unread(conv),
            window=_window(conv.last_inbound_at, now),
        ))

    epoch = datetime.datetime.min
    summaries.sort(key=lambda s: (s.last_message_at or epoch, s.id), reverse=True)
    return summaries[:limit]


def get_conversation(db: Session, conversation_id: int) -> Conversation:
    return _get(db, conversation_id)


def timeline(db: Session, *, conversation_id: int) -> list[TimelineItem]:
    """Mensagens recebidas e enviadas do contato, em ordem cronológica."""
    conv = _get(db, conversation_id)
    items = [_inbound_item(m) for m in inbound_repo.list_by_sender(db, conv.contact)]
    items += [_outbound_item(m) for m in outbox_repo.list_by_recipient(db, conv.contact)]
    items.sort(key=lambda i: i.at)
    return items


def contact_context(db: Session, contact: str) -> ContactContext | None:
    """De onde conhecemos o contato: o último aviso de audiência enviado a ele."""
    notice = notices_repo.latest_for_recipient(db, contact)
    if notice is None:
        return None
    return ContactContext(
        condo_name=notice.condo_name,
        person_name=notice.recipient_name,
        role=notice.recipient_source,
    )


# ── Private ───────────────────────────────────────────────────────────────────

def _get(db: Session, conversation_id: int) -> Conversation:
    conv = conversations_repo.get(db, conversation_id)
    if conv is None:
        raise ConversationNotFound(conversation_id)
    return conv


def _apply_status(conv: Conversation, status: str, now: datetime.datetime) -> None:
    if status == ConversationStatus.CLOSED:
        conv.closed_at = now
    else:
        if conv.status == ConversationStatus.CLOSED:
            conv.opened_at = now
        conv.closed_at = None
    conv.status = status
    conv.updated_at = now


def _is_unread(conv: Conversation) -> bool:
    if conv.last_inbound_at is None:
        return False
    return conv.read_up_to_at is None or conv.last_inbound_at > conv.read_up_to_at


def _last_message(
    last_in: InboundMessage | None,
    last_out: OutboxMessage | None,
) -> tuple[datetime.datetime | None, str]:
    candidates = []
    if last_in is not None:
        candidates.append(_inbound_item(last_in))
    if last_out is not None:
        candidates.append(_outbound_item(last_out))
    if not candidates:
        return None, ""
    latest = max(candidates, key=lambda i: i.at)
    preview = latest.text if len(latest.text) <= PREVIEW_LEN else latest.text[:PREVIEW_LEN - 1] + "…"
    return latest.at, preview


def _inbound_item(m: InboundMessage) -> TimelineItem:
    text = m.text or _MEDIA_LABELS.get(m.kind, f"[mensagem do tipo {m.kind}]")
    return TimelineItem(direction="in", at=m.sent_at, text=text, kind=m.kind)


def _outbound_item(m: OutboxMessage) -> TimelineItem:
    if m.kind == "template":
        params = ", ".join(str(p) for p in (m.params or []))
        text = f"[Modelo {m.template_name}]" + (f" {params}" if params else "")
    else:
        text = m.text or ""
    return TimelineItem(
        direction="out", at=m.created_at, text=text, kind=m.kind,
        status=m.status, sent_by=m.sent_by, error=m.last_error,
    )
