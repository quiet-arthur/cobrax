"""
Testes do aviso do DIA da audiência ("Comunicar cliente 2)").

Regras (decididas com o usuário em 02/12/2026):
  - Aviso 1 (resumo, 7 dias antes) = "anote na agenda". Aviso 2 (este) = lembrete
    simples NO DIA: "hoje o condomínio tem N audiência(s)".
  - Gatilho: a etapa "Comunicar cliente 2)" (prazo 0 = dia da audiência) ABERTA
    e com data = hoje. Independe da etapa (1): ela pode estar aberta, concluída
    ou nunca ter sido avisada.
  - Um aviso por condomínio e data (como o resumo), template próprio
    `aviso_audiencias_dia_v1` com os botões "Ver detalhes" e "Falar com o escritório".
  - Audiência cujo horário já passou na hora da execução não entra (execução
    atrasada não manda "hoje às 08:30" às 09:00). Sem horário (00:00) entra.
  - Idempotência SEPARADA do resumo: ter recebido o resumo não bloqueia o aviso do dia.
  - Sem contato: `skipped` com o motivo, como no resumo.

"Hoje" = seg 14/12/2026, execução às 07:00.
"""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.adapters.whatsapp_webhook import MessageEvent, WebhookBatch
from src.domain.models import (
    Base,
    HearingNotice,
    HearingNoticeKind,
    HearingNoticeStatus,
    OutboxMessage,
    OutboxStatus,
)
from src.services.hearing_replies import BUTTON_HANDLERS, TALK_REPLY
from src.services.hearings import (
    DAY_REF_TYPE,
    DAY_STEPS,
    DAY_TEMPLATE_NAME,
    REF_TYPE,
    STEP_COMUNICAR_CONCILIACAO,
    STEP_DIA_CONCILIACAO,
    STEP_DIA_INSTRUCAO,
    TEST_SOURCE,
    WORKFLOW_CONCILIACAO,
    WORKFLOW_INSTRUCAO,
    HearingNoticePlanner,
    enqueue_notices,
    redirect_to_test_recipient,
)
from src.services.webhook_handler import WebhookHandler


TODAY = datetime.date(2026, 12, 14)
NOW = datetime.datetime(2026, 12, 14, 7, 0)

JARDIM, SEM_CONTATO, PESSOA_FISICA, BOSQUE = 1, 2, 3, 4


def hearing(id_, cliente, data, subtipo=WORKFLOW_CONCILIACAO, hora="00:00", processo=None, status="A"):
    return {"id": id_, "cliente": cliente, "data": data, "subtipo": subtipo, "hora_inicio": hora,
            "processo": processo, "status": status, "id_principal": 0, "local": ""}


def step(id_, principal, cliente, data, subprazo=STEP_DIA_CONCILIACAO, status="A"):
    return {"id": id_, "id_principal": principal, "cliente": cliente, "data": data,
            "id_subprazo": subprazo, "status": status}


class FakeEasyJur:
    """Aplica os mesmos filtros da API (subprazo, status, intervalo de data)."""

    def __init__(self):
        self.pessoas = {
            JARDIM: {"id": JARDIM, "nome": "CONDOMINIO RESIDENCIAL JARDIM TESTE",
                     "celular": "(67) 90000-1000", "pessoas_vinculada": ""},
            SEM_CONTATO: {"id": SEM_CONTATO, "nome": "CONDOMINIO RESIDENCIAL SEM CONTATO",
                          "celular": "", "pessoas_vinculada": ""},
            PESSOA_FISICA: {"id": PESSOA_FISICA, "nome": "FULANA DE TAL", "celular": "(67) 90000-3000"},
            BOSQUE: {"id": BOSQUE, "nome": "CONDOMINIO RESIDENCIAL BOSQUE TESTE",
                     "celular": "(67) 90000-2000", "pessoas_vinculada": ""},
        }
        self.processos = {
            100: {"numero": "0000001-11.2026.8.12.0001", "detalhes_pasta": "Casa 99",
                  "nome_contrario": "BELTRANO DA SILVA", "vara": "7ª VARA DO JUIZADO"},
        }
        hearings = [
            hearing(1, JARDIM, "2026-12-14", hora="08:30", processo=100),
            hearing(2, JARDIM, "2026-12-14", WORKFLOW_INSTRUCAO, hora="14:00"),
            hearing(3, JARDIM, "2026-12-15", hora="09:00"),            # é amanhã
            hearing(4, SEM_CONTATO, "2026-12-14", hora="10:00"),       # sem contato
            hearing(5, PESSOA_FISICA, "2026-12-14", hora="10:00"),     # não é condomínio
            hearing(6, JARDIM, "2026-12-14", hora="11:00", status="S"),  # audiência cancelada
            hearing(7, BOSQUE, "2026-12-14", hora="15:00"),            # etapa (2) já concluída
            hearing(8, BOSQUE, "2026-12-14"),                          # sem horário (00:00)
        ]
        self.hearings = {h["id"]: h for h in hearings}
        self.steps = [
            # etapa (1) da audiência 1 ainda ABERTA: não pode atrapalhar o aviso do dia
            step(101, 1, JARDIM, "2026-12-07", subprazo=STEP_COMUNICAR_CONCILIACAO),
            step(201, 1, JARDIM, "2026-12-14"),
            step(202, 2, JARDIM, "2026-12-14", subprazo=STEP_DIA_INSTRUCAO),
            step(203, 3, JARDIM, "2026-12-15"),
            step(204, 4, SEM_CONTATO, "2026-12-14"),
            step(205, 5, PESSOA_FISICA, "2026-12-14"),
            step(206, 6, JARDIM, "2026-12-14"),
            step(207, 7, BOSQUE, "2026-12-14", status="C"),
            step(208, 8, BOSQUE, "2026-12-14"),
        ]
        self.agenda_queries: list[dict] = []

    def list_agenda(self, **f):
        self.agenda_queries.append(f)
        return [
            s for s in self.steps
            if s["id_subprazo"] == f["subprazo"] and s["status"] == f["status"]
            and f["data_interna_inicio"] <= s["data"] <= f["data_interna_fim"]
        ]

    def get_agenda(self, agenda_id):
        return self.hearings.get(agenda_id)

    def get_processo(self, processo_id):
        return self.processos.get(processo_id)

    def get_pessoa(self, pessoa_id):
        return self.pessoas.get(pessoa_id)

    def search_pessoas(self, nome):
        return []


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def ej() -> FakeEasyJur:
    return FakeEasyJur()


