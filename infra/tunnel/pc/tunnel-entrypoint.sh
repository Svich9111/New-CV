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

# Формат значений из .env проверяется до запуска ssh (защита в глубину: значение, начинающееся с
# «-», ssh принял бы за опцию; «--» перед адресом — второй уровень того же). Привязку вне
# 127.0.0.1 не допускают и без этого: аргумент -R всегда начинается с 127.0.0.1, а на VPS
# действуют permitlisten и GatewayPorts no.
bad() {
	echo "tunnel: $1 — недопустимое значение (docs/LOCAL.md, шаг 4)" >&2
	exit 78
}
port_ok() {
	case $1 in '' | *[!0-9]*) return 1 ;; esac
	[ "${#1}" -le 5 ] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]
}
port_ok "$VPS_SSH_PORT" || bad "VPS_SSH_PORT (число 1–65535)"
port_ok "$TUNNEL_REMOTE_PORT" || bad "TUNNEL_REMOTE_PORT (только номер порта: адрес на VPS всегда 127.0.0.1)"
case $VPS_HOST in -* | *[!A-Za-z0-9.:-]*) bad "VPS_HOST (IPv4, IPv6 или имя хоста)" ;; esac
case $TUNNEL_USER in -* | *[!A-Za-z0-9._-]*) bad "TUNNEL_USER (латиница, цифры, . _ -)" ;; esac
case $TUNNEL_TARGET in -* | *[!A-Za-z0-9.:-]* | *:) bad "TUNNEL_TARGET (хост:порт)" ;; esac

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
# Файл есть, но строки ключа в нём нет (только комментарии или пустые строки) — ssh отказал бы с
# невнятным сообщением; говорим прямо.
if ! grep -Eq '^[^#[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+[A-Za-z0-9+/]+=*' "$KEY_DIR/known_hosts"; then
	echo "tunnel: в $KEY_DIR/known_hosts нет строки ключа VPS («<IP> ssh-ed25519 AAAA…») — запишите строку ssh-keyscan с VPS, сверив отпечаток (New-TunnelKey.ps1 -KnownHostsLine)" >&2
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
	-- "${TUNNEL_USER}@${VPS_HOST}"
