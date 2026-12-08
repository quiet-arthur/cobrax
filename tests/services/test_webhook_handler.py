"""Testes do WebhookHandler: eventos do webhook aplicados ao banco (SQLite em memória)."""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.adapters.whatsapp_webhook import MessageEvent, StatusEvent, WebhookBatch
from src.domain.models import Base, InboundMessage, OutboxMessage, OutboxStatus
from src.repositories import inbound as inbound_repo
from src.repositories import outbox as outbox_repo
from src.services.webhook_handler import WebhookHandler


NOW = datetime.datetime(2026, 11, 26, 10, 0, 0)
TO = "5567999999999"


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _sent_message(db: Session, wamid: str = "wamid.OUT", ref_type: str = "hearing_summary") -> OutboxMessage:
    msg = outbox_repo.enqueue_template(
        db, recipient=TO, template_name="aviso_audiencias_resumo_v1",
        params=["Cond. Teste", "01/12/2026", "3"], ref_type=ref_type, ref_id="42", now=NOW,
    )
    msg.status, msg.wamid, msg.sent_at = OutboxStatus.SENT, wamid, NOW
    db.commit()
    return msg


def _button(wamid: str = "wamid.IN", context: str | None = "wamid.OUT") -> MessageEvent:
    return MessageEvent(wamid=wamid, sender=TO, kind="button", timestamp=NOW,
                        text="Ver detalhes", button_payload="Ver detalhes", context_wamid=context)


# ── Status ────────────────────────────────────────────────────────────────────

def test_status_avanca_mensagem_do_outbox(db):
    msg = _sent_message(db)
    batch = WebhookBatch(statuses=[StatusEvent("wamid.OUT", "delivered", NOW)])
    summary = WebhookHandler().handle(db, batch, now=NOW)

    db.refresh(msg)
    assert msg.status == OutboxStatus.DELIVERED and msg.delivered_at == NOW
    assert summary.statuses_applied == 1


def test_status_de_wamid_desconhecido_e_contado_sem_erro(db):
    summary = WebhookHandler().handle(db, WebhookBatch(statuses=[StatusEvent("wamid.X", "read", NOW)]), now=NOW)
    assert summary.statuses_unknown == 1


def test_reentrega_do_mesmo_status_e_idempotente(db):
    msg = _sent_message(db)
    later = NOW + datetime.timedelta(minutes=5)
    handler = WebhookHandler()
    handler.handle(db, WebhookBatch(statuses=[StatusEvent("wamid.OUT", "read", NOW)]), now=NOW)
    handler.handle(db, WebhookBatch(statuses=[StatusEvent("wamid.OUT", "read", later)]), now=later)
    db.refresh(msg)
    assert msg.status == OutboxStatus.READ and msg.read_at == NOW  # o primeiro timestamp vale


# ── Mensagens recebidas ───────────────────────────────────────────────────────

def test_texto_recebido_e_gravado(db):
    event = MessageEvent(wamid="wamid.IN", sender=TO, kind="text", timestamp=NOW,
                         sender_name="Maria", text="Bom dia")
    summary = WebhookHandler().handle(db, WebhookBatch(messages=[event]), now=NOW)

    row = db.query(InboundMessage).one()
    assert (row.sender, row.sender_name, row.text, row.outbox_message_id) == (TO, "Maria", "Bom dia", None)
    assert row.received_at == NOW
    assert summary.messages_stored == 1
    assert inbound_repo.last_inbound_at(db, TO) == NOW


def test_mensagem_reentregue_nao_duplica(db):
    event = MessageEvent(wamid="wamid.IN", sender=TO, kind="text", timestamp=NOW, text="oi")
    handler = WebhookHandler()
    handler.handle(db, WebhookBatch(messages=[event]), now=NOW)
    summary = handler.handle(db, WebhookBatch(messages=[event]), now=NOW)
    assert db.query(InboundMessage).count() == 1
    assert summary.messages_duplicated == 1


def test_clique_e_ligado_a_mensagem_do_outbox(db):
    msg = _sent_message(db)
    WebhookHandler().handle(db, WebhookBatch(messages=[_button()]), now=NOW)
    row = db.query(InboundMessage).one()
    assert row.outbox_message_id == msg.id
    assert row.handled_at is None  # nenhum handler registrado


