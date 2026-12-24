# =====================================================================
# frontend Dockerfile — multi-stage (Vite build → nginx static serve)
# =====================================================================

# ---- Stage 1: install deps + build ---------------------------------
FROM node:24-alpine AS builder

WORKDIR /app

# Install deps with the lockfile if present for deterministic builds.
COPY package.json ./
COPY bun.lock* package-lock.json* yarn.lock* pnpm-lock.yaml* ./

RUN \
  if [ -f package-lock.json ]; then npm ci --no-audit --no-fund; \
  elif [ -f yarn.lock ];        then corepack enable && yarn install --frozen-lockfile; \
  elif [ -f pnpm-lock.yaml ];   then corepack enable && pnpm install --frozen-lockfile; \
  else npm install --no-audit --no-fund; fi

COPY . .

# Pin envs so the bundle hits nginx-prefixed paths in production.
ENV VITE_CAMPAIGN_API_URL=/api/campaigns

RUN npm run build

# ---- Stage 2: nginx static serve ------------------------------------
# Непривилегированный образ: процесс — uid 101, pid и временные файлы в /tmp
# (кластер запускает под только с runAsNonRoot).
FROM nginxinc/nginx-unprivileged:1.30-alpine AS runtime

# Адреса API для шаблона nginx. Фильтр — чтобы envsubst не тронул
# переменные самого nginx ($uri, $host, …).
ENV CAMPAIGN_API_UPSTREAM=campaign-manager:8002 \
    MOBILE_API_UPSTREAM=mobile-api:8003 \
    NGINX_ENVSUBST_FILTER=^(CAMPAIGN|MOBILE)_API_UPSTREAM$

COPY --from=builder /app/dist                    /usr/share/nginx/html
COPY                nginx/default.conf.template  /etc/nginx/templates/default.conf.template

EXPOSE 3000

# Проба на 127.0.0.1, не localhost: busybox wget не перебирает адреса и на
# раннерах GitHub (lo с ::1) берёт ::1, а nginx слушает 3000 только по IPv4 —
# контейнер навсегда unhealthy (nightly-smoke 38699811031). Слушать [::]:3000
# нельзя: в контейнере без IPv6 nginx тогда не стартует.
HEALTHCHECK --interval=15s --timeout=3s --retries=10 \
    CMD wget -qO- http://127.0.0.1:3000/ >/dev/null 2>&1 || exit 1

CMD ["nginx", "-g", "daemon off;"]
