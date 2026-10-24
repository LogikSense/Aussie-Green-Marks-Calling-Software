# Web client. Built once into static files, served by nginx, which also proxies
# /api to the API container so the client and API share one origin.

FROM node:20-alpine AS build
WORKDIR /web
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
# Same-origin by default: VITE_API_URL is empty and nginx proxies /api.
# VITE_ENABLED_MODULES empty delivers AI calling only. Pass a comma-separated
# list (human_calling,inbox,supervision,billing,team,api_keys,automations)
# to put a module back in the client.
ARG VITE_API_URL=""
ARG VITE_ENABLED_MODULES=""
ENV VITE_API_URL=$VITE_API_URL
ENV VITE_ENABLED_MODULES=$VITE_ENABLED_MODULES
RUN npm run build

FROM nginx:1.27-alpine
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /web/dist /usr/share/nginx/html
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD wget -qO- http://127.0.0.1:8080/ >/dev/null || exit 1
