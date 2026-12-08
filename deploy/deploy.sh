#!/usr/bin/env bash
# Atualiza o Cobrax no VPS.
#
# Uso (no servidor):
#   sudo /usr/local/sbin/cobrax-deploy            # publica o último commit da main
#   sudo /usr/local/sbin/cobrax-deploy <sha>      # publica um commit específico (rollback)
#
# O deploy contínuo (GitHub Actions) chama esta mesma rotina com o SHA que
# passou nos testes, via deploy-gate.sh. Só commits da linha principal da
# main (merges de PR, não commits intermediários de branch) são aceitos.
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

echo "==> Backup do banco"
# Antes de mexer em código ou schema: se o deploy estragar o banco, há um
# ponto de restauração de minutos antes. Falha no backup interrompe o deploy.
# Pulado quando a unidade ainda não foi instalada (primeiro deploy com backup)
# ou quando o código atual é de antes do backup existir (após um rollback):
# sem isso, o deploy de volta para frente falharia aqui e ficaria travado.
install -d -m 700 -o cobrax -g cobrax /var/backups/cobrax
if systemctl cat cobrax-backup.service >/dev/null 2>&1 && [[ -f $APP/src/backup_db.py ]]; then
	systemctl start cobrax-backup.service
else
	echo "Backup indisponível nesta versão do código — pulando."
fi

echo "==> Pausando o outbox"
# Entre a troca do código e a migração, o código novo veria o banco velho (e
# pararia com erro). O timer fica parado nessa janela; o trap o religa SEMPRE,
# inclusive se o deploy falhar no meio — senão as mensagens parariam de sair.
trap 'systemctl start cobrax-outbox.timer 2>/dev/null || true' EXIT
systemctl stop cobrax-outbox.timer 2>/dev/null || true
# Espera uma execução em andamento terminar (o envio não é interrompido).
for _ in $(seq 1 60); do
	systemctl is-active --quiet cobrax-outbox.service cobrax-hearings.service cobrax-hearings-day.service || break
	sleep 1
done

echo "==> Código"
as_app "git fetch -q origin main"
TARGET="${SHA:-origin/main}"
# Só commits da "linha principal" da main (--first-parent): o commit de merge
# de um PR entra, os commits intermediários do branch (nunca testados sozinhos)
# não. O grep lê a lista inteira (sem -q) para não quebrar o pipe.
if [[ -n $SHA ]] && ! as_app "git rev-list --first-parent origin/main | grep -x $SHA >/dev/null"; then
	echo "O commit $SHA não está na linha principal da main — recusado." >&2
	exit 2
fi
as_app "git reset -q --hard $TARGET && git log --oneline -1"

echo "==> Dependências (versões do uv.lock)"
as_app "uv sync --locked --no-dev -q"

echo "==> Migrações do banco"
# Depois do backup (início do deploy) e antes de religar os serviços. Imprime
# só números de revisão. Rollback para um commit anterior ao Alembic: pulado
# (o código antigo ainda usa create_all e ignora colunas a mais).
if [[ -f $APP/src/migrate.py ]]; then
	as_app ".venv/bin/python -m src.migrate"
else
	echo "Versão sem Alembic — migrações puladas."
fi

echo "==> Serviços"
install -m 644 "$APP"/deploy/systemd/cobrax-*.service "$APP"/deploy/systemd/cobrax-*.timer /etc/systemd/system/
install -m 644 "$APP"/deploy/Caddyfile /etc/caddy/Caddyfile
systemctl daemon-reload
systemctl enable --now cobrax-outbox.timer >/dev/null
systemctl enable --now cobrax-backup.timer >/dev/null
# cobrax-hearings.timer e cobrax-hearings-day.timer são instalados mas NÃO
# ligados aqui: os avisos só começam quando alguém liga de propósito
# (systemctl enable --now cobrax-hearings.timer / cobrax-hearings-day.timer).
systemctl enable cobrax-webhook.service >/dev/null
systemctl restart cobrax-webhook.service
# Painel: instalado sempre, mas ligado só de propósito, depois de configurar o
# .env (sudo systemctl enable --now cobrax-painel). Uma vez ligado, é reiniciado
# em todo deploy e entra no teste de saúde.
PAINEL=0
if systemctl is-enabled --quiet cobrax-painel.service 2>/dev/null; then
	systemctl restart cobrax-painel.service
	PAINEL=1
fi
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
systemctl reload caddy

# Cópias de root dos scripts de deploy: o sudoers aponta para elas, nunca
# para /opt/cobrax (que pertence ao usuário cobrax). Valem a partir do
# PRÓXIMO deploy. O mv troca o arquivo de forma atômica, sem afetar este
# processo, que já está lendo a versão anterior.
# Rollback para um commit anterior ao deploy contínuo (sem deploy-gate.sh):
# as cópias atuais são mantidas, senão o deploy automático quebraria.
if [[ -f $APP/deploy/deploy-gate.sh ]]; then
	install -m 755 -o root -g root "$APP/deploy/deploy.sh" /usr/local/sbin/cobrax-deploy.new
	install -m 755 -o root -g root "$APP/deploy/deploy-gate.sh" /usr/local/sbin/cobrax-deploy-gate.new
	mv -f /usr/local/sbin/cobrax-deploy.new /usr/local/sbin/cobrax-deploy
	mv -f /usr/local/sbin/cobrax-deploy-gate.new /usr/local/sbin/cobrax-deploy-gate
else
	echo "Commit sem deploy-gate.sh: scripts de deploy em /usr/local/sbin mantidos."
fi

echo "==> Saúde"
healthy() {   # $1 = nome, $2 = porta
	for _ in $(seq 1 20); do
		if curl -fs "http://127.0.0.1:$2/health" >/dev/null 2>&1; then
			echo "$1: ok"
			return 0
		fi
		sleep 0.5
	done
	echo "$1 NÃO respondeu — veja: journalctl -u cobrax-$1 -n 50" >&2
	return 1
}
healthy webhook 8000
if [[ $PAINEL == 1 ]]; then
	healthy painel 8001
else
	echo "painel: não ligado (sudo systemctl enable --now cobrax-painel depois de configurar o .env)"
fi
