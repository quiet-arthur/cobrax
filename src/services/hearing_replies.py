"""
Respostas aos botões do resumo de audiências
--------------------------------------------
Handler registrado no webhook para os dois avisos de audiência (BUTTON_HANDLERS):
o resumo (ref_type="hearing_summary") e o aviso do dia ("hearing_day"). O clique num
botão de template abre a janela de 24h da Meta, então a resposta pode ser
texto livre — ela é enfileirada no outbox (nada é enviado direto daqui).

  "Ver detalhes"            → lista das audiências, a partir da foto gravada
                              em hearing_notices no momento do aviso (bate com
                              o resumo que o síndico recebeu).
  "Falar com o escritório"  → confirmação de que a equipe vai retornar; a
                              conversa abre em andamento no painel.
"""
import logging
import re

from sqlalchemy.orm import Session

from src.domain.models import InboundMessage, OutboxMessage
from src.repositories import hearing_notices as notices_repo
from src.repositories import outbox as outbox_repo
from src.services.hearings import DAY_REF_TYPE, REF_TYPE, normalize_name


logger = logging.getLogger(__name__)

BUTTON_DETAILS: str = "VER DETALHES"
BUTTON_TALK: str = "FALAR COM O ESCRITORIO"

TALK_REPLY: str = (
    "Recebemos sua mensagem!\n\n"
    "Um membro do escritório L.R Advocacia vai retornar o contato em breve. Obrigado!"
)

# Nome próprio (parte contrária): o EasyJur grava em CAIXA ALTA. Partículas
# ficam minúsculas (exceto no começo) e siglas de empresa ficam como estão.
_NAME_PARTICLES: frozenset[str] = frozenset({"de", "da", "do", "das", "dos", "e"})
_NAME_ACRONYMS: frozenset[str] = frozenset({"ME", "EPP", "EIRELI", "S/A", "S.A.", "S.A"})
_NAME_SEGMENT_START = re.compile(r"(^|[-'])(\w)")

# Limite da Cloud API para texto é 4096 caracteres; deixa folga
MAX_TEXT_CHARS: int = 3900


def handle_hearing_button(db: Session, inbound: InboundMessage, original: OutboxMessage) -> bool:
    """
    Responde ao clique. Devolve True só quando o clique foi RESOLVIDO sem
    humano ("Ver detalhes" respondido): aí a conversa não reabre no painel.
    "Falar com o escritório" e qualquer imprevisto pedem atendimento (False).
    """
    button = normalize_name(inbound.button_payload or inbound.text)
    if button == BUTTON_TALK:
        _reply(db, inbound, [TALK_REPLY], kind="talk")
        return False
    if button != BUTTON_DETAILS:
        logger.warning(f"[Audiências] Botão desconhecido '{inbound.text}' (outbox {original.id}); sem resposta.")
        return False

    notice = notices_repo.get(db, int(original.ref_id)) if (original.ref_id or "").isdigit() else None
    if notice is None:
        logger.error(f"[Audiências] Aviso {original.ref_id} do outbox {original.id} não encontrado.")
        return False
    _reply(db, inbound, format_details(notice.hearing_date, notice.hearings), kind="details")
    return True


# Mapa ref_type → handler, usado pelo webhook (src/api/app.py). Os dois avisos
# guardam a "foto" das audiências em hearing_notices: o mesmo handler serve.
BUTTON_HANDLERS: dict = {
    REF_TYPE: handle_hearing_button,
    DAY_REF_TYPE: handle_hearing_button,
}


def format_details(hearing_date, hearings: list[dict]) -> list[str]:
    """Texto do "Ver detalhes", quebrado em partes se passar do limite da API."""
    # O condomínio não é repetido: o resumo respondido já diz qual é
    header = f"*Audiências de {hearing_date:%d/%m/%Y}*"
    blocks: list[str] = []
    for i, h in enumerate(hearings, start=1):
        lines = [f"*{i}) {h.get('hora') or 'Horário a confirmar'} – {h.get('tipo') or 'Audiência'}*", ""]
        if h.get("numero_processo"):
            lines.append(f"Processo: {h['numero_processo']}")
        if h.get("unidade"):
            lines.append(f"Unidade: {h['unidade']}")
        if h.get("parte_contraria"):
            lines.append(f"Parte contrária: {format_person_name(h['parte_contraria'])}")
        if h.get("vara"):
            lines.append(f"Vara: {h['vara']}")
        if h.get("local"):
            lines.append(f"Local: {h['local']}")
        blocks.append("\n".join(lines))
    footer = "Qualquer dúvida, estamos à disposição.\nL.R Advocacia"

    parts: list[str] = []
    current = header
    for block in blocks + [footer]:
        if len(current) + 2 + len(block) > MAX_TEXT_CHARS:
            parts.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}"
    parts.append(current)
    return parts


def format_person_name(name: str) -> str:
    """"BELTRANO DA SILVA" → "Beltrano da Silva" (só as iniciais maiúsculas)."""
    words: list[str] = []
    for i, word in enumerate(name.split()):
        if word.upper() in _NAME_ACRONYMS:
            words.append(word.upper())
        elif i > 0 and word.lower() in _NAME_PARTICLES:
            words.append(word.lower())
        else:
            # Inicial maiúscula também depois de hífen/apóstrofo: Ana-Maria, D'Avila
            words.append(_NAME_SEGMENT_START.sub(lambda m: m.group(1) + m.group(2).upper(), word.lower()))
    return " ".join(words)


def _reply(db: Session, inbound: InboundMessage, texts: list[str], *, kind: str) -> None:
    for n, text in enumerate(texts, start=1):
        outbox_repo.enqueue_text(
            db,
            recipient=inbound.sender,
            text=text,
            dedupe_key=f"hearing_{kind}:{inbound.wamid}:{n}",   # reentrega do webhook não duplica
            ref_type=f"hearing_{kind}_reply",
            ref_id=str(inbound.id),
        )
