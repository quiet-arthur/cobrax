"""
Aviso de audiências ao síndico
------------------------------
Produtor do outbox: lê as audiências abertas na agenda do EasyJur e, para cada
condomínio com audiência(s) numa data, enfileira o template aprovado
`aviso_audiencias_resumo_v1` para o síndico:

    {{1}} = condomínio, {{2}} = data (dd/mm/aaaa), {{3}} = quantidade de audiências
    botões: "Ver detalhes" / "Falar com o escritório"

Regras (definidas com o escritório em 29/11/2026):
  - Gatilho: a etapa "Comunicar cliente" do workflow da audiência, ABERTA e com
    data até hoje. É o escritório que controla a agenda: sem a etapa (ou com
    ela concluída/cancelada) a audiência NÃO é avisada; mudar a data da etapa
    muda o dia do aviso.
  - Dados: vêm do item PRINCIPAL da agenda (data/hora da audiência) e do
    processo (número, unidade, parte contrária, vara). A audiência precisa
    estar aberta e no futuro.
  - Só condomínios. Clientes pessoa física/empresa ficam de fora (por ora).
  - Destinatário: o síndico listado em "pessoas vinculadas" do condomínio,
    pelo celular do PRÓPRIO cadastro dele (nome idêntico, sem ambiguidade);
    na falta, o celular do cadastro do condomínio; sem nenhum, o aviso fica
    registrado como `skipped` e é reavaliado na próxima execução.
  - Cada audiência é avisada uma única vez (idempotente: rodar de novo não
    reenvia). Audiências do mesmo condomínio e data cujas etapas vencem no
    mesmo dia saem num só resumo; se vencem em dias diferentes, cada dia gera
    o seu resumo, só com as audiências ainda não avisadas.
"""
import datetime
import logging
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from collections.abc import Callable
from typing import Protocol

from sqlalchemy.orm import Session

from src.domain.models import HearingNotice, HearingNoticeKind, HearingNoticeStatus
from src.repositories import hearing_notices as notices_repo
from src.repositories import outbox as outbox_repo
from src.services.notifier import _normalize_phone


logger = logging.getLogger(__name__)

# ── Regras de negócio ─────────────────────────────────────────────────────────

WORKFLOW_CONCILIACAO: int = 151975       # "AUDIÊNCIA DE CONCILIAÇÃO"
WORKFLOW_INSTRUCAO: int = 152187         # "AUDIÊNCIA DE INSTRUÇÃO E JULGAMENTO"

# Etapa "Comunicar cliente" de cada workflow (id_subprazo no EasyJur).
# O prazo (2 dias úteis na conciliação, 3 na instrução) é configurado no
# próprio workflow: o EasyJur já grava a etapa com a data certa.
STEP_COMUNICAR_CONCILIACAO: int = 247301
STEP_COMUNICAR_INSTRUCAO: int = 229760
COMMUNICATE_STEPS: tuple[int, ...] = (STEP_COMUNICAR_CONCILIACAO, STEP_COMUNICAR_INSTRUCAO)

# Etapa "Comunicar cliente 2)" (prazo 0 = dia da audiência) de cada workflow:
# dispara o aviso do DIA. Independe da etapa (1) — as duas nascem juntas.
STEP_DIA_CONCILIACAO: int = 256463
STEP_DIA_INSTRUCAO: int = 256464
DAY_STEPS: tuple[int, ...] = (STEP_DIA_CONCILIACAO, STEP_DIA_INSTRUCAO)

HEARING_KIND_LABEL: dict[int, str] = {
    WORKFLOW_CONCILIACAO: "Conciliação",
    WORKFLOW_INSTRUCAO: "Instrução e julgamento",
}

# Etapas vencidas há até N dias ainda são avisadas (servidor fora do ar num
# dia, por ex.), desde que a audiência ainda não tenha acontecido. Etapas com
# data futura NUNCA são lidas: cada audiência só é avisada no dia da própria
# etapa, o que reduz o risco de avisar algo que o escritório ainda vai cancelar.
CATCH_UP_DAYS: int = 7

