#!/usr/bin/env bash
# "Forced command" da chave de deploy do GitHub Actions.
#
# No authorized_keys do usuário deployer, a chave vem com
#   restrict,command="/usr/local/sbin/cobrax-deploy-gate"
# então, não importa o que o cliente peça, o sshd roda ESTE script. O pedido
# original chega em $SSH_ORIGINAL_COMMAND e só uma forma é aceita:
#   deploy <sha-de-40-caracteres>
# Se a chave vazar, o máximo que dá para fazer com ela é republicar um commit
# que já está na main.
set -euo pipefail

read -r verb sha extra <<<"${SSH_ORIGINAL_COMMAND:-}"
if [[ ${verb:-} != deploy || ! ${sha:-} =~ ^[0-9a-f]{40}$ || -n ${extra:-} ]]; then
	echo "Comando recusado. Uso: deploy <sha-de-40-caracteres>" >&2
	exit 2
fi

exec sudo -n /usr/local/sbin/cobrax-deploy "$sha"
