"""
Testes do write-back no EasyJur (src/services/easyjur_writeback.py).

O Cobrax devolve ao EasyJur o resultado de cada aviso, na etapa "Comunicar
cliente" que o disparou: (1) no resumo, (2) no aviso do dia.

Regras (decididas com o usuário em 02/12/2026):
  - LIDO → conclui a etapa (status C) e anota envio + leitura na resolução.
  - ENTREGUE e NÃO lido até o horário da audiência → anota "leitura não
    confirmada" e a etapa fica ABERTA (alguém do escritório decide).
    Antes do horário, espera (não escreve nada).
  - FALHA no envio → anota e a etapa fica aberta.
  - PULADO (sem contato) → anota o motivo e a etapa fica aberta; só regrava
    se o motivo mudar.
  - A resolução é ACRESCENTADA: o que o escritório escreveu à mão nunca se perde.
  - Etapa que não está mais aberta no EasyJur (concluída/cancelada à mão) não é tocada.
  - Modo teste (aviso foi para o número de teste) → não escreve NADA.
  - Interruptor geral desligado → não escreve nada.
  - Erro do EasyJur numa etapa não impede as outras; a que falhou é tentada de novo
    na próxima execução. Cada anotação é feita uma única vez (idempotente).

O EasyJur é um fake em memória; o HTTP real fica em tests/adapters.
"""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.adapters.easyjur_client import EasyJurError
from src.domain.models import (
    Base,
    HearingNotice,
    HearingNoticeKind,
    HearingNoticeStatus,
    OutboxMessage,
    OutboxStatus,
)
from src.services.easyjur_writeback import WritebackReconciler


HEARING_DATE = datetime.date(2026, 12, 14)
SENT = datetime.datetime(2026, 12, 7, 8, 0)
DELIVERED = datetime.datetime(2026, 12, 7, 8, 1)
READ = datetime.datetime(2026, 12, 7, 8, 15)
BEFORE_HEARING = datetime.datetime(2026, 12, 10, 12, 0)


class FakeEasyJur:
    """Etapas em memória; `update_agenda` faz atualização parcial, como a API (PUT /agenda/{id})."""

    def __init__(self):
        self.steps: dict[int, dict] = {}
        self.updates: list[tuple[int, dict]] = []
        self.fail_on: set[int] = set()

    def add_step(self, etapa_id: int, *, status: str = "A", resolucao: str = "") -> None:
        self.steps[etapa_id] = {"id": etapa_id, "status": status, "resolucao": resolucao, "id_principal": 1}

    def get_agenda(self, agenda_id: int) -> dict | None:
        step = self.steps.get(agenda_id)
        return dict(step) if step else None

    def update_agenda(self, agenda_id: int, **fields) -> dict:
        if agenda_id in self.fail_on:
            raise EasyJurError("Erro 503 no EasyJur", status_code=503)
        self.updates.append((agenda_id, fields))
        self.steps[agenda_id].update(fields)
        return dict(self.steps[agenda_id])

    def updated_ids(self) -> list[int]:
        return [i for i, _ in self.updates]


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def ej() -> FakeEasyJur:
    fake = FakeEasyJur()
    for etapa_id in (101, 102):
        fake.add_step(etapa_id)
    return fake


def make_notice(
    db: Session,
    *,
    outbox_status: str | None = OutboxStatus.READ,
    kind: str = HearingNoticeKind.SUMMARY,
    hearings: list[tuple[int, int, str | None]] = ((1, 101, "13:00"), (2, 102, "14:30")),
    recipient_source: str = "sindico",
    skip_reason: str | None = None,
    last_error: str | None = None,
) -> HearingNotice:
    """Aviso + mensagem no outbox. hearings = (agenda_id, etapa_id, hora)."""
    skipped = outbox_status is None
    notice = HearingNotice(
        kind=kind, condo_id=1, condo_name="CONDOMINIO RESIDENCIAL JARDIM TESTE",
        hearing_date=HEARING_DATE, send_on=datetime.date(2026, 12, 7),
        status=HearingNoticeStatus.SKIPPED if skipped else HearingNoticeStatus.QUEUED,
        skip_reason=skip_reason,
        recipient=None if skipped else "5567900001000",
        recipient_name=None if skipped else "JOAO CARLOS PEREIRA SOUZA",
        recipient_source=None if skipped else recipient_source,
        hearings=[{"agenda_id": a, "etapa_id": e, "hora": h} for a, e, h in hearings],
        created_at=SENT, updated_at=SENT,
    )
    db.add(notice)
    db.flush()
    if not skipped:
        msg = OutboxMessage(
            recipient="5567900001000", kind="template", template_name="aviso_audiencias_resumo_v1",
            ref_type="hearing_summary", ref_id=str(notice.id), status=outbox_status,
            created_at=SENT, sent_at=SENT, last_error=last_error,
            delivered_at=DELIVERED if outbox_status in (OutboxStatus.DELIVERED, OutboxStatus.READ) else None,
            read_at=READ if outbox_status == OutboxStatus.READ else None,
            failed_at=SENT if outbox_status == OutboxStatus.FAILED else None,
        )
        db.add(msg)
        db.flush()
        notice.outbox_message_id = msg.id
    db.commit()
    return notice