# Modo de teste: TODOS os avisos vão para um único número (configurado em
# HEARINGS_TEST_RECIPIENT) em vez do síndico. O destinatário real continua sendo
# resolvido no EasyJur e fica anotado no aviso, para conferir antes de ligar
# o envio de verdade. Avisos de teste e reais têm idempotência SEPARADA: o que
# foi para o número de teste ainda será enviado ao síndico quando o modo real
# for ligado (se a etapa ainda estiver dentro do CATCH_UP_DAYS).
TEST_SOURCE: str = "teste"

TEMPLATE_NAME: str = "aviso_audiencias_resumo_v1"
TEMPLATE_LANGUAGE: str = "pt_BR"
REF_TYPE: str = "hearing_summary"

# Aviso do dia: mesmos parâmetros e botões do resumo ({{1}} condomínio,
# {{2}} data, {{3}} quantidade). Template precisa estar aprovado como UTILITY.
DAY_TEMPLATE_NAME: str = "aviso_audiencias_dia_v1"
DAY_REF_TYPE: str = "hearing_day"

_TEMPLATE_BY_KIND: dict[str, tuple[str, str]] = {
    HearingNoticeKind.SUMMARY: (TEMPLATE_NAME, REF_TYPE),
    HearingNoticeKind.DAY: (DAY_TEMPLATE_NAME, DAY_REF_TYPE),
}

# Papéis em "pessoas vinculadas" que contam como responsável pelo condomínio
_RESPONSIBLE_ROLES: tuple[str, ...] = ("SINDIC", "REPRESENTANTE")


# ── Tipos ─────────────────────────────────────────────────────────────────────

class EasyJurReader(Protocol):
    """O que este serviço usa do EasyJurClient (facilita testar com um fake)."""

    def list_agenda(self, **filters) -> list[dict]: ...
    def get_agenda(self, agenda_id: int) -> dict | None: ...
    def get_processo(self, processo_id: int) -> dict | None: ...
    def get_pessoa(self, pessoa_id: int) -> dict | None: ...
    def search_pessoas(self, nome: str) -> list[dict]: ...


@dataclass
class HearingDetail:
    """Uma audiência, com o que o síndico precisa saber (vai no "Ver detalhes")."""
    agenda_id: int                    # item principal (a audiência)
    etapa_id: int                     # etapa "Comunicar cliente" que disparou o aviso
    tipo: str
    hora: str | None                  # "HH:MM"; None quando a agenda está com 00:00
    processo_id: int | None
    numero_processo: str | None
    unidade: str | None               # "detalhes da pasta" do processo
    parte_contraria: str | None
    vara: str | None
    local: str | None


@dataclass
class Recipient:
    phone: str
    name: str | None
    source: str                       # "sindico" | "condominio" | "teste"


@dataclass
class PlannedNotice:
    condo_id: int
    condo_name: str
    hearing_date: datetime.date
    send_on: datetime.date
    hearings: list[HearingDetail] = field(default_factory=list)
    recipient: Recipient | None = None
    skip_reason: str | None = None
    kind: str = HearingNoticeKind.SUMMARY

    @property
    def template_params(self) -> list[str]:
        return template_params(self.condo_name, self.hearing_date, len(self.hearings))


@dataclass
class EnqueueSummary:
    queued: int = 0
    already_queued: int = 0
    skipped: int = 0


# ── Funções puras ─────────────────────────────────────────────────────────────

def template_params(condo_name: str, hearing_date: datetime.date, count: int) -> list[str]:
    """{{1}} condomínio, {{2}} data, {{3}} quantidade de audiências."""
    return [condo_name, hearing_date.strftime("%d/%m/%Y"), str(count)]


def normalize_name(name: str | None) -> str:
    """Maiúsculas, sem acento e com espaços simples — para comparar nomes."""
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text).strip().upper()


def is_condominium(pessoa: dict) -> bool:
    return "CONDOMINIO" in normalize_name(pessoa.get("nome"))


