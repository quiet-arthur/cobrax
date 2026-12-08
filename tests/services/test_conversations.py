"""
Especificação das conversas do painel de atendimento (src/services/conversations.py).

Regras de negócio:
  - Uma conversa por número (contato). Nasce quando o contato escreve (webhook)
    e é REABERTA se estava encerrada; "em espera" continua em espera.
  - Janela de atendimento da Meta: texto livre só até 24 h depois da última
    mensagem DO CONTATO. Fora dela, `reply` recusa (WindowClosed) e nada vai
    para o outbox — a Meta recusaria com erro 131047.
  - Toda resposta do painel passa pelo outbox (retentativa, status, auditoria)
    com `sent_by` = e-mail de quem enviou, e gera uma linha em painel_audit.
  - Nenhuma função faz commit: quem chama controla a transação.

Dados fictícios (repositório público).
"""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.domain.models import (
    Base,
    Conversation,
    ConversationStatus,
    HearingNotice,
    InboundMessage,
    OutboxMessage,
    OutboxStatus,
    PainelAudit,
)
from src.repositories import conversations as conversations_repo
from src.repositories import outbox as outbox_repo
from src.services import conversations as svc


NOW = datetime.datetime(2026, 12, 8, 10, 0, 0)
CONTACT = "5567900000001"
OTHER = "5567900000002"
USER = "atendente@exemplo.com.br"


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def inbound(db: Session, *, sender: str = CONTACT, at: datetime.datetime = NOW,
            text: str | None = "Bom dia", kind: str = "text", wamid: str | None = None,
            name: str | None = "Fulano de Tal") -> InboundMessage:
    msg = InboundMessage(
        wamid=wamid or f"wamid.IN.{sender}.{at.isoformat()}.{kind}",
        sender=sender, sender_name=name, kind=kind, text=text,
        sent_at=at, received_at=at,
    )
    db.add(msg)
    conversations_repo.touch_inbound(db, contact=sender, name=name, at=at, now=at)
    db.flush()
    return msg


def conversation(db: Session, contact: str = CONTACT) -> Conversation:
    conv = conversations_repo.get_by_contact(db, contact)
    assert conv is not None
    return conv


# ── Repositório: touch_inbound ────────────────────────────────────────────────

class TestTouchInbound:
    def test_primeira_mensagem_cria_conversa_aberta(self, db):
        inbound(db)
        conv = conversation(db)
        assert conv.status == ConversationStatus.OPEN
        assert conv.last_inbound_at == NOW
        assert conv.display_name == "Fulano de Tal"
        assert conv.opened_at == NOW

    def test_mensagem_nova_reabre_conversa_encerrada(self, db):
        inbound(db)
        conv = conversation(db)
        conv.status, conv.closed_at = ConversationStatus.CLOSED, NOW
        later = NOW + datetime.timedelta(days=2)
        inbound(db, at=later)
        assert conv.status == ConversationStatus.OPEN
        assert conv.closed_at is None

    def test_reabertura_por_mensagem_atrasada_usa_agora(self, db):
        inbound(db)
        conv = conversation(db)
        closed_at = NOW + datetime.timedelta(hours=2)
        conv.status, conv.closed_at = ConversationStatus.CLOSED, closed_at
        arrival = closed_at + datetime.timedelta(minutes=5)
        conversations_repo.touch_inbound(db, contact=CONTACT, name=None,
                                         at=closed_at - datetime.timedelta(minutes=2), now=arrival)
        assert conv.opened_at == arrival

    def test_mensagem_nova_mantem_conversa_em_espera(self, db):
        inbound(db)
        conv = conversation(db)
        conv.status = ConversationStatus.ON_HOLD
        inbound(db, at=NOW + datetime.timedelta(hours=1))
        assert conv.status == ConversationStatus.ON_HOLD

    def test_reentrega_antiga_nao_volta_last_inbound_at(self, db):
        inbound(db, at=NOW)
        inbound(db, at=NOW - datetime.timedelta(hours=3))
        assert conversation(db).last_inbound_at == NOW

    def test_sem_nome_no_perfil_mantem_o_nome_anterior(self, db):
        inbound(db)
        inbound(db, at=NOW + datetime.timedelta(minutes=1), name=None)
        assert conversation(db).display_name == "Fulano de Tal"

    def test_um_numero_uma_conversa(self, db):
        inbound(db)
        inbound(db, at=NOW + datetime.timedelta(minutes=1))
        inbound(db, sender=OTHER)
        assert db.query(Conversation).count() == 2