def test_clique_chama_handler_do_ref_type(db):
    _sent_message(db)
    calls = []

    def on_hearing(db_, inbound, original):
        calls.append((inbound.text, original.ref_id))
        outbox_repo.enqueue_text(db_, recipient=inbound.sender, text="Lista completa...",
                                 dedupe_key=f"detalhes:{inbound.wamid}", now=NOW)

    summary = WebhookHandler({"hearing_summary": on_hearing}).handle(
        db, WebhookBatch(messages=[_button()]), now=NOW
    )

    assert calls == [("Ver detalhes", "42")]
    assert summary.buttons_handled == 1
    assert db.query(InboundMessage).one().handled_at == NOW
    reply = db.query(OutboxMessage).filter(OutboxMessage.kind == "text").one()
    assert reply.status == OutboxStatus.PENDING and reply.recipient == TO


def test_handler_com_erro_nao_perde_mensagem_nem_status(db):
    msg = _sent_message(db)

    def broken(db_, inbound, original):
        outbox_repo.enqueue_text(db_, recipient=TO, text="parcial", now=NOW)
        raise RuntimeError("bug no produtor")

    batch = WebhookBatch(statuses=[StatusEvent("wamid.OUT", "read", NOW)], messages=[_button()])
    summary = WebhookHandler({"hearing_summary": broken}).handle(db, batch, now=NOW)

    db.refresh(msg)
    assert msg.status == OutboxStatus.READ
    row = db.query(InboundMessage).one()
    assert row.handled_at is None
    assert summary.buttons_handled == 0
    # o que o handler escreveu antes de falhar foi desfeito (savepoint)
    assert db.query(OutboxMessage).filter(OutboxMessage.kind == "text").count() == 0


def test_clique_sem_contexto_conhecido_so_grava(db):
    calls = []
    handler = WebhookHandler({"hearing_summary": lambda *a: calls.append(a)})
    handler.handle(db, WebhookBatch(messages=[_button(context="wamid.DESCONHECIDO")]), now=NOW)
    assert calls == []
    assert db.query(InboundMessage).one().outbox_message_id is None


# ── Conversas do painel ───────────────────────────────────────────────────────

def _text(wamid: str = "wamid.TXT", text: str = "Preciso de ajuda", at: datetime.datetime = NOW) -> MessageEvent:
    return MessageEvent(wamid=wamid, sender=TO, kind="text", timestamp=at, text=text,
                        sender_name="Fulano de Tal")


def test_mensagem_recebida_abre_conversa(db):
    from src.domain.models import Conversation, ConversationStatus

    WebhookHandler().handle(db, WebhookBatch(messages=[_text()]), now=NOW)

    conv = db.query(Conversation).one()
    assert conv.contact == TO
    assert conv.status == ConversationStatus.OPEN
    assert conv.last_inbound_at == NOW
    assert conv.display_name == "Fulano de Tal"


def test_reentrega_nao_duplica_conversa(db):
    from src.domain.models import Conversation

    handler = WebhookHandler()
    handler.handle(db, WebhookBatch(messages=[_text()]), now=NOW)
    handler.handle(db, WebhookBatch(messages=[_text()]), now=NOW)
    assert db.query(Conversation).count() == 1


