"""
Write-back no EasyJur
---------------------
Devolve ao EasyJur o resultado de cada aviso de audiência, na etapa
"Comunicar cliente" que o disparou (etapa 1 no resumo, etapa 2 no aviso do
dia). O escritório vê na própria agenda o que aconteceu, sem abrir o Cobrax.

Regras (decididas com o usuário em 02/12/2026):
  - LIDO                     → conclui a etapa (status C) + anota envio e leitura.
  - ENTREGUE, NÃO LIDO até o horário da audiência (sem horário: fim do dia)
                             → anota "leitura não confirmada"; etapa fica ABERTA.
  - FALHA no envio           → anota; etapa fica aberta.
  - PULADO (sem contato)     → anota o motivo; etapa fica aberta. Só regrava se
                               o motivo mudar.
  - Envio em andamento       → espera.

Travas:
  - A resolução é ACRESCENTADA (a API sobrescreve: lemos a atual e concatenamos).
  - Etapa que não está mais aberta no EasyJur (concluída/cancelada à mão) não
    é tocada: o que o escritório fez vence.
  - Avisos do modo teste (foram para o número de teste) nunca são escritos.
  - Interruptor geral (EASYJUR_WRITEBACK=sim no .env); desligado por padrão.

Idempotência: `hearing_notices.writeback` guarda, por etapa, o último estado
escrito. Mesmo estado → nada a fazer (sem chamar a API). Erro do EasyJur numa
etapa não grava o estado, então ela é tentada de novo na próxima execução.
"""
import datetime
import html
import logging
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session

from src.adapters.easyjur_client import EasyJurError
from src.domain.models import (
    HearingNotice,
    HearingNoticeKind,
    HearingNoticeStatus,
    OutboxMessage,
    OutboxStatus,
)
from src.services.hearings import TEST_SOURCE


logger = logging.getLogger(__name__)

# Avisos com audiência há mais de N dias não são mais olhados (a etapa já
# deve ter sido tratada; evita varrer a tabela inteira para sempre).
LOOKBACK_DAYS: int = 30

# Estados gravados em hearing_notices.writeback[etapa_id]
STATE_READ = "lido"                       # concluída pelo Cobrax: terminal
STATE_UNREAD = "nao_lido"
STATE_FAILED = "falha"
STATE_SKIPPED_PREFIX = "pulado:"          # + motivo (motivo novo → regrava)
STATE_CLOSED_ELSEWHERE = "fechada_no_easyjur"   # terminal: não tocar mais
STATE_MISSING = "etapa_inexistente"             # terminal

_TERMINAL_STATES = frozenset({STATE_READ, STATE_CLOSED_ELSEWHERE, STATE_MISSING})

_KIND_LABEL: dict[str, str] = {
    HearingNoticeKind.SUMMARY: "resumo de audiências",
    HearingNoticeKind.DAY: "lembrete do dia da audiência",
}

_STEP_OPEN = "A"
_STEP_DONE = "C"
_MAX_ERROR_CHARS = 200


class EasyJurWriter(Protocol):
    """O que o write-back usa do EasyJurClient (facilita testar com um fake)."""

    def get_agenda(self, agenda_id: int) -> dict | None: ...
    def update_agenda(self, agenda_id: int, **fields) -> dict: ...


@dataclass
class WritebackSummary:
    concluded: int = 0
    noted: int = 0
    unchanged: int = 0
    errors: int = 0


@dataclass
class _Action:
    state: str
    note: str
    conclude: bool


