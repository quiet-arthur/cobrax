"""
Testes do aviso de audiências ao síndico (src/services/hearings.py).

O EasyJur é substituído por um FakeEasyJur que aplica os mesmos filtros da API
(subprazo, status, intervalo de data) sobre dados fixos. O HTTP do cliente real
é testado em tests/adapters/test_easyjur_client.py. Banco em memória.

Regra testada: só é avisada a audiência que tem a etapa "Comunicar cliente"
ABERTA e com data até hoje; etapas futuras só contam no próprio dia.
"Hoje" = qui 10/12/2026.
"""
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.domain.models import Base, HearingNotice, HearingNoticeStatus, OutboxMessage
from src.services.hearings import (
    DAY_STEPS,
    REF_TYPE,
    STEP_COMUNICAR_CONCILIACAO as CONC,
    TEST_SOURCE,
    STEP_COMUNICAR_INSTRUCAO as INST,
    TEMPLATE_NAME,
    WORKFLOW_CONCILIACAO,
    WORKFLOW_INSTRUCAO,
    HearingNoticePlanner,
    enqueue_notices,
    extract_responsible_names,
    format_plan,
    normalize_name,
    redirect_to_test_recipient,
)
from src import main as cobrax_main


TODAY = datetime.date(2026, 12, 10)
NOW = datetime.datetime(2026, 12, 10, 8, 0)

JARDIM, SEM_CONTATO, PESSOA_FISICA, BOSQUE = 1, 2, 3, 4


def hearing(id_, cliente, data, subtipo=WORKFLOW_CONCILIACAO, hora="00:00", processo=None, status="A"):
    return {"id": id_, "cliente": cliente, "data": data, "subtipo": subtipo, "hora_inicio": hora,
            "processo": processo, "status": status, "id_principal": 0, "local": ""}


def step(id_, principal, cliente, data, subprazo=CONC, status="A"):
    return {"id": id_, "id_principal": principal, "cliente": cliente, "data": data,
            "id_subprazo": subprazo, "status": status}


