FROM node:22-alpine AS build
WORKDIR /app
ARG NEXT_PUBLIC_ARGUS_API_URL=http://localhost:8000
ENV NEXT_PUBLIC_ARGUS_API_URL=$NEXT_PUBLIC_ARGUS_API_URL
# Optional same-origin proxy target (next.config.ts); empty keeps direct browser calls.
ARG ARGUS_INTERNAL_API_URL=
ENV ARGUS_INTERNAL_API_URL=$ARGUS_INTERNAL_API_URL
COPY package*.json ./
RUN npm ci
COPY . .
RUN npm run build
FROM node:22-alpine AS runtime
WORKDIR /app
ENV NODE_ENV=production
ENV HOSTNAME=0.0.0.0 PORT=3000
RUN addgroup --system --gid 10001 argus \
    && adduser --system --uid 10001 --ingroup argus --home /nonexistent argus
COPY --from=build --chown=10001:10001 /app/.next/standalone ./
COPY --from=build --chown=10001:10001 /app/.next/static ./.next/static
USER 10001:10001
EXPOSE 3000
CMD ["node", "server.js"]