def run(db, ej, now=BEFORE_HEARING, enabled=True):
    return WritebackReconciler(ej, enabled=enabled).run(db, now=now)


# ── Lido → conclui ────────────────────────────────────────────────────────────

def test_lido_conclui_todas_as_etapas_do_aviso(db, ej):
    make_notice(db)
    summary = run(db, ej)

    assert summary.concluded == 2
    for etapa_id in (101, 102):
        step = ej.steps[etapa_id]
        assert step["status"] == "C"
        assert "Cobrax" in step["resolucao"]
        assert "07/12/2026 08:00" in step["resolucao"]                 # enviado
        assert "lido em 07/12/2026 08:15" in step["resolucao"]


def test_resolucao_manual_e_preservada(db, ej):
    ej.steps[101]["resolucao"] = "<p>Liguei para o síndico também.</p>"
    make_notice(db)
    run(db, ej)

    resolucao = ej.steps[101]["resolucao"]
    assert resolucao.startswith("<p>Liguei para o síndico também.</p>")
    assert "lido em" in resolucao


def test_lido_e_idempotente(db, ej):
    make_notice(db)
    run(db, ej)
    second = run(db, ej)

    assert ej.updated_ids() == [101, 102]
    assert second.concluded == 0


def test_aviso_do_dia_conclui_as_etapas_2(db, ej):
    ej.add_step(201)
    make_notice(db, kind=HearingNoticeKind.DAY, hearings=[(1, 201, "13:00")])
    run(db, ej)
    assert ej.steps[201]["status"] == "C"


# ── Entregue, não lido ────────────────────────────────────────────────────────

def test_entregue_nao_lido_antes_da_audiencia_espera(db, ej):
    make_notice(db, outbox_status=OutboxStatus.DELIVERED)
    run(db, ej, now=BEFORE_HEARING)
    assert ej.updates == []


def test_entregue_nao_lido_apos_o_horario_anota_e_fica_aberta(db, ej):
    make_notice(db, outbox_status=OutboxStatus.DELIVERED)
    summary = run(db, ej, now=datetime.datetime(2026, 12, 14, 15, 0))

    assert summary.noted == 2
    for etapa_id in (101, 102):
        step = ej.steps[etapa_id]
        assert step["status"] == "A"                                  # NÃO conclui
        assert "leitura não confirmada" in step["resolucao"]
        assert "entregue em 07/12/2026 08:01" in step["resolucao"]


def test_prazo_e_o_horario_de_cada_audiencia(db, ej):
    """No mesmo aviso, a audiência das 13:00 já passou às 13:30; a das 14:30 ainda não."""
    make_notice(db, outbox_status=OutboxStatus.DELIVERED)
    run(db, ej, now=datetime.datetime(2026, 12, 14, 13, 30))
    assert ej.updated_ids() == [101]


def test_audiencia_sem_horario_espera_o_fim_do_dia(db, ej):
    make_notice(db, outbox_status=OutboxStatus.DELIVERED, hearings=[(1, 101, None)])
    run(db, ej, now=datetime.datetime(2026, 12, 14, 18, 0))
    assert ej.updates == []
    run(db, ej, now=datetime.datetime(2026, 12, 15, 0, 1))
    assert ej.updated_ids() == [101]


def test_lido_depois_da_anotacao_conclui_e_acrescenta(db, ej):
    notice = make_notice(db, outbox_status=OutboxStatus.DELIVERED, hearings=[(1, 101, "13:00")])
    run(db, ej, now=datetime.datetime(2026, 12, 14, 15, 0))

    msg = db.get(OutboxMessage, notice.outbox_message_id)
    msg.status, msg.read_at = OutboxStatus.READ, datetime.datetime(2026, 12, 14, 16, 0)
    db.commit()
    run(db, ej, now=datetime.datetime(2026, 12, 14, 16, 5))

    step = ej.steps[101]
    assert step["status"] == "C"
    assert "leitura não confirmada" in step["resolucao"]               # anotação anterior fica
    assert "lido em 14/12/2026 16:00" in step["resolucao"]