class FakeEasyJur:
    def __init__(self):
        self.pessoas = {
            JARDIM: {"id": JARDIM, "nome": "CONDOMINIO RESIDENCIAL JARDIM TESTE",
                      "celular": "(67) 90000-1000",
                      "pessoas_vinculada": "JOAO CARLOS PEREIRA SOUZA (síndico)"},
            SEM_CONTATO: {"id": SEM_CONTATO, "nome": "CONDOMINIO RESIDENCIAL SEM CONTATO", "celular": "",
                      "pessoas_vinculada": ""},
            PESSOA_FISICA: {"id": PESSOA_FISICA, "nome": "FULANA DE TAL", "celular": "(67) 90000-3000"},
            BOSQUE: {"id": BOSQUE, "nome": "CONDOMÍNIO RESIDENCIAL BOSQUE TESTE", "celular": "(67) 90000-2000",
                     "pessoas_vinculada": "ANA PAULA MENDES (síndico profissional)"},
        }
        self.search_results = {
            "JOAO CARLOS": [
                {"id": 10, "nome": "JOÃO CARLOS PEREIRA SOUZA", "celular": "(67) 90000-1111"},
                {"id": 11, "nome": "JOAO CARLOS PEREIRA SOUZA ME", "celular": "(67) 3333-3333"},
            ],
            # dois cadastros com o mesmo nome: ambíguo → usa o celular do condomínio
            "ANA PAULA": [
                {"id": 20, "nome": "ANA PAULA MENDES", "celular": "(67) 90000-0001"},
                {"id": 21, "nome": "Ana Paula Mendes", "celular": "(67) 90000-0002"},
            ],
        }
        self.processos = {
            100: {"numero": "0000001-11.2026.8.12.0001", "detalhes_pasta": "Casa 99",
                  "nome_contrario": "BELTRANO DA SILVA", "vara": "7ª VARA DO JUIZADO"},
            101: {"numero": "0000002-22.2025.8.12.0001", "detalhes_pasta": "",
                  "nome_contrario": "CICLANO SOUZA", "vara": "11ª VARA CIVEL"},
        }
        hearings = [
            hearing(1, JARDIM, "2026-12-14", hora="14:30", processo=100),
            hearing(2, JARDIM, "2026-12-14", hora="13:00", processo=101),
            hearing(3, JARDIM, "2026-12-16", hora="13:00"),
            hearing(9, JARDIM, "2026-12-14", hora="10:00"),          # sem etapa: não entra
            hearing(10, JARDIM, "2026-12-14", hora="11:00"),         # etapa concluída
            hearing(11, JARDIM, "2026-12-14", hora="12:00"),         # etapa cancelada
            hearing(12, JARDIM, "2026-12-14", status="S"),           # audiência cancelada
            hearing(13, JARDIM, "2026-12-09"),                       # já passou
            hearing(4, SEM_CONTATO, "2026-12-14", hora="15:00"),          # sem contato
            hearing(5, PESSOA_FISICA, "2026-12-14", hora="14:40"),        # não é condomínio
            hearing(6, BOSQUE, "2026-12-15", hora="14:15"),           # etapa só vence sex 11...
            hearing(7, BOSQUE, "2026-12-15", WORKFLOW_INSTRUCAO, "16:00"),  # ...mas esta vence hoje
        ]
        self.hearings = {h["id"]: h for h in hearings}
        self.steps = [
            step(101, 1, JARDIM, "2026-12-10"),
            step(102, 2, JARDIM, "2026-12-10"),
            step(103, 3, JARDIM, "2026-12-14"),                      # ainda não venceu
            step(110, 10, JARDIM, "2026-12-10", status="C"),
            step(111, 11, JARDIM, "2026-12-10", status="S"),
            step(112, 12, JARDIM, "2026-12-10"),
            step(113, 13, JARDIM, "2026-12-07"),
            step(104, 4, SEM_CONTATO, "2026-12-10"),
            step(105, 5, PESSOA_FISICA, "2026-12-10"),
            step(106, 6, BOSQUE, "2026-12-11"),
            step(107, 7, BOSQUE, "2026-12-10", subprazo=INST),
        ]
        self.agenda_queries: list[dict] = []
        self.agenda_calls: list[int] = []
        self.processo_calls: list[int] = []

    def list_agenda(self, **f):
        self.agenda_queries.append(f)
        return [
            s for s in self.steps
            if s["id_subprazo"] == f["subprazo"] and s["status"] == f["status"]
            and f["data_interna_inicio"] <= s["data"] <= f["data_interna_fim"]
        ]

    def get_agenda(self, agenda_id):
        self.agenda_calls.append(agenda_id)
        return self.hearings.get(agenda_id)

    def get_processo(self, processo_id):
        self.processo_calls.append(processo_id)
        return self.processos.get(processo_id)

    def get_pessoa(self, pessoa_id):
        return self.pessoas.get(pessoa_id)

    def search_pessoas(self, nome):
        return self.search_results.get(nome, [])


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


def by_condo(planned):
    return {p.condo_id: p for p in planned}


# ── Funções puras ─────────────────────────────────────────────────────────────

class TestPessoasVinculadas:
    @pytest.mark.parametrize("texto, esperado", [
        ("JOAO CARLOS PEREIRA SOUZA (síndico)", ["JOAO CARLOS PEREIRA SOUZA"]),
        ("PEDRO HENRIQUE LIMA (síndico profissional)", ["PEDRO HENRIQUE LIMA"]),
        ("MARIA APARECIDA SILVA E COSTA (síndica)", ["MARIA APARECIDA SILVA E COSTA"]),
        ("ADMINISTRADORA EXEMPLO LTDA – CARLOS EDUARDO NUNES (síndico)", ["CARLOS EDUARDO NUNES"]),
        ("CARLOS EDUARDO NUNES (representante legal – Administradora Exemplo)", ["CARLOS EDUARDO NUNES"]),
        ("JOAO DA SILVA (zelador)", []),
        ("", []),
        (None, []),
    ])
    def test_extrai_responsavel(self, texto, esperado):
        assert extract_responsible_names(texto) == esperado

    def test_normalize_name_ignora_acento_e_caixa(self):
        assert normalize_name("José  Conceição") == normalize_name("JOSE CONCEICAO")


