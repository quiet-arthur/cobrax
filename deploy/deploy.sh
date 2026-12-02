#!/usr/bin/env bash
# Atualiza o Cobrax no VPS.
#
# Uso (no servidor):
#   sudo /usr/local/sbin/cobrax-deploy            # publica o último commit da main
#   sudo /usr/local/sbin/cobrax-deploy <sha>      # publica um commit específico (rollback)
#
# O deploy contínuo (GitHub Actions) chama esta mesma rotina com o SHA que
# passou nos testes, via deploy-gate.sh. Só commits que fazem parte da main
# são aceitos.
#
# ATENÇÃO: a saída deste script aparece no log público do GitHub Actions
# (o repositório é público). Nunca imprima segredos nem o conteúdo do .env.
set -euo pipefail

APP=/opt/cobrax
as_app() { sudo -u cobrax env HOME=/var/lib/cobrax bash -ec "cd $APP && $1"; }

SHA="${1:-}"
if [[ -n $SHA && ! $SHA =~ ^[0-9a-f]{40}$ ]]; then
	echo "SHA inválido: use o hash completo de 40 caracteres." >&2
	exit 2
fi

# Um deploy por vez (Actions e deploy manual podem coincidir).
exec 9>/run/lock/cobrax-deploy.lock
if ! flock -w 300 9; then
	echo "Outro deploy está em andamento há mais de 5 min — abortando." >&2
	exit 1
fi

echo "==> Código"
as_app "git fetch -q origin main"
TARGET="${SHA:-origin/main}"
if ! as_app "git merge-base --is-ancestor $TARGET origin/main" 2>/dev/null; then
	echo "O commit $TARGET não faz parte da main — recusado." >&2
	exit 2
fi
as_app "git reset -q --hard $TARGET && git log --oneline -1"

echo "==> Dependências (versões do uv.lock)"
as_app "uv sync --locked --no-dev -q"

echo "==> Serviços"
install -m 644 "$APP"/deploy/systemd/cobrax-*.service "$APP"/deploy/systemd/cobrax-*.timer /etc/systemd/system/
install -m 644 "$APP"/deploy/Caddyfile /etc/caddy/Caddyfile
systemctl daemon-reload
systemctl enable --now cobrax-outbox.timer >/dev/null
# cobrax-hearings.timer é instalado mas NÃO ligado aqui: os avisos reais só
# começam quando alguém liga de propósito (systemctl enable --now cobrax-hearings.timer).
systemctl enable cobrax-webhook.service >/dev/null
systemctl restart cobrax-webhook.service
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
systemctl reload caddy

# Cópias de root dos scripts de deploy: o sudoers aponta para elas, nunca
# para /opt/cobrax (que pertence ao usuário cobrax). Valem a partir do
# PRÓXIMO deploy. O mv troca o arquivo de forma atômica, sem afetar este
# processo, que já está lendo a versão anterior.
for pair in deploy.sh:cobrax-deploy deploy-gate.sh:cobrax-deploy-gate; do
	src="$APP/deploy/${pair%%:*}" dst="/usr/local/sbin/${pair##*:}"
	install -m 755 -o root -g root "$src" "$dst.new"
	mv -f "$dst.new" "$dst"
done

echo "==> Saúde"
for _ in $(seq 1 20); do
	if curl -fs http://127.0.0.1:8000/health >/dev/null 2>&1; then
		echo "webhook: ok"
		exit 0
	fi
	sleep 0.5
done
echo "webhook NÃO respondeu — veja: journalctl -u cobrax-webhook -n 50" >&2
exit 1