# ── Janela de 24 h ────────────────────────────────────────────────────────────

class TestWindow:
    def test_aberta_logo_apos_mensagem_do_contato(self, db):
        inbound(db)
        w = svc.window_status(db, CONTACT, now=NOW + datetime.timedelta(hours=1))
        assert w.open is True
        assert w.closes_at == NOW + svc.SERVICE_WINDOW

    def test_fechada_depois_de_24h(self, db):
        inbound(db)
        w = svc.window_status(db, CONTACT, now=NOW + svc.SERVICE_WINDOW)
        assert w.open is False

    def test_fechada_se_o_contato_nunca_escreveu(self, db):
        w = svc.window_status(db, OTHER, now=NOW)
        assert w.open is False
        assert w.closes_at is None

    def test_mensagem_nossa_nao_abre_a_janela(self, db):
        inbound(db, at=NOW - datetime.timedelta(days=2))
        outbox_repo.enqueue_text(db, recipient=CONTACT, text="Olá", now=NOW)
        assert svc.window_status(db, CONTACT, now=NOW).open is False


# ── Responder ─────────────────────────────────────────────────────────────────

class TestReply:
    def test_dentro_da_janela_vai_para_o_outbox_com_autor(self, db):
        inbound(db)
        conv = conversation(db)
        msg = svc.reply(db, user_email=USER, conversation_id=conv.id,
                        text="  Bom dia! Já verificamos.  ", now=NOW + datetime.timedelta(minutes=5))
        assert msg.kind == "text"
        assert msg.recipient == CONTACT
        assert msg.text == "Bom dia! Já verificamos."
        assert msg.sent_by == USER
        assert msg.ref_type == "painel"
        assert msg.ref_id == str(conv.id)
        assert msg.status == OutboxStatus.PENDING

    def test_fora_da_janela_recusa_e_nao_enfileira(self, db):
        inbound(db)
        conv = conversation(db)
        with pytest.raises(svc.WindowClosed):
            svc.reply(db, user_email=USER, conversation_id=conv.id, text="Oi",
                      now=NOW + datetime.timedelta(hours=25))
        assert db.query(OutboxMessage).count() == 0

    def test_janela_quase_fechando_recusa(self, db):
        """Revisão do #14: retentativas levam até ~15 min; perto do fim, a Meta recusaria."""
        inbound(db)
        almost = NOW + svc.SERVICE_WINDOW - svc.REPLY_SAFETY_MARGIN + datetime.timedelta(seconds=1)
        with pytest.raises(svc.WindowClosed, match="fechando"):
            svc.reply(db, user_email=USER, conversation_id=conversation(db).id, text="Oi", now=almost)
        assert db.query(OutboxMessage).count() == 0

    def test_janela_com_folga_aceita(self, db):
        inbound(db)
        ok_time = NOW + svc.SERVICE_WINDOW - svc.REPLY_SAFETY_MARGIN - datetime.timedelta(seconds=1)
        svc.reply(db, user_email=USER, conversation_id=conversation(db).id, text="Oi", now=ok_time)

    @pytest.mark.parametrize("text", ["", "   ", "x" * (svc.MAX_TEXT_LEN + 1)])
    def test_texto_vazio_ou_longo_demais_recusado(self, db, text):
        inbound(db)
        with pytest.raises(svc.InvalidReply):
            svc.reply(db, user_email=USER, conversation_id=conversation(db).id, text=text, now=NOW)
        assert db.query(OutboxMessage).count() == 0

    def test_conversa_inexistente(self, db):
        with pytest.raises(svc.ConversationNotFound):
            svc.reply(db, user_email=USER, conversation_id=999, text="Oi", now=NOW)

    def test_responder_grava_auditoria_sem_o_texto(self, db):
        inbound(db)
        conv = conversation(db)
        svc.reply(db, user_email=USER, conversation_id=conv.id, text="Segredo do cliente", now=NOW)
        audit = db.query(PainelAudit).one()
        assert audit.user_email == USER
        assert audit.action == "reply"
        assert audit.conversation_id == conv.id
        assert "Segredo" not in (audit.detail or "")

    def test_responder_conversa_encerrada_reabre(self, db):
        inbound(db)
        conv = conversation(db)
        conv.status = ConversationStatus.CLOSED
        svc.reply(db, user_email=USER, conversation_id=conv.id, text="Oi", now=NOW)
        assert conv.status == ConversationStatus.OPEN