# ── Planejamento ──────────────────────────────────────────────────────────────

class TestPlanner:
    def test_consulta_as_duas_etapas_comunicar_abertas(self, ej):
        HearingNoticePlanner(ej).plan(TODAY)
        assert {q["subprazo"] for q in ej.agenda_queries} == {CONC, INST}
        assert all(q["status"] == "A" for q in ej.agenda_queries)

    def test_so_condominios_com_etapa_aberta_vencida(self, ej):
        planned = HearingNoticePlanner(ej).plan(TODAY)
        keys = {(p.condo_id, p.hearing_date.isoformat()) for p in planned}
        assert keys == {(JARDIM, "2026-12-14"), (SEM_CONTATO, "2026-12-14"), (BOSQUE, "2026-12-15")}

    def test_sem_etapa_concluida_cancelada_ou_audiencia_cancelada_nao_entra(self, ej):
        jardim = by_condo(HearingNoticePlanner(ej).plan(TODAY))[JARDIM]
        assert [h.agenda_id for h in jardim.hearings] == [2, 1]      # ordenado por hora
        assert jardim.template_params == ["CONDOMINIO RESIDENCIAL JARDIM TESTE", "14/12/2026", "2"]

    def test_nao_condominio_nem_busca_a_audiencia(self, ej):
        HearingNoticePlanner(ej).plan(TODAY)
        assert 5 not in ej.agenda_calls

    def test_detalhes_vem_do_processo(self, ej):
        jardim = by_condo(HearingNoticePlanner(ej).plan(TODAY))[JARDIM]
        h = next(h for h in jardim.hearings if h.agenda_id == 1)
        assert (h.etapa_id, h.numero_processo, h.unidade) == (101, "0000001-11.2026.8.12.0001", "Casa 99")
        assert (h.parte_contraria, h.hora, h.tipo) == ("BELTRANO DA SILVA", "14:30", "Conciliação")
        assert next(h for h in jardim.hearings if h.agenda_id == 2).unidade is None

    def test_etapa_futura_nao_entra_antes_do_seu_dia(self, ej):
        bosque = by_condo(HearingNoticePlanner(ej).plan(TODAY))[BOSQUE]
        assert [h.agenda_id for h in bosque.hearings] == [7]        # a 6 só vence amanhã
        assert BOSQUE not in {q.get("cliente") for q in ej.agenda_queries}
        assert all(q["data_interna_fim"] == TODAY.isoformat() for q in ej.agenda_queries)

    def test_processo_so_e_buscado_para_avisos_devidos(self, ej):
        ej.hearings[3]["processo"] = 999                  # audiência do dia 16 (etapa não venceu)
        HearingNoticePlanner(ej).plan(TODAY)
        assert 999 not in ej.processo_calls

    def test_destinatario_e_o_cadastro_do_sindico(self, ej):
        r = by_condo(HearingNoticePlanner(ej).plan(TODAY))[JARDIM].recipient
        assert (r.phone, r.source, r.name) == ("5567900001111", "sindico", "JOÃO CARLOS PEREIRA SOUZA")

    def test_sindico_ambiguo_cai_no_celular_do_condominio(self, ej):
        r = by_condo(HearingNoticePlanner(ej).plan(TODAY))[BOSQUE].recipient
        assert (r.phone, r.source) == ("5567900002000", "condominio")

    def test_sem_contato_fica_sem_destinatario(self, ej):
        sem_contato = by_condo(HearingNoticePlanner(ej).plan(TODAY))[SEM_CONTATO]
        assert sem_contato.recipient is None
        assert "sem celular" in sem_contato.skip_reason

    def test_dry_run_lista_quem_nao_sera_avisado(self, ej):
        text = format_plan(HearingNoticePlanner(ej).plan(TODAY))
        assert "CONDOMINIO RESIDENCIAL SEM CONTATO" in text and "NÃO SERÁ AVISADO" in text
        assert "+5567900001111" in text