class WritebackReconciler:
    def __init__(self, easyjur: EasyJurWriter, *, enabled: bool):
        self.ej = easyjur
        self.enabled = enabled

    def run(self, db: Session, *, now: datetime.datetime | None = None) -> WritebackSummary:
        summary = WritebackSummary()
        if not self.enabled:
            logger.info("[Write-back] Desligado (EASYJUR_WRITEBACK); nada escrito no EasyJur.")
            return summary
        now = now or datetime.datetime.now()

        notices = (
            db.query(HearingNotice)
            .filter(HearingNotice.hearing_date >= now.date() - datetime.timedelta(days=LOOKBACK_DAYS))
            .order_by(HearingNotice.id)
            .all()
        )
        for notice in notices:
            if notice.recipient_source == TEST_SOURCE:
                continue                                      # modo teste: nunca escreve
            message = db.get(OutboxMessage, notice.outbox_message_id) if notice.outbox_message_id else None
            self._reconcile_notice(notice, message, now, summary)
            db.commit()                                       # progresso parcial sobrevive a erro adiante

        logger.info(f"[Write-back] {summary}")
        return summary

    # ── internos ──────────────────────────────────────────────────────────────

    def _reconcile_notice(
        self, notice: HearingNotice, message: OutboxMessage | None, now: datetime.datetime, summary: WritebackSummary
    ) -> None:
        states: dict[str, str] = dict(notice.writeback or {})
        for hearing in notice.hearings or []:
            etapa_id = hearing.get("etapa_id")
            if not etapa_id:
                continue
            key = str(etapa_id)
            current = states.get(key)
            action = _decide(notice, message, hearing, now)
            if action is None or current in _TERMINAL_STATES or current == action.state:
                summary.unchanged += 1
                continue

            try:
                result = self._apply(etapa_id, action)
            except EasyJurError as e:
                summary.errors += 1
                logger.error(f"[Write-back] Etapa {etapa_id} (aviso {notice.id}): {e}")
                continue

            states[key] = result
            if result == STATE_READ:
                summary.concluded += 1
            elif result == action.state:
                summary.noted += 1
            else:
                summary.unchanged += 1
        notice.writeback = states                              # reatribui: JSON não detecta mutação

    def _apply(self, etapa_id: int, action: _Action) -> str:
        """Escreve a anotação (e conclui, se for o caso). Devolve o estado a gravar."""
        step = self.ej.get_agenda(etapa_id)
        if step is None:
            logger.warning(f"[Write-back] Etapa {etapa_id} não existe mais no EasyJur; ignorada.")
            return STATE_MISSING
        if step.get("status") != _STEP_OPEN:
            logger.info(f"[Write-back] Etapa {etapa_id} já fechada no EasyJur ({step.get('status')}); não tocada.")
            return STATE_CLOSED_ELSEWHERE

        fields: dict[str, str] = {
            # Acrescenta à resolução atual (a API sobrescreve); escapa o texto: o campo é HTML
            "resolucao": (step.get("resolucao") or "") + f"<p>{html.escape(action.note)}</p>",
        }
        if action.conclude:
            fields["status"] = _STEP_DONE
        self.ej.update_agenda(etapa_id, **fields)
        return action.state


def _decide(
    notice: HearingNotice, message: OutboxMessage | None, hearing: dict, now: datetime.datetime
) -> _Action | None:
    label = _KIND_LABEL.get(notice.kind, "aviso de audiência")

    if notice.status == HearingNoticeStatus.SKIPPED:
        reason = notice.skip_reason or "motivo não informado"
        return _Action(
            state=f"{STATE_SKIPPED_PREFIX}{reason}",
            note=f"[Cobrax] {now:%d/%m/%Y %H:%M}: não enviou o {label} — {reason}.",
            conclude=False,
        )
    if message is None:
        return None

    who = notice.recipient_name or "destinatário"
    if notice.recipient_source:
        who += f" ({notice.recipient_source})"
    sent = f"{label} enviado por WhatsApp para {who} em {_fmt(message.sent_at)}"

    if message.status == OutboxStatus.READ:
        return _Action(
            state=STATE_READ,
            note=f"[Cobrax] {sent}; lido em {_fmt(message.read_at)}.",
            conclude=True,
        )
    if message.status == OutboxStatus.DELIVERED:
        if now < _deadline(notice.hearing_date, hearing.get("hora")):
            return None                                       # ainda pode ser lido
        return _Action(
            state=STATE_UNREAD,
            note=f"[Cobrax] {sent}; entregue em {_fmt(message.delivered_at)}; "
                 f"leitura não confirmada até o horário da audiência.",
            conclude=False,
        )
    if message.status == OutboxStatus.FAILED:
        error = (message.last_error or "erro não informado")[:_MAX_ERROR_CHARS]
        return _Action(
            state=STATE_FAILED,
            note=f"[Cobrax] {now:%d/%m/%Y %H:%M}: o {label} não foi entregue — {error}.",
            conclude=False,
        )
    return None                                               # pending / sending / sent: espera


def _deadline(hearing_date: datetime.date, hora: str | None) -> datetime.datetime:
    """Horário da audiência; sem horário, o fim do dia."""
    if hora:
        try:
            return datetime.datetime.combine(hearing_date, datetime.time.fromisoformat(hora))
        except ValueError:
            pass
    return datetime.datetime.combine(hearing_date + datetime.timedelta(days=1), datetime.time())


def _fmt(moment: datetime.datetime | None) -> str:
    return f"{moment:%d/%m/%Y %H:%M}" if moment else "data desconhecida"
