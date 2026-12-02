#!/usr/bin/env bash
# Configuração ÚNICA do deploy contínuo no VPS. Rode como root, depois que
# este arquivo já estiver em /opt/cobrax (ou seja, depois de um deploy manual):
#
#   sudo bash /opt/cobrax/deploy/setup-cd.sh 'ssh-ed25519 AAAA... github-actions-deploy'
#
# Cria o usuário deployer, que só consegue fazer uma coisa: rodar o deploy
# de um commit da main (via deploy-gate.sh + sudoers restrito). Pode ser
# rodado de novo para trocar a chave (rotação).
set -euo pipefail

PUBKEY="${1:?passe a chave pública ssh-ed25519 entre aspas}"
if [[ ! $PUBKEY =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+(\ [A-Za-z0-9._@-]+)?$ ]]; then
	echo "Esperava uma única chave pública ssh-ed25519." >&2
	exit 2
fi
APP=/opt/cobrax

echo "==> Scripts de deploy (cópias de root)"
install -m 755 -o root -g root "$APP/deploy/deploy.sh" /usr/local/sbin/cobrax-deploy
install -m 755 -o root -g root "$APP/deploy/deploy-gate.sh" /usr/local/sbin/cobrax-deploy-gate

echo "==> Usuário deployer"
if ! id deployer >/dev/null 2>&1; then
	# Sem senha (conta travada); o shell é necessário para o sshd executar
	# o forced command, mas a chave nunca recebe um shell interativo.
	useradd --system --create-home --home-dir /var/lib/deployer --shell /bin/bash deployer
fi

echo "==> Chave autorizada (com restrict + forced command)"
# .ssh e authorized_keys pertencem ao root: o deployer não consegue
# remover as próprias restrições.
install -d -m 755 -o root -g root /var/lib/deployer/.ssh
printf 'restrict,command="/usr/local/sbin/cobrax-deploy-gate" %s\n' "$PUBKEY" \
	| install -m 644 -o root -g root /dev/stdin /var/lib/deployer/.ssh/authorized_keys

echo "==> sudoers"
# O argumento precisa casar com a regex (sudo >= 1.9.10): só um SHA de 40 hex.
tmp=$(mktemp)
echo 'deployer ALL=(root) NOPASSWD: /usr/local/sbin/cobrax-deploy ^[0-9a-f]{40}$' >"$tmp"
visudo -cqf "$tmp"
install -m 440 -o root -g root "$tmp" /etc/sudoers.d/cobrax-deployer
rm -f "$tmp"

echo "==> sshd"
allow=$(sshd -T 2>/dev/null | awk '$1 == "allowusers" {print}')
if [[ -n $allow ]] && ! grep -qw deployer <<<"$allow"; then
	echo "ATENÇÃO: o sshd tem AllowUsers sem o deployer: $allow" >&2
	echo "Inclua o deployer em /etc/ssh/sshd_config.d/99-cobrax-hardening.conf e rode: systemctl reload ssh" >&2
	exit 1
fi

# Linha pronta para a variável DEPLOY_KNOWN_HOSTS, lida direto do servidor
# (não use ssh-keyscan de fora: ele confia em quem responder primeiro).
echo "Pronto. Valor de DEPLOY_KNOWN_HOSTS (troque <IP> pelo IP público do VPS):"
echo "<IP> $(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"
echo "Fingerprint, para conferir com o seu known_hosts:"
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