def by_condo(planned) -> dict:
    return {p.condo_id: p for p in planned}


# ── Planejamento (EasyJur → avisos do dia) ────────────────────────────────────

def test_agrupa_as_audiencias_de_hoje_por_condominio(ej):
    planned = by_condo(HearingNoticePlanner(ej).plan_day(NOW))

    jardim = planned[JARDIM]
    assert jardim.hearing_date == TODAY
    assert jardim.kind == HearingNoticeKind.DAY
    assert [h.agenda_id for h in jardim.hearings] == [1, 2]           # por horário
    assert [h.etapa_id for h in jardim.hearings] == [201, 202]        # etapas (2): são elas que serão concluídas


def test_independe_da_etapa_1(ej):
    """A audiência 1 tem a etapa (1) aberta e nunca avisada; o aviso do dia sai mesmo assim."""
    planned = by_condo(HearingNoticePlanner(ej).plan_day(NOW))
    assert 1 in [h.agenda_id for h in planned[JARDIM].hearings]


def test_so_le_etapas_do_dia_abertas_com_data_de_hoje(ej):
    HearingNoticePlanner(ej).plan_day(NOW)

    assert {q["subprazo"] for q in ej.agenda_queries} == set(DAY_STEPS)
    assert all(q["status"] == "A" for q in ej.agenda_queries)
    # Sem "catch-up": um lembrete de "hoje" não faz sentido em outro dia
    assert all(q["data_interna_inicio"] == q["data_interna_fim"] == "2026-12-14" for q in ej.agenda_queries)


def test_ignora_amanha_cancelada_concluida_e_nao_condominio(ej):
    planned = HearingNoticePlanner(ej).plan_day(NOW)
    agenda_ids = {h.agenda_id for p in planned for h in p.hearings}

    assert 3 not in agenda_ids     # audiência amanhã
    assert 5 not in agenda_ids     # pessoa física
    assert 6 not in agenda_ids     # audiência cancelada
    assert 7 not in agenda_ids     # etapa (2) concluída à mão no EasyJur


def test_audiencia_cujo_horario_ja_passou_nao_entra(ej):
    late = datetime.datetime(2026, 12, 14, 9, 0)                      # execução atrasada
    planned = by_condo(HearingNoticePlanner(ej).plan_day(late))

    assert [h.agenda_id for h in planned[JARDIM].hearings] == [2]     # 08:30 já passou; 14:00 não
    assert [h.agenda_id for h in planned[BOSQUE].hearings] == [8]     # sem horário: entra


def test_condominio_sem_contato_fica_pulado_com_motivo(ej):
    planned = by_condo(HearingNoticePlanner(ej).plan_day(NOW))
    assert planned[SEM_CONTATO].recipient is None
    assert "sem celular" in planned[SEM_CONTATO].skip_reason


# ── Gravação (aviso do dia → hearing_notices + outbox) ────────────────────────