def test_log_nao_grava_texto_nem_numero_completo(db, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        WebhookHandler().handle(db, WebhookBatch(messages=[_text(text="Meu CPF é 000")]), now=NOW)
    assert "Meu CPF" not in caplog.text
    assert TO not in caplog.text


# ── Quando a conversa precisa de um humano (revisão do PR #14) ───────────────
# "Ver detalhes" respondido automaticamente não reabre a conversa nem a marca
# como não lida; qualquer mensagem depois disso (ex: o síndico comenta a lista)
# abre a conversa em andamento. "Falar com o escritório" sempre abre.

def _conv(db):
    from src.domain.models import Conversation
    return db.query(Conversation).one()


def _unread(conv) -> bool:
    return conv.last_inbound_at is not None and (
        conv.read_up_to_at is None or conv.last_inbound_at > conv.read_up_to_at)


def test_ver_detalhes_respondido_nao_abre_conversa(db):
    from src.domain.models import ConversationStatus

    _sent_message(db)
    WebhookHandler({"hearing_summary": lambda *a: True}).handle(
        db, WebhookBatch(messages=[_button()]), now=NOW)
    conv = _conv(db)
    assert conv.status == ConversationStatus.CLOSED
    assert not _unread(conv)
    assert conv.last_inbound_at == NOW          # a janela de 24 h abriu mesmo assim


def test_resposta_depois_do_ver_detalhes_abre_conversa(db):
    from src.domain.models import ConversationStatus

    _sent_message(db)
    handler = WebhookHandler({"hearing_summary": lambda *a: True})
    handler.handle(db, WebhookBatch(messages=[_button()]), now=NOW)
    later = NOW + datetime.timedelta(minutes=3)
    handler.handle(db, WebhookBatch(messages=[_text(wamid="wamid.DEPOIS", text="E a do dia 15?", at=later)]),
                   now=later)
    conv = _conv(db)
    assert conv.status == ConversationStatus.OPEN
    assert _unread(conv)


def test_ver_detalhes_nao_esconde_mensagem_anterior_nao_lida(db):
    _sent_message(db)
    handler = WebhookHandler({"hearing_summary": lambda *a: True})
    handler.handle(db, WebhookBatch(messages=[_text(wamid="wamid.ANTES", at=NOW)]), now=NOW)
    later = NOW + datetime.timedelta(minutes=1)
    handler.handle(db, WebhookBatch(messages=[_button(wamid="wamid.BTN")]), now=later)
    assert _unread(_conv(db))


def test_ver_detalhes_nao_reabre_conversa_encerrada(db):
    from src.domain.models import ConversationStatus

    _sent_message(db)
    handler = WebhookHandler({"hearing_summary": lambda *a: True})
    handler.handle(db, WebhookBatch(messages=[_text(wamid="wamid.ANTES")]), now=NOW)
    conv = _conv(db)
    conv.status, conv.read_up_to_at = ConversationStatus.CLOSED, NOW
    later = NOW + datetime.timedelta(hours=1)
    handler.handle(db, WebhookBatch(messages=[_button(wamid="wamid.BTN")]), now=later)
    assert conv.status == ConversationStatus.CLOSED
    assert not _unread(conv)


@pytest.mark.parametrize("handler_result", [False, None])
def test_botao_que_pede_humano_abre_conversa(db, handler_result):
    from src.domain.models import ConversationStatus

    _sent_message(db)
    WebhookHandler({"hearing_summary": lambda *a: handler_result}).handle(
        db, WebhookBatch(messages=[_button()]), now=NOW)
    conv = _conv(db)
    assert conv.status == ConversationStatus.OPEN
    assert _unread(conv)


def test_botao_sem_handler_abre_conversa(db):
    from src.domain.models import ConversationStatus

    _sent_message(db, ref_type="sem_handler")
    WebhookHandler().handle(db, WebhookBatch(messages=[_button()]), now=NOW)
    assert _conv(db).status == ConversationStatus.OPEN


def test_handler_com_erro_abre_conversa(db):
    from src.domain.models import ConversationStatus

    _sent_message(db)

    def broken(*a):
        raise RuntimeError("bug")

    WebhookHandler({"hearing_summary": broken}).handle(db, WebhookBatch(messages=[_button()]), now=NOW)
    assert _conv(db).status == ConversationStatus.OPEN


def test_reacao_nao_reabre_conversa(db):
    from src.domain.models import ConversationStatus

    handler = WebhookHandler()
    handler.handle(db, WebhookBatch(messages=[_text(wamid="wamid.ANTES")]), now=NOW)
    conv = _conv(db)
    conv.status, conv.read_up_to_at = ConversationStatus.CLOSED, NOW
    later = NOW + datetime.timedelta(minutes=5)
    reaction = MessageEvent(wamid="wamid.REACT", sender=TO, kind="reaction", timestamp=later, text=None)
    handler.handle(db, WebhookBatch(messages=[reaction]), now=later)
    assert conv.status == ConversationStatus.CLOSED
    assert not _unread(conv)
