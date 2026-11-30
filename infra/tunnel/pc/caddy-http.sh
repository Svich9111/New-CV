#!/bin/sh
# Caddy на ПК (docs/LOCAL.md): тот же Caddyfile стенда (infra/deploy/Caddyfile — заголовки
# безопасности, CSP, пределы тела, раздача Mini App, фильтр журнала ошибок), но по простому HTTP
# на :8080 внутри сети Docker: TLS завершается на VPS, сюда запросы приходят через туннель.
#
#   caddy-http.sh ИСХОДНЫЙ ЦЕЛЕВОЙ [команда ...]
#
# Меняются ровно две строки: адрес сайта `{$FEELINGS_DOMAIN} {` → `http://:8080 {` и удаляется
# `tls {$FEELINGS_TLS}`. Если в исходном файле их нет (Caddyfile стенда изменили) — отказ с
# кодом 78, а не молчаливый запуск с другим набором правил. Затем — exec команды.
set -eu

src=$1
dst=$2
shift 2

site='{$FEELINGS_DOMAIN} {'
tls='	tls {$FEELINGS_TLS}'
listen='http://:8080 {'

# Рабочая копия из Windows может прийти с CRLF — Caddy их терпит, сравнение строк нет.
tr -d '\r' <"$src" >"$dst.src"

for line in "$site" "$tls"; do
	n=$(grep -cxF -- "$line" "$dst.src" || true)
	if [ "$n" != 1 ]; then
		echo "caddy-http.sh: в $src строка '$line' встречается $n раз (ожидалась 1) — Caddyfile стенда изменился, обновите infra/tunnel/pc/caddy-http.sh" >&2
		rm -f "$dst.src"
		exit 78
	fi
done

awk -v site="$site" -v tls="$tls" -v listen="$listen" '
	$0 == site { print listen; next }
	$0 == tls { next }
	{ print }
' "$dst.src" >"$dst"
rm -f "$dst.src"

# Ни одной директивы tls не осталось: на ПК сертификатов нет.
if grep -Eq '^[[:space:]]*tls([[:space:]]|$)' "$dst"; then
	echo "caddy-http.sh: в итоговом Caddyfile осталась директива tls" >&2
	exit 78
fi

if [ "$#" -gt 0 ]; then
	exec "$@"
fi
