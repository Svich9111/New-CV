#!/bin/sh
# Caddy на ПК (docs/LOCAL.md): тот же Caddyfile стенда (infra/deploy/Caddyfile — заголовки
# безопасности, CSP, пределы тела, раздача Mini App, фильтр журнала ошибок), но по простому HTTP
# на :8080 внутри сети Docker: TLS завершается на VPS, сюда запросы приходят через туннель.
#
#   caddy-http.sh ИСХОДНЫЙ ЦЕЛЕВОЙ [команда ...]
#
# Изменения — ровно три, каждое привязано к строке, которая в исходном файле встречается ровно
# один раз:
#   1. в общий блок (строка `{`) добавляется `servers { trusted_proxies static private_ranges }`.
#      Без этого Caddy ПК не доверяет заголовкам от туннеля и передаёт API X-Forwarded-Proto: http,
#      а uvicorn (--proxy-headers) считает запрос HTTP-запросом: автоматические переадресации
#      FastAPI (лишний «/» в конце пути) уходили бы на http://<адрес>/… и ломались в Mini App.
#      Доверять можно: к Caddy ПК подключаются только контейнер туннеля (сеть edge) и сам ПК через
#      127.0.0.1:8080, а Caddy на VPS заголовки X-Forwarded-* от клиентов из интернета не
#      принимает, а ставит сам (Proto — https, For — адрес клиента);
#   2. адрес сайта `{$FEELINGS_DOMAIN} {` → `http://:8080 {`;
#   3. удаляется `tls {$FEELINGS_TLS}`.
# Если нужных строк нет или их больше одной (Caddyfile стенда изменили) — отказ с кодом 78, а не
# молчаливый запуск с другим набором правил. Затем — exec команды.
set -eu

src=$1
dst=$2
shift 2

global='{'
site='{$FEELINGS_DOMAIN} {'
tls='	tls {$FEELINGS_TLS}'
listen='http://:8080 {'

# Рабочая копия из Windows может прийти с CRLF — Caddy их терпит, сравнение строк нет.
tr -d '\r' <"$src" >"$dst.src"

for line in "$global" "$site" "$tls"; do
	n=$(grep -cxF -- "$line" "$dst.src" || true)
	if [ "$n" != 1 ]; then
		echo "caddy-http.sh: в $src строка '$line' встречается $n раз (ожидалась 1) — Caddyfile стенда изменился, обновите infra/tunnel/pc/caddy-http.sh" >&2
		rm -f "$dst.src"
		exit 78
	fi
done

awk -v global="$global" -v site="$site" -v tls="$tls" -v listen="$listen" '
	$0 == global {
		print
		print "\tservers {"
		print "\t\ttrusted_proxies static private_ranges"
		print "\t}"
		next
	}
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