# ── Gravação ──────────────────────────────────────────────────────────────────

class TestEnqueue:
    def test_enfileira_template_e_grava_aviso(self, db, ej):
        summary = enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)

        assert (summary.queued, summary.skipped) == (2, 1)
        msg = db.query(OutboxMessage).filter_by(recipient="5567900001111").one()
        assert msg.template_name == TEMPLATE_NAME
        assert msg.params == ["CONDOMINIO RESIDENCIAL JARDIM TESTE", "14/12/2026", "2"]
        assert msg.ref_type == REF_TYPE

        notice = db.get(HearingNotice, int(msg.ref_id))
        assert notice.status == HearingNoticeStatus.QUEUED
        assert notice.outbox_message_id == msg.id
        assert [h["agenda_id"] for h in notice.hearings] == [2, 1]   # foto para o "Ver detalhes"

    def test_sem_contato_registra_skipped_sem_outbox(self, db, ej):
        enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)
        sem_contato = db.query(HearingNotice).filter_by(condo_id=SEM_CONTATO).one()
        assert sem_contato.status == HearingNoticeStatus.SKIPPED
        assert sem_contato.outbox_message_id is None
        assert db.query(OutboxMessage).count() == 2

    def test_rodar_de_novo_nao_reenvia(self, db, ej):
        enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)
        summary = enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)
        assert (summary.queued, summary.already_queued) == (0, 2)
        assert db.query(OutboxMessage).count() == 2

    def test_etapas_do_mesmo_dia_saem_num_unico_resumo(self, db, ej):
        # JARDIM: audiências 1 e 2 em 14/12, ambas com etapa vencendo hoje
        enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)

        notices = db.query(HearingNotice).filter_by(condo_id=JARDIM).all()
        assert len(notices) == 1
        assert sorted(h["agenda_id"] for h in notices[0].hearings) == [1, 2]
        msgs = db.query(OutboxMessage).filter_by(recipient="5567900001111").all()
        assert len(msgs) == 1 and msgs[0].params[2] == "2"

    def test_etapa_atrasada_e_a_do_dia_se_juntam_no_mesmo_resumo(self, db, ej):
        # Servidor fora do ar ontem: a etapa de ontem e a de hoje saem juntas
        ej.steps.append(step(114, 14, JARDIM, "2026-12-09"))
        ej.hearings[14] = hearing(14, JARDIM, "2026-12-14", hora="09:00")

        enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)

        [notice] = db.query(HearingNotice).filter_by(condo_id=JARDIM).all()
        assert sorted(h["agenda_id"] for h in notice.hearings) == [1, 2, 14]
        assert notice.send_on == datetime.date(2026, 12, 9)

    def test_mesmo_condominio_em_datas_diferentes_gera_um_resumo_por_data(self, db, ej):
        ej.hearings[3]["data"] = "2026-12-15"
        ej.steps[2]["data"] = "2026-12-10"            # etapa da audiência 3 também vence hoje

        enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)

        dates = sorted(n.hearing_date.isoformat() for n in db.query(HearingNotice).filter_by(condo_id=JARDIM))
        assert dates == ["2026-12-14", "2026-12-15"]

    def test_etapa_do_dia_seguinte_gera_novo_aviso_so_com_o_que_falta(self, db, ej):
        enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)
        tomorrow = TODAY + datetime.timedelta(days=1)

        summary = enqueue_notices(db, HearingNoticePlanner(ej).plan(tomorrow), now=NOW)

        assert summary.queued == 1                                   # só o BOSQUE tem novidade
        notices = db.query(HearingNotice).filter_by(condo_id=BOSQUE).order_by(HearingNotice.id).all()
        assert [[h["agenda_id"] for h in n.hearings] for n in notices] == [[7], [6]]
        second = db.get(OutboxMessage, notices[1].outbox_message_id)
        assert second.params[2] == "1"                               # conta só a audiência nova

    def test_skipped_vira_queued_quando_o_contato_aparece(self, db, ej):
        enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)
        ej.pessoas[SEM_CONTATO]["celular"] = "(67) 98888-7777"

        summary = enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)

        assert summary.queued == 1
        sem_contato = db.query(HearingNotice).filter_by(condo_id=SEM_CONTATO).one()
        assert sem_contato.status == HearingNoticeStatus.QUEUED
        assert sem_contato.recipient == "5567988887777"