# ── Status e leitura ──────────────────────────────────────────────────────────

class TestStatus:
    def test_encerrar_grava_data_e_auditoria(self, db):
        inbound(db)
        conv = conversation(db)
        later = NOW + datetime.timedelta(hours=1)
        svc.set_status(db, user_email=USER, conversation_id=conv.id,
                       status=ConversationStatus.CLOSED, now=later)
        assert conv.status == ConversationStatus.CLOSED
        assert conv.closed_at == later
        assert db.query(PainelAudit).one().action == "status:closed"

    def test_reabrir_limpa_closed_at(self, db):
        inbound(db)
        conv = conversation(db)
        svc.set_status(db, user_email=USER, conversation_id=conv.id,
                       status=ConversationStatus.CLOSED, now=NOW)
        svc.set_status(db, user_email=USER, conversation_id=conv.id,
                       status=ConversationStatus.OPEN, now=NOW)
        assert conv.closed_at is None

    def test_status_invalido(self, db):
        inbound(db)
        with pytest.raises(ValueError):
            svc.set_status(db, user_email=USER, conversation_id=conversation(db).id,
                           status="apagada", now=NOW)

    def test_marcar_como_lida(self, db):
        inbound(db)
        conv = conversation(db)
        [summary] = svc.list_conversations(db, status=ConversationStatus.OPEN, now=NOW)
        assert summary.unread is True
        svc.mark_read(db, conversation_id=conv.id, now=NOW + datetime.timedelta(seconds=1))
        [summary] = svc.list_conversations(db, status=ConversationStatus.OPEN, now=NOW)
        assert summary.unread is False

    def test_mensagem_nova_depois_de_lida_volta_a_nao_lida(self, db):
        inbound(db)
        svc.mark_read(db, conversation_id=conversation(db).id, now=NOW)
        inbound(db, at=NOW + datetime.timedelta(minutes=1))
        [summary] = svc.list_conversations(db, status=ConversationStatus.OPEN, now=NOW)
        assert summary.unread is True


# ── Lista ─────────────────────────────────────────────────────────────────────

class TestList:
    def test_filtra_por_status_e_ordena_pela_mais_recente(self, db):
        inbound(db, sender=CONTACT, at=NOW)
        inbound(db, sender=OTHER, at=NOW + datetime.timedelta(minutes=5), name="Beltrano")
        third = "5567900000003"
        inbound(db, sender=third, at=NOW, name="Ciclano")
        conversation(db, third).status = ConversationStatus.ON_HOLD

        open_ = svc.list_conversations(db, status=ConversationStatus.OPEN, now=NOW)
        assert [c.contact for c in open_] == [OTHER, CONTACT]
        on_hold = svc.list_conversations(db, status=ConversationStatus.ON_HOLD, now=NOW)
        assert [c.contact for c in on_hold] == [third]

    def test_resposta_nossa_conta_como_ultima_mensagem(self, db):
        inbound(db, sender=CONTACT, at=NOW)
        inbound(db, sender=OTHER, at=NOW + datetime.timedelta(minutes=5))
        conv = conversation(db, CONTACT)
        svc.reply(db, user_email=USER, conversation_id=conv.id, text="Retorno",
                  now=NOW + datetime.timedelta(minutes=10))
        result = svc.list_conversations(db, status=ConversationStatus.OPEN, now=NOW)
        assert result[0].contact == CONTACT
        assert result[0].last_message_preview == "Retorno"

    def test_somente_nao_lidas(self, db):
        inbound(db, sender=CONTACT)
        inbound(db, sender=OTHER)
        svc.mark_read(db, conversation_id=conversation(db, OTHER).id, now=NOW + datetime.timedelta(seconds=1))
        result = svc.list_conversations(db, status=ConversationStatus.OPEN, unread_only=True, now=NOW)
        assert [c.contact for c in result] == [CONTACT]

    @pytest.mark.parametrize("q", ["fulano", "0001", "FULANO DE", "+55 (67) 90000-0001", "0000-0001"])
    def test_busca_por_nome_ou_numero(self, db, q):
        inbound(db, sender=CONTACT, name="Fulano de Tal")
        inbound(db, sender=OTHER, name="Beltrano")
        result = svc.list_conversations(db, status=ConversationStatus.OPEN, q=q, now=NOW)
        assert [c.contact for c in result] == [CONTACT]

    def test_busca_so_com_simbolos_nao_traz_tudo(self, db):
        inbound(db, sender=CONTACT, name="Fulano")
        assert svc.list_conversations(db, status=ConversationStatus.OPEN, q="(-)", now=NOW) == []

    def test_limite_traz_as_mais_recentes(self, db):
        for n in range(5):
            inbound(db, sender=f"55679000001{n:02d}", at=NOW + datetime.timedelta(minutes=n))
        result = svc.list_conversations(db, status=ConversationStatus.OPEN, now=NOW, limit=2)
        assert [c.contact for c in result] == ["5567900000104", "5567900000103"]

    def test_traz_a_janela_de_cada_conversa(self, db):
        inbound(db)
        [summary] = svc.list_conversations(db, status=ConversationStatus.OPEN,
                                           now=NOW + datetime.timedelta(hours=2))
        assert summary.window.open is True