def test_enfileira_o_template_do_dia(db, ej):
    summary = enqueue_notices(db, HearingNoticePlanner(ej).plan_day(NOW), now=NOW)

    assert summary.queued == 2 and summary.skipped == 1               # JARDIM, BOSQUE | SEM_CONTATO
    notice = db.query(HearingNotice).filter_by(condo_id=JARDIM).one()
    assert notice.kind == HearingNoticeKind.DAY
    msg = db.get(OutboxMessage, notice.outbox_message_id)
    assert msg.template_name == DAY_TEMPLATE_NAME == "aviso_audiencias_dia_v1"
    assert msg.ref_type == DAY_REF_TYPE and msg.ref_id == str(notice.id)
    assert msg.params[0] == "CONDOMINIO RESIDENCIAL JARDIM TESTE"
    assert msg.params[1].startswith("14/12/2026")
    assert msg.params[2] == "2"


def test_resumo_ja_enviado_nao_bloqueia_o_aviso_do_dia(db, ej):
    db.add(HearingNotice(
        kind=HearingNoticeKind.SUMMARY, condo_id=JARDIM, condo_name="CONDOMINIO RESIDENCIAL JARDIM TESTE",
        hearing_date=TODAY, send_on=datetime.date(2026, 12, 7), status=HearingNoticeStatus.QUEUED,
        recipient="5567900001000", recipient_source="condominio",
        hearings=[{"agenda_id": 1, "etapa_id": 101}, {"agenda_id": 2, "etapa_id": 102}],
        created_at=NOW, updated_at=NOW,
    ))
    db.commit()

    enqueue_notices(db, HearingNoticePlanner(ej).plan_day(NOW), now=NOW)

    day = db.query(HearingNotice).filter_by(condo_id=JARDIM, kind=HearingNoticeKind.DAY).one()
    assert day.status == HearingNoticeStatus.QUEUED
    assert [h["agenda_id"] for h in day.hearings] == [1, 2]


def test_rodar_de_novo_nao_reenvia(db, ej):
    enqueue_notices(db, HearingNoticePlanner(ej).plan_day(NOW), now=NOW)
    again = enqueue_notices(db, HearingNoticePlanner(FakeEasyJur()).plan_day(NOW), now=NOW)

    assert again.queued == 0
    assert db.query(OutboxMessage).filter_by(ref_type=DAY_REF_TYPE).count() == 2


def test_modo_teste_redireciona_o_aviso_do_dia(db, ej):
    planned = HearingNoticePlanner(ej).plan_day(NOW)
    redirect_to_test_recipient(planned, "5567911112222")
    enqueue_notices(db, planned, now=NOW)

    notices = db.query(HearingNotice).filter_by(kind=HearingNoticeKind.DAY).all()
    assert {n.recipient for n in notices} == {"5567911112222"}
    assert {n.recipient_source for n in notices} == {TEST_SOURCE}


# ── Botões do aviso do dia ────────────────────────────────────────────────────

def test_botoes_do_aviso_do_dia_tem_handler():
    assert set(BUTTON_HANDLERS) == {REF_TYPE, DAY_REF_TYPE}


def test_ver_detalhes_no_aviso_do_dia(db, ej):
    enqueue_notices(db, HearingNoticePlanner(ej).plan_day(NOW), now=NOW)
    notice = db.query(HearingNotice).filter_by(condo_id=JARDIM).one()
    msg = db.get(OutboxMessage, notice.outbox_message_id)
    msg.status, msg.wamid, msg.sent_at = OutboxStatus.SENT, "wamid.DIA", NOW
    db.commit()

    event = MessageEvent(wamid="wamid.IN", sender=msg.recipient, kind="button", timestamp=NOW,
                         text="Ver detalhes", button_payload="Ver detalhes", context_wamid="wamid.DIA")
    WebhookHandler(BUTTON_HANDLERS).handle(db, WebhookBatch(messages=[event]), now=NOW)

    [reply] = db.query(OutboxMessage).filter_by(kind="text").all()
    assert reply.text.startswith("*Audiências de 14/12/2026*")
    assert "08:30" in reply.text and "14:00" in reply.text


def test_falar_com_o_escritorio_no_aviso_do_dia(db, ej):
    enqueue_notices(db, HearingNoticePlanner(ej).plan_day(NOW), now=NOW)
    notice = db.query(HearingNotice).filter_by(condo_id=JARDIM).one()
    msg = db.get(OutboxMessage, notice.outbox_message_id)
    msg.status, msg.wamid, msg.sent_at = OutboxStatus.SENT, "wamid.DIA", NOW
    db.commit()

    event = MessageEvent(wamid="wamid.IN2", sender=msg.recipient, kind="button", timestamp=NOW,
                         text="Falar com o escritório", button_payload="Falar com o escritório",
                         context_wamid="wamid.DIA")
    WebhookHandler(BUTTON_HANDLERS).handle(db, WebhookBatch(messages=[event]), now=NOW)

    [reply] = db.query(OutboxMessage).filter_by(kind="text").all()
    assert reply.text == TALK_REPLY