# ── Falha e pulado ────────────────────────────────────────────────────────────

def test_falha_no_envio_anota_e_fica_aberta(db, ej):
    make_notice(db, outbox_status=OutboxStatus.FAILED, last_error="131026: número sem WhatsApp")
    summary = run(db, ej)

    assert summary.noted == 2
    assert ej.steps[101]["status"] == "A"
    assert "não foi entregue" in ej.steps[101]["resolucao"]


def test_pulado_anota_o_motivo_e_fica_aberta(db, ej):
    make_notice(db, outbox_status=None, skip_reason="sem celular do síndico nem do condomínio no EasyJur")
    run(db, ej)

    step = ej.steps[101]
    assert step["status"] == "A"
    assert "não enviou" in step["resolucao"]
    assert "sem celular do síndico nem do condomínio no EasyJur" in step["resolucao"]


def test_pulado_com_o_mesmo_motivo_nao_regrava(db, ej):
    make_notice(db, outbox_status=None, skip_reason="sem celular")
    run(db, ej)
    run(db, ej)
    assert ej.updated_ids() == [101, 102]


def test_pulado_com_motivo_novo_regrava(db, ej):
    notice = make_notice(db, outbox_status=None, skip_reason="sem celular")
    run(db, ej)
    notice.skip_reason = "síndico com dois cadastros no EasyJur"
    db.commit()
    run(db, ej)

    assert ej.updated_ids() == [101, 102, 101, 102]
    assert "dois cadastros" in ej.steps[101]["resolucao"]


@pytest.mark.parametrize("status", [OutboxStatus.PENDING, OutboxStatus.SENDING, OutboxStatus.SENT])
def test_envio_em_andamento_nao_escreve(db, ej, status):
    make_notice(db, outbox_status=status)
    run(db, ej, now=datetime.datetime(2026, 12, 15, 9, 0))
    assert ej.updates == []


# ── Travas de segurança ───────────────────────────────────────────────────────

def test_modo_teste_nao_escreve_nada(db, ej):
    make_notice(db, recipient_source="teste")
    run(db, ej)
    assert ej.updates == []


def test_interruptor_desligado_nao_escreve_nada(db, ej):
    make_notice(db)
    run(db, ej, enabled=False)
    assert ej.updates == []


@pytest.mark.parametrize("status", ["C", "S"])
def test_etapa_ja_fechada_no_easyjur_nao_e_tocada(db, ej, status):
    ej.steps[101]["status"] = status
    make_notice(db)
    run(db, ej)
    assert ej.updated_ids() == [102]


def test_etapa_apagada_no_easyjur_nao_quebra(db, ej):
    del ej.steps[101]
    make_notice(db)
    run(db, ej)
    assert ej.updated_ids() == [102]


def test_erro_do_easyjur_nao_para_as_outras_e_tenta_de_novo(db, ej):
    ej.fail_on = {101}
    make_notice(db)
    first = run(db, ej)

    assert first.errors == 1 and first.concluded == 1
    assert ej.updated_ids() == [102]

    ej.fail_on = set()
    run(db, ej)
    assert ej.updated_ids() == [102, 101]                              # 102 não é regravada


def test_pulado_e_depois_enviado_e_lido_conclui_e_mantem_o_historico(db, ej):
    """O escritório cadastra o celular depois: o aviso sai, é lido, e a anotação do skip fica."""
    notice = make_notice(db, outbox_status=None, skip_reason="sem celular", hearings=[(1, 101, "13:00")])
    run(db, ej)

    msg = OutboxMessage(
        recipient="5567900001000", kind="template", template_name="aviso_audiencias_resumo_v1",
        ref_type="hearing_summary", ref_id=str(notice.id), status=OutboxStatus.READ,
        created_at=SENT, sent_at=SENT, delivered_at=DELIVERED, read_at=READ,
    )
    db.add(msg)
    db.flush()
    notice.status, notice.skip_reason = HearingNoticeStatus.QUEUED, None
    notice.recipient, notice.recipient_source, notice.outbox_message_id = "5567900001000", "sindico", msg.id
    db.commit()
    run(db, ej)

    step = ej.steps[101]
    assert step["status"] == "C"
    assert "sem celular" in step["resolucao"]                          # histórico do skip
    assert "lido em 07/12/2026 08:15" in step["resolucao"]
