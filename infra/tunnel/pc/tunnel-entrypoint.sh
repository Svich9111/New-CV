#!/bin/sh
# Обратный SSH-туннель ПК → VPS (docs/LOCAL.md). На VPS открывается порт
# 127.0.0.1:$TUNNEL_REMOTE_PORT (только локальный интерфейс VPS), запросы из него идут в Caddy ПК
# ($TUNNEL_TARGET, по умолчанию caddy:8080 в сети Docker).
#
# Разрыв связи — ssh завершается (ServerAlive*, ExitOnForwardFailure), Docker перезапускает
# контейнер (restart: unless-stopped; пауза растёт до минуты). Ключ VPS проверяется строго по
# known_hosts из каталога ключа: незнакомый или изменившийся ключ сервера — отказ, а не доверие.
set -eu

: "${VPS_HOST:?задайте VPS_HOST}"
: "${VPS_SSH_PORT:=22}"
: "${TUNNEL_USER:=feelings-tunnel}"
: "${TUNNEL_REMOTE_PORT:=18080}"
: "${TUNNEL_TARGET:=caddy:8080}"
# Каталог ключа (том только для чтения) и tmpfs для рабочей копии ключа; переопределяются только
# в автотестах (backend/tests/test_local_tunnel.py).
KEY_DIR=${TUNNEL_KEY_MOUNT:-/run/tunnel}
WORK=${TMPDIR:-/tmp}

if [ ! -s "$KEY_DIR/id_ed25519" ]; then
	echo "tunnel: нет ключа $KEY_DIR/id_ed25519 (TUNNEL_KEY_DIR, New-TunnelKey.ps1)" >&2
	exit 78
fi
if [ ! -s "$KEY_DIR/known_hosts" ]; then
	echo "tunnel: нет $KEY_DIR/known_hosts — строку ssh-keyscan с VPS сверьте по отпечатку и запишите (New-TunnelKey.ps1 -KnownHostsLine)" >&2
	exit 78
fi

# Ключ из каталога Windows виден в контейнере с правами 0777 — ssh такой не примет. Копия с
# правами 600 — в tmpfs контейнера (в памяти, исчезает с контейнером).
umask 077
cp "$KEY_DIR/id_ed25519" "$WORK/id_ed25519"
chmod 600 "$WORK/id_ed25519"

echo "tunnel: ${TUNNEL_USER}@${VPS_HOST}:${VPS_SSH_PORT}, на VPS 127.0.0.1:${TUNNEL_REMOTE_PORT} -> ${TUNNEL_TARGET}"
exec ssh -F /dev/null -N -T \
	-i "$WORK/id_ed25519" \
	-o IdentitiesOnly=yes \
	-o IdentityAgent=none \
	-o BatchMode=yes \
	-o PasswordAuthentication=no \
	-o StrictHostKeyChecking=yes \
	-o UserKnownHostsFile="$KEY_DIR/known_hosts" \
	-o GlobalKnownHostsFile=/dev/null \
	-o UpdateHostKeys=no \
	-o ForwardAgent=no \
	-o ForwardX11=no \
	-o ExitOnForwardFailure=yes \
	-o ServerAliveInterval=15 \
	-o ServerAliveCountMax=3 \
	-o ConnectTimeout=20 \
	-o LogLevel=ERROR \
	-p "$VPS_SSH_PORT" \
	-R "127.0.0.1:${TUNNEL_REMOTE_PORT}:${TUNNEL_TARGET}" \
	"${TUNNEL_USER}@${VPS_HOST}"
