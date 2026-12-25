FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY app ./app
COPY components ./components
COPY public ./public
COPY vps-app ./vps-app
COPY postcss.config.mjs tsconfig.json ./
RUN npm run build

FROM caddy:2-alpine AS web
COPY --from=frontend /build/vps-dist /srv
COPY deploy/Caddyfile /etc/caddy/Caddyfile

FROM python:3.12-slim AS backend
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY server ./server
COPY --from=frontend /build/app ./app
COPY --from=frontend /build/components ./components
COPY --from=frontend /build/public ./public
COPY --from=frontend /build/vps-app ./vps-app
COPY --from=frontend /build/package.json /build/package-lock.json /build/postcss.config.mjs /build/tsconfig.json ./
COPY deploy ./deploy
COPY docs ./docs
COPY README.md requirements.txt ./
RUN chmod -R a+rX /app/server && chmod a+r /app/requirements.txt && pip install --no-cache-dir -r requirements.txt
RUN useradd --uid 10001 --create-home archive && mkdir -p /data /uploads /restore-assets && chown archive:archive /data /uploads /restore-assets
USER archive
EXPOSE 8765
CMD ["python", "server/app.py"]
