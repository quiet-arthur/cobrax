"""
Testes das respostas aos botões do resumo de audiências.

Passa pelo WebhookHandler de verdade (com o handler registrado), para validar
o caminho completo: clique no botão → InboundMessage → texto no outbox.
"""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.adapters.whatsapp_webhook import MessageEvent, WebhookBatch
from src.domain.models import Base, HearingNotice, HearingNoticeStatus, OutboxMessage, OutboxStatus
from src.repositories import outbox as outbox_repo
from src.services.hearing_replies import (
    MAX_TEXT_CHARS,
    TALK_REPLY,
    format_details,
    format_person_name,
    handle_hearing_button,
)
from src.services.hearings import REF_TYPE
from src.services.webhook_handler import WebhookHandler


NOW = datetime.datetime(2026, 12, 10, 9, 0)
SINDICO = "5567900001000"

HEARINGS = [
    {"agenda_id": 2, "etapa_id": 102, "tipo": "Conciliação", "hora": "13:00", "processo_id": 101,
     "numero_processo": "0000002-22.2025.8.12.0001", "unidade": None,
     "parte_contraria": "CICLANO SOUZA", "vara": "11ª VARA CIVEL", "local": None},
    {"agenda_id": 1, "etapa_id": 101, "tipo": "Conciliação", "hora": None, "processo_id": 100,
     "numero_processo": "0000001-11.2026.8.12.0001", "unidade": "Casa 99",
     "parte_contraria": "BELTRANO DA SILVA", "vara": "7ª VARA DO JUIZADO", "local": None},
]


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def summary_sent(db) -> OutboxMessage:
    """Um resumo já enviado ao síndico, com a foto das audiências gravada."""
    notice = HearingNotice(
        condo_id=1, condo_name="CONDOMINIO RESIDENCIAL JARDIM TESTE",
        hearing_date=datetime.date(2026, 12, 14), send_on=datetime.date(2026, 12, 10),
        status=HearingNoticeStatus.QUEUED, recipient=SINDICO, hearings=HEARINGS,
        created_at=NOW, updated_at=NOW,
    )
    db.add(notice)
    db.flush()
    msg = outbox_repo.enqueue_template(
        db, recipient=SINDICO, template_name="aviso_audiencias_resumo_v1",
        params=["CONDOMINIO RESIDENCIAL JARDIM TESTE", "14/12/2026", "2"],
        ref_type=REF_TYPE, ref_id=str(notice.id), now=NOW,
    )
    msg.status, msg.wamid, msg.sent_at = OutboxStatus.SENT, "wamid.OUT", NOW
    db.commit()
    return msg


def click(db, label: str, wamid: str = "wamid.IN"):
    handler = WebhookHandler({REF_TYPE: handle_hearing_button})
    event = MessageEvent(wamid=wamid, sender=SINDICO, kind="button", timestamp=NOW,
                         text=label, button_payload=label, context_wamid="wamid.OUT")
    return handler.handle(db, WebhookBatch(messages=[event]), now=NOW)


def replies(db) -> list[OutboxMessage]:
    return db.query(OutboxMessage).filter(OutboxMessage.kind == "text").order_by(OutboxMessage.id).all()


def test_ver_detalhes_envia_a_lista_da_foto(db, summary_sent):
    summary = click(db, "Ver detalhes")

    assert summary.buttons_handled == 1
    [reply] = replies(db)
    assert reply.recipient == SINDICO
    assert reply.text.startswith("*Audiências de 14/12/2026*\n\n*1) 13:00 – Conciliação*\n\nProcesso:")
    assert "CONDOMINIO" not in reply.text                            # o resumo já diz qual é
    assert "0000002-22.2025.8.12.0001" in reply.text and "Unidade: Casa 99" in reply.text
    assert "Horário a confirmar" in reply.text                       # hora 00:00 na agenda
    assert reply.text.index("Ciclano Souza") < reply.text.index("Beltrano")  # ordem do resumo
    assert "Parte contrária: Beltrano da Silva" in reply.text        # nome próprio, não CAIXA ALTA


def test_falar_com_o_escritorio_confirma_o_retorno(db, summary_sent):
    click(db, "Falar com o escritório")
    [reply] = replies(db)
    assert reply.text == TALK_REPLY


def test_reentrega_do_webhook_nao_duplica_resposta(db, summary_sent):
    click(db, "Ver detalhes")
    click(db, "Ver detalhes")                                         # mesmo wamid: reentrega
    assert len(replies(db)) == 1


def test_botao_desconhecido_nao_responde(db, summary_sent):
    click(db, "Outro botão")
    assert replies(db) == []


def test_lista_longa_e_quebrada_em_partes():
    many = [dict(HEARINGS[0], agenda_id=i, parte_contraria="X" * 150) for i in range(40)]
    parts = format_details(datetime.date(2026, 12, 14), many)
    assert len(parts) > 1
    assert all(len(p) <= MAX_TEXT_CHARS for p in parts)
    assert parts[-1].endswith("L.R Advocacia")


# ── Nome da parte contrária: só as iniciais maiúsculas ────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("CICLANO SOUZA", "Ciclano Souza"),
    ("BELTRANO DA SILVA", "Beltrano da Silva"),                  # partículas ficam minúsculas
    ("FULANO DE TAL DOS SANTOS E SOUZA", "Fulano de Tal dos Santos e Souza"),
    ("DA SILVA FULANO", "Da Silva Fulano"),                     # ...menos no começo do nome
    ("JOÃO DE ASSUNÇÃO ÁVILA", "João de Assunção Ávila"),        # acentos
    ("ANA-MARIA D'AVILA", "Ana-Maria D'Avila"),                 # hífen e apóstrofo
    ("  FULANO   DE  TAL ", "Fulano de Tal"),                   # espaços extras
    ("Fulano de TAL", "Fulano de Tal"),                         # já misturado
    ("EXEMPLO COMERCIO LTDA ME", "Exemplo Comercio Ltda ME"),   # siglas de empresa
    ("EXEMPLO INDUSTRIA S/A", "Exemplo Industria S/A"),
    ("EXEMPLO SERVICOS EIRELI EPP", "Exemplo Servicos EIRELI EPP"),
])
def test_format_person_name(raw, expected):
    assert format_person_name(raw) == expected


def test_outros_campos_nao_mudam():
    [text] = format_details(datetime.date(2026, 12, 14), [HEARINGS[1]])
    assert "Vara: 7ª VARA DO JUIZADO" in text                        # só a parte contrária muda
    assert "Unidade: Casa 99" in text




# ── Retorno: resolvido sem humano? (painel de atendimento) ───────────────────

def _inbound(db, label: str, wamid: str):
    from src.domain.models import InboundMessage
    msg = InboundMessage(wamid=wamid, sender=SINDICO, kind="button", text=label, button_payload=label,
                         context_wamid="wamid.OUT", sent_at=NOW, received_at=NOW)
    db.add(msg)
    db.flush()
    return msg


def test_ver_detalhes_e_resolvido_automaticamente(db, summary_sent):
    assert handle_hearing_button(db, _inbound(db, "Ver detalhes", "wamid.A1"), summary_sent) is True


@pytest.mark.parametrize("label", ["Falar com o escritório", "Botão estranho"])
def test_outros_botoes_pedem_atendimento(db, summary_sent, label):
    assert handle_hearing_button(db, _inbound(db, label, "wamid.A2"), summary_sent) is False


def test_aviso_nao_encontrado_pede_atendimento(db, summary_sent):
    summary_sent.ref_id = "999999"
    assert handle_hearing_button(db, _inbound(db, "Ver detalhes", "wamid.A3"), summary_sent) is False