# ── Linha do tempo e contexto ─────────────────────────────────────────────────

class TestTimeline:
    def test_junta_recebidas_e_enviadas_em_ordem(self, db):
        inbound(db, at=NOW, text="Pergunta")
        conv = conversation(db)
        svc.reply(db, user_email=USER, conversation_id=conv.id, text="Resposta",
                  now=NOW + datetime.timedelta(minutes=1))
        inbound(db, at=NOW + datetime.timedelta(minutes=2), text="Obrigado")

        items = svc.timeline(db, conversation_id=conv.id)
        assert [(i.direction, i.text) for i in items] == [
            ("in", "Pergunta"), ("out", "Resposta"), ("in", "Obrigado"),
        ]
        assert items[1].sent_by == USER
        assert items[1].status == OutboxStatus.PENDING

    def test_template_aparece_com_nome_e_parametros(self, db):
        inbound(db)
        outbox_repo.enqueue_template(db, recipient=CONTACT, template_name="aviso_audiencias_resumo_v1",
                                     params=["Cond. Exemplo", "10/12/2026", "2"],
                                     now=NOW + datetime.timedelta(minutes=1))
        items = svc.timeline(db, conversation_id=conversation(db).id)
        assert items[-1].direction == "out"
        assert "aviso_audiencias_resumo_v1" in items[-1].text
        assert "Cond. Exemplo" in items[-1].text

    def test_midia_sem_texto_vira_marcador(self, db):
        inbound(db, kind="audio", text=None)
        [item] = svc.timeline(db, conversation_id=conversation(db).id)
        assert item.text == "[áudio recebido]"

    def test_nao_mistura_contatos(self, db):
        inbound(db, sender=CONTACT, text="Meu")
        inbound(db, sender=OTHER, text="De outro")
        items = svc.timeline(db, conversation_id=conversation(db).id)
        assert [i.text for i in items] == ["Meu"]

    def test_contexto_vem_do_ultimo_aviso_de_audiencia(self, db):
        inbound(db)
        db.add(HearingNotice(
            condo_id=1, condo_name="CONDOMINIO RESIDENCIAL EXEMPLO",
            hearing_date=datetime.date(2026, 12, 10), send_on=datetime.date(2026, 12, 3),
            status="queued", recipient=CONTACT, recipient_name="FULANO DE TAL",
            recipient_source="sindico", hearings=[], created_at=NOW, updated_at=NOW,
        ))
        db.flush()
        ctx = svc.contact_context(db, CONTACT)
        assert ctx.condo_name == "CONDOMINIO RESIDENCIAL EXEMPLO"
        assert ctx.role == "sindico"

    def test_sem_contexto(self, db):
        inbound(db)
        assert svc.contact_context(db, CONTACT) is None