# ── Modo de teste (tudo para um número só) ────────────────────────────────────

TEST_PHONE = "5567900009999"


def plan_test_mode(ej, day=TODAY):
    planned = HearingNoticePlanner(ej).plan(day)
    redirect_to_test_recipient(planned, TEST_PHONE)
    return planned


class TestModoTeste:
    def test_todos_os_avisos_vao_para_o_numero_de_teste(self, db, ej):
        summary = enqueue_notices(db, plan_test_mode(ej), now=NOW)

        # inclusive o condomínio sem contato, que no modo real seria pulado
        assert (summary.queued, summary.skipped) == (3, 0)
        assert {m.recipient for m in db.query(OutboxMessage)} == {TEST_PHONE}
        jardim = db.query(HearingNotice).filter_by(condo_id=JARDIM).one()
        assert jardim.recipient_source == TEST_SOURCE
        assert jardim.recipient_name == "[teste] seria: JOÃO CARLOS PEREIRA SOUZA (sindico)"
        sem_contato = db.query(HearingNotice).filter_by(condo_id=SEM_CONTATO).one()
        assert sem_contato.recipient_name.startswith("[teste] seria: ninguém:")

    def test_rodar_de_novo_em_teste_nao_reenvia(self, db, ej):
        enqueue_notices(db, plan_test_mode(ej), now=NOW)
        summary = enqueue_notices(db, plan_test_mode(ej), now=NOW)
        assert (summary.queued, summary.already_queued) == (0, 3)

    def test_o_que_foi_so_para_teste_ainda_vai_ao_sindico_no_modo_real(self, db, ej):
        enqueue_notices(db, plan_test_mode(ej), now=NOW)

        summary = enqueue_notices(db, HearingNoticePlanner(ej).plan(TODAY), now=NOW)

        assert (summary.queued, summary.skipped) == (2, 1)
        real = db.query(OutboxMessage).filter(OutboxMessage.recipient != TEST_PHONE).all()
        assert sorted(m.recipient for m in real) == ["5567900001111", "5567900002000"]


class _FakeEasyJurClient:
    """Substitui o EasyJurClient (context manager) de src.main pelo fake."""

    def __init__(self, fake):
        self.fake = fake
        self.opened = 0

    def __call__(self, *args, **kwargs):
        self.opened += 1
        return self

    def __enter__(self):
        return self.fake

    def __exit__(self, *exc):
        return False


