# =============================================================================
# Multi-stage build: node compiles the SPA, nginx serves the static output.
#
# IMPORTANT: every VITE_* variable is inlined into the JS bundle at BUILD time,
# not read at container start. Pointing this image at a different API means
# rebuilding with new --build-arg values; setting them in `docker run -e` has no
# effect. Consequently nothing secret may ever be passed here -- the values end
# up in JavaScript any user can read.
# =============================================================================

# ---- Stage 1: build --------------------------------------------------------
FROM node:22-alpine AS build

WORKDIR /app

# Copy manifests first so `npm ci` is only re-run when dependencies change,
# not on every source edit.
COPY package.json package-lock.json ./
RUN npm ci

COPY . .

ARG VITE_API_BASE_URL=http://localhost:8000
ARG VITE_WS_BASE_URL=ws://localhost:8000
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
ENV VITE_WS_BASE_URL=$VITE_WS_BASE_URL

# `npm run build` runs tsc --noEmit before vite build, so a type error fails
# the image rather than shipping a broken bundle.
RUN npm run build

# ---- Stage 2: serve --------------------------------------------------------
FROM nginx:1.27-alpine AS serve

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

# The stock nginx image already runs as an unprivileged worker; only the master
# needs root to bind port 80.
EXPOSE 80

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD wget --quiet --tries=1 --spider http://localhost/ || exit 1

CMD ["nginx", "-g", "daemon off;"]