def extract_responsible_names(pessoas_vinculada: str | None) -> list[str]:
    """
    Nomes de síndico/representante no texto de "pessoas vinculadas".

    A API devolve esse campo só como texto, por exemplo:
      "JOAO CARLOS PEREIRA SOUZA (síndico)"
      "ADMINISTRADORA EXEMPLO LTDA – CARLOS EDUARDO NUNES (síndico)"
      "CARLOS EDUARDO NUNES (representante legal – Administradora Exemplo)"
    """
    names: list[str] = []
    for entry in re.split(r"[;\n]", pessoas_vinculada or ""):
        match = re.match(r"\s*(?P<name>[^(]+?)\s*\((?P<role>[^)]*)\)", entry)
        if not match or not any(r in normalize_name(match["role"]) for r in _RESPONSIBLE_ROLES):
            continue
        # "EMPRESA – PESSOA": o responsável é a pessoa, depois do último travessão
        name = re.split(r"\s+[–—-]\s+", match["name"])[-1].strip()
        if name:
            names.append(name)
    return names


def format_hour(hora: str | None) -> str | None:
    if not hora or hora.startswith("00:00"):
        return None
    return hora[:5]


# ── Coleta (EasyJur → PlannedNotice) ──────────────────────────────────────────

class HearingNoticePlanner:
    """Monta os avisos devidos hoje. Só lê do EasyJur; não grava nada."""

    def __init__(self, easyjur: EasyJurReader):
        self.ej = easyjur
        self._pessoas: dict[int, dict | None] = {}
        self._recipients: dict[int, Recipient | None] = {}

    def plan(self, today: datetime.date) -> list[PlannedNotice]:
        """Resumos (aviso 1): etapas "Comunicar cliente" vencidas até hoje, audiência no futuro."""
        return self._plan(
            COMMUNICATE_STEPS,
            first_day=today - datetime.timedelta(days=CATCH_UP_DAYS),
            last_day=today,
            kind=HearingNoticeKind.SUMMARY,
            keep=lambda hearing_date, hora: hearing_date > today,     # já aconteceu (ou é hoje): não
        )

    def plan_day(self, now: datetime.datetime) -> list[PlannedNotice]:
        """
        Avisos do dia (aviso 2): etapas "Comunicar cliente 2)" com data de HOJE
        (sem recuperação de dias anteriores: "hoje" não serve em outro dia) e
        audiência hoje, ainda por acontecer. Sem horário (00:00) entra.
        """
        today, clock = now.date(), now.strftime("%H:%M")
        return self._plan(
            DAY_STEPS,
            first_day=today,
            last_day=today,
            kind=HearingNoticeKind.DAY,
            keep=lambda hearing_date, hora: hearing_date == today and (hora is None or hora > clock),
        )

    def _plan(
        self,
        step_ids: tuple[int, ...],
        *,
        first_day: datetime.date,
        last_day: datetime.date,
        kind: str,
        keep: Callable[[datetime.date, str | None], bool],
    ) -> list[PlannedNotice]:
        steps: list[dict] = []
        for step_id in step_ids:
            steps += self.ej.list_agenda(
                subprazo=step_id,
                status="A",                           # concluída/cancelada: não avisa
                data_interna_inicio=first_day.isoformat(),
                data_interna_fim=last_day.isoformat(),
            )

        groups: dict[tuple[int, datetime.date], PlannedNotice] = {}
        items_by_group: dict[tuple[int, datetime.date], list[tuple[dict, dict]]] = {}
        seen_hearings: set[int] = set()
        for step in steps:
            # A etapa já traz o cliente: descarta não-condomínios antes de buscar a audiência
            step_client = self._pessoa(step["cliente"]) if step.get("cliente") else None
            if step_client is None or not is_condominium(step_client):
                continue
            hearing = self.ej.get_agenda(step["id_principal"]) if step.get("id_principal") else None
            if hearing is None or hearing.get("status") != "A" or not hearing.get("cliente"):
                continue
            if hearing["id"] in seen_hearings:
                continue                              # duas etapas abertas na mesma audiência
            try:
                hearing_date = datetime.date.fromisoformat(hearing["data"])
                step_date = datetime.date.fromisoformat(step["data"])
            except (KeyError, TypeError, ValueError):
                logger.warning(f"[Audiências] Agenda {hearing.get('id')} sem data válida; ignorada.")
                continue
            if not keep(hearing_date, format_hour(hearing.get("hora_inicio"))):
                continue

            condo = self._pessoa(hearing["cliente"])
            if condo is None or not is_condominium(condo):
                continue                              # cliente não é condomínio: fora do escopo

            seen_hearings.add(hearing["id"])
            key = (hearing["cliente"], hearing_date)
            notice = groups.get(key)
            if notice is None:
                notice = groups[key] = PlannedNotice(
                    condo_id=hearing["cliente"],
                    condo_name=condo.get("nome") or hearing.get("nome_cliente") or "",
                    hearing_date=hearing_date,
                    send_on=step_date,
                    kind=kind,
                )
            notice.send_on = min(notice.send_on, step_date)
            items_by_group.setdefault(key, []).append((hearing, step))

        planned = sorted(groups.values(), key=lambda n: (n.hearing_date, n.condo_name))
        for notice in planned:
            pairs = items_by_group[(notice.condo_id, notice.hearing_date)]
            notice.hearings = [self._detail(h, st) for h, st in pairs]
            notice.hearings.sort(key=lambda h: (h.hora or "99:99", h.agenda_id))
            notice.recipient = self._recipient(notice.condo_id)
            if notice.recipient is None:
                notice.skip_reason = "sem celular do síndico nem do condomínio no EasyJur"
        return planned

    # ── internos ──────────────────────────────────────────────────────────────

    def _pessoa(self, pessoa_id: int) -> dict | None:
        if pessoa_id not in self._pessoas:
            self._pessoas[pessoa_id] = self.ej.get_pessoa(pessoa_id)
        return self._pessoas[pessoa_id]

    def _detail(self, item: dict, step: dict) -> HearingDetail:
        processo = self.ej.get_processo(item["processo"]) if item.get("processo") else None
        processo = processo or {}
        return HearingDetail(
            agenda_id=item["id"],
            etapa_id=step["id"],
            tipo=HEARING_KIND_LABEL.get(item.get("subtipo"), "Audiência"),
            hora=format_hour(item.get("hora_inicio")),
            processo_id=item.get("processo"),
            numero_processo=processo.get("numero") or None,
            unidade=(processo.get("detalhes_pasta") or "").strip() or None,
            parte_contraria=processo.get("nome_contrario") or item.get("nome_contrario") or None,
            vara=processo.get("vara") or None,
            local=(item.get("local") or "").strip() or None,
        )

    def _recipient(self, condo_id: int) -> Recipient | None:
        if condo_id in self._recipients:
            return self._recipients[condo_id]
        condo = self._pessoa(condo_id) or {}
        names = extract_responsible_names(condo.get("pessoas_vinculada"))

        recipient: Recipient | None = None
        for name in names:
            target = normalize_name(name)
            # A busca do EasyJur diferencia acento ("CONCEICAO" não acha "CONCEIÇÃO"): busca pelos
            # dois primeiros nomes e compara o nome completo sem acento aqui.
            query = " ".join(name.split()[:2])
            matches = [p for p in self.ej.search_pessoas(query) if normalize_name(p.get("nome")) == target]
            if len(matches) != 1:
                if len(matches) > 1:
                    logger.warning(f"[Audiências] Síndico '{name}' tem {len(matches)} cadastros; ignorando.")
                continue
            phone = _normalize_phone(matches[0].get("celular") or "")
            if phone:
                recipient = Recipient(phone=phone, name=matches[0].get("nome"), source="sindico")
                break

        if recipient is None:
            phone = _normalize_phone(condo.get("celular") or "")
            if phone:
                name = names[0] if names else (condo.get("contato") or None)
                recipient = Recipient(phone=phone, name=name, source="condominio")

        self._recipients[condo_id] = recipient
        return recipient


