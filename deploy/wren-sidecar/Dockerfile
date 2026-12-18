# Demo Wren sidecar (S1-13). Base pinned by manifest-list digest (2026-12-18, tag 24.22.3-alpine).
FROM node:24.22.3-alpine@sha256:116b800c3754b440ee0aa3ed2f20f5bf3d99a554bfd9adeea09ea8017f6e85f5
WORKDIR /app
ENV NODE_ENV=production
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts && npm cache clean --force
COPY src/ ./src/
RUN mkdir -p /var/lib/wren && chown node:node /var/lib/wren
USER node
EXPOSE 8787
CMD ["node", "src/main.mjs"]