class TestRunHearingsDestino:
    """Falha fechada: sem destino configurado, nada vai para síndico nenhum."""

    @pytest.fixture()
    def client(self, monkeypatch, ej):
        fake = _FakeEasyJurClient(ej)
        monkeypatch.setattr(cobrax_main, "EasyJurClient", fake)
        monkeypatch.setitem(cobrax_main.EASYJUR_CONFIG, "api_token", "token-falso")
        monkeypatch.setitem(cobrax_main.HEARINGS_CONFIG, "easyjur_writeback", False)   # independe do .env local
        return fake

    def test_sem_destino_configurado_nao_enfileira(self, db, client):
        ok = cobrax_main.run_hearings(db, today=TODAY, test_recipient="", send_to_sindicos=False)
        assert ok is False
        assert client.opened == 0                     # nem consulta o EasyJur
        assert db.query(OutboxMessage).count() == 0

    def test_numero_de_teste_invalido_nao_cai_para_os_sindicos(self, db, client):
        ok = cobrax_main.run_hearings(db, today=TODAY, test_recipient="123", send_to_sindicos=True)
        assert ok is False
        assert db.query(OutboxMessage).count() == 0

    def test_numero_de_teste_tem_prioridade_sobre_o_envio_real(self, db, client):
        ok = cobrax_main.run_hearings(
            db, today=TODAY, test_recipient="(67) 90000-9999", send_to_sindicos=True,
        )
        assert ok is True
        assert {m.recipient for m in db.query(OutboxMessage)} == {TEST_PHONE}

    def test_modo_real_explicito_envia_aos_sindicos(self, db, client):
        ok = cobrax_main.run_hearings(db, today=TODAY, test_recipient="", send_to_sindicos=True)
        assert ok is True
        assert TEST_PHONE not in {m.recipient for m in db.query(OutboxMessage)}
        assert db.query(OutboxMessage).count() == 2

    def test_dry_run_sem_destino_so_mostra_o_plano(self, db, client, capsys):
        ok = cobrax_main.run_hearings(db, dry_run=True, today=TODAY, test_recipient="", send_to_sindicos=False)
        assert ok is True
        assert "destino NÃO configurado" in capsys.readouterr().out
        assert db.query(OutboxMessage).count() == 0


class TestRunHearingsDiaEWriteback:
    """Integração do main: aviso do dia (--hearings-day) e write-back no fim de cada execução."""

    @pytest.fixture()
    def client(self, monkeypatch, ej):
        fake = _FakeEasyJurClient(ej)
        monkeypatch.setattr(cobrax_main, "EasyJurClient", fake)
        monkeypatch.setitem(cobrax_main.EASYJUR_CONFIG, "api_token", "token-falso")
        return fake

    @pytest.fixture()
    def writebacks(self, monkeypatch) -> list[dict]:
        calls: list[dict] = []

        class SpyReconciler:
            def __init__(self, easyjur, *, enabled):
                calls.append({"enabled": enabled})

            def run(self, db, now=None):
                calls[-1]["ran"] = True

        monkeypatch.setattr(cobrax_main, "WritebackReconciler", SpyReconciler)
        return calls

    def test_aviso_do_dia_le_so_as_etapas_do_dia(self, db, client, ej, writebacks):
        ok = cobrax_main.run_hearings(
            db, day=True, now=datetime.datetime(2026, 12, 10, 7, 0), test_recipient="(67) 90000-9999",
        )
        assert ok is True
        assert {q["subprazo"] for q in ej.agenda_queries} == set(DAY_STEPS)

    def test_write_back_roda_depois_de_enfileirar_com_o_interruptor_do_env(self, db, client, writebacks):
        cobrax_main.run_hearings(
            db, today=TODAY, test_recipient="(67) 90000-9999", easyjur_writeback=True,
        )
        assert writebacks == [{"enabled": True, "ran": True}]

    def test_write_back_desligado_por_padrao(self, db, client, writebacks, monkeypatch):
        monkeypatch.setitem(cobrax_main.HEARINGS_CONFIG, "easyjur_writeback", False)
        cobrax_main.run_hearings(db, today=TODAY, test_recipient="(67) 90000-9999")
        assert writebacks[0]["enabled"] is False

    def test_dry_run_nao_roda_write_back(self, db, client, writebacks):
        cobrax_main.run_hearings(db, dry_run=True, today=TODAY, test_recipient="", send_to_sindicos=False)
        assert writebacks == []