def redirect_to_test_recipient(planned: list[PlannedNotice], phone: str) -> None:
    """
    Modo de teste: troca o destinatário de TODOS os avisos pelo número de
    teste, inclusive os que seriam pulados por falta de contato. Quem receberia
    de verdade vai no nome (sem o telefone, para não espalhar PII nos logs; o
    --dry-run mostra o telefone).
    """
    for p in planned:
        if p.recipient is not None:
            intended = f"{p.recipient.name or '?'} ({p.recipient.source})"
        else:
            intended = f"ninguém: {p.skip_reason}"
        p.recipient = Recipient(phone=phone, name=f"[teste] seria: {intended}", source=TEST_SOURCE)
        p.skip_reason = None


# ── Gravação (PlannedNotice → hearing_notices + outbox) ───────────────────────

def enqueue_notices(
    db: Session, planned: list[PlannedNotice], *, now: datetime.datetime | None = None
) -> EnqueueSummary:
    """
    Grava cada aviso e enfileira o template no outbox, numa transação (commit no fim).

    Idempotente por audiência: o que já saiu num aviso enfileirado para o mesmo
    condomínio e data não entra de novo (contando separadamente teste e real). Um aviso `skipped` é reaproveitado e
    enfileirado se agora houver contato.
    """
    now = now or datetime.datetime.now()
    summary = EnqueueSummary()

    for p in planned:
        # Resumo e aviso do dia têm idempotência separada: um não bloqueia o outro
        existing = notices_repo.list_by_condo_and_date(db, p.condo_id, p.hearing_date, kind=p.kind)
        # Teste e real não se enxergam: o que foi só para o número de teste
        # continua pendente para o síndico (ver TEST_SOURCE).
        test_mode = p.recipient is not None and p.recipient.source == TEST_SOURCE
        already = {
            h["agenda_id"]
            for n in existing
            if n.status == HearingNoticeStatus.QUEUED and (n.recipient_source == TEST_SOURCE) == test_mode
            for h in (n.hearings or [])
        }
        pending = [h for h in p.hearings if h.agenda_id not in already]
        if not pending:
            summary.already_queued += 1
            continue

        notice = next((n for n in existing if n.status == HearingNoticeStatus.SKIPPED), None)
        if notice is None:
            notice = notices_repo.add(db, HearingNotice(
                kind=p.kind,
                condo_id=p.condo_id,
                condo_name=p.condo_name,
                hearing_date=p.hearing_date,
                send_on=p.send_on,
                status=HearingNoticeStatus.SKIPPED,
                hearings=[],
                created_at=now,
                updated_at=now,
            ))

        notice.condo_name = p.condo_name
        notice.send_on = p.send_on
        notice.hearings = [asdict(h) for h in pending]
        notice.updated_at = now

        if p.recipient is None:
            notice.status = HearingNoticeStatus.SKIPPED
            notice.skip_reason = p.skip_reason
            summary.skipped += 1
            logger.warning(f"[Audiências] {p.condo_name} {p.hearing_date:%d/%m} ({p.kind}): NÃO avisado — {p.skip_reason}.")
            continue

        template_name, ref_type = _TEMPLATE_BY_KIND[p.kind]
        message = outbox_repo.enqueue_template(
            db,
            recipient=p.recipient.phone,
            template_name=template_name,
            language=TEMPLATE_LANGUAGE,
            params=template_params(p.condo_name, p.hearing_date, len(pending)),
            dedupe_key=f"{ref_type}:{notice.id}",
            ref_type=ref_type,
            ref_id=str(notice.id),
            now=now,
        )
        notice.status = HearingNoticeStatus.QUEUED
        notice.skip_reason = None
        notice.recipient = p.recipient.phone
        notice.recipient_name = p.recipient.name
        notice.recipient_source = p.recipient.source
        notice.outbox_message_id = message.id if message else None
        summary.queued += 1
        logger.info(
            f"[Audiências] {p.condo_name} {p.hearing_date:%d/%m} ({p.kind}): {len(pending)} audiência(s) "
            f"→ {p.recipient.name or '?'} ({p.recipient.source})."
        )

    db.commit()
    return summary


def format_plan(planned: list[PlannedNotice]) -> str:
    """Relatório legível do que seria enviado (usado no --dry-run)."""
    if not planned:
        return "Nenhum aviso de audiência devido hoje."
    lines: list[str] = []
    for p in planned:
        head = f"{p.hearing_date:%d/%m/%Y} | {p.condo_name} | {len(p.hearings)} audiência(s) | aviso em {p.send_on:%d/%m}"
        if p.recipient:
            head += f" → {p.recipient.name or '?'} +{p.recipient.phone} ({p.recipient.source})"
        else:
            head += f" → NÃO SERÁ AVISADO: {p.skip_reason}"
        lines.append(head)
        for h in p.hearings:
            lines.append(
                f"    {h.hora or '--:--'} {h.tipo} | {h.numero_processo or 's/ nº'} | "
                f"{h.unidade or 's/ unidade'} | x {h.parte_contraria or '?'} | {h.vara or ''}"
            )
    return "\n".join(lines)
