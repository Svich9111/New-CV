# Caddy стенда со сборкой Mini App (задача 0.8). Контекст — корень репозитория
# (frontend/ и infra/deploy/Caddyfile); остальное отсекает caddy.Dockerfile.dockerignore.
FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
# Необязательный сертификат для сборки за прокси (BuildKit-секрет `build_ca`, в образ не попадает).
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -s /run/secrets/build_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/build_ca; fi; \
    npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM caddy:2.10-alpine@sha256:4c6e91c6ed0e2fa03efd5b44747b625fec79bc9cd06ac5235a779726618e530d
COPY infra/deploy/Caddyfile /etc/caddy/Caddyfile
COPY --from=web /web/dist /srv/www
