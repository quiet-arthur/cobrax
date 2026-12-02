#!/usr/bin/env bash
# Hook PreToolUse (Bash) do Claude Code: impede o Claude de disparar mensagens
# REAIS de WhatsApp — seja nesta máquina (o .env local tem o token de produção)
# ou no servidor via ssh. Comandos digitados pelo usuário com "!" NÃO passam
# por hooks, então quem decide enviar de verdade continua sendo uma pessoa.
set -euo pipefail

cmd=$(jq -r '.tool_input.command // ""')
reason=""

if grep -Eq -- '-m[[:space:]]+src\.main\b' <<<"$cmd" \
   && grep -Eq -- '--(send-outbox|notify)\b' <<<"$cmd"; then
    reason="executa src.main com --send-outbox/--notify (envio real)"
elif grep -Eq 'systemctl[^;&|]*\b(start|enable|restart)\b[^;&|]*cobrax-(outbox|hearings)' <<<"$cmd"; then
    reason="liga ou dispara os timers/serviços de envio no servidor"
elif grep -Eq 'graph\.facebook\.com[^[:space:]]*/messages' <<<"$cmd"; then
    reason="chamada direta ao endpoint /messages da Cloud API"
fi

if [[ -n $reason ]]; then
    jq -n --arg r "Bloqueado pelo hook do Cobrax: $reason. Se for intencional, rode você mesmo com '!'." \
        '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: $r}}'
fi
exit 0
