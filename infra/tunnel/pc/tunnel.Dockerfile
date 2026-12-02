# Контейнер обратного SSH-туннеля ПК → VPS (docs/LOCAL.md). Только клиент OpenSSH; процесс — не
# root. Ключ и known_hosts монтируются из каталога вне репозитория (TUNNEL_KEY_DIR), в образ не
# попадают. Контекст сборки — infra/tunnel/pc (ничего лишнего: .dockerignore рядом).
FROM alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc
RUN apk add --no-cache openssh-client \
    && adduser -D -H -u 10002 -s /sbin/nologin tunnel
COPY tunnel-entrypoint.sh /usr/local/bin/tunnel-entrypoint.sh
USER tunnel
ENTRYPOINT ["/bin/sh", "/usr/local/bin/tunnel-entrypoint.sh"]
