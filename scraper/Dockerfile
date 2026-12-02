# Build stage: install dependencies and compile TypeScript
FROM node:18-bookworm AS builder

WORKDIR /build

# Set browser path so Playwright installs Firefox to a known location
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Copy package files first for better layer caching
COPY scraper/package.json scraper/tsconfig.json ./
COPY scraper/src/ ./src/

# Install all dependencies (including devDependencies for TypeScript)
RUN npm install

# Install Firefox browser and its system dependencies for the builder
# (needed so the browser binaries are available in node_modules for the runtime stage)
RUN npx playwright install --with-deps firefox

# Compile TypeScript
RUN npx tsc

# Runtime stage: Node with rebrowser-playwright (stealth-patched Playwright)
FROM node:18-bookworm

WORKDIR /app

# Install system dependencies required by Firefox
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
    libxcomposite1 libxdamage1 libxrandr2 libgbm1 libpango-1.0-0 \
    libcairo2 libasound2 libxshmfence1 libx11-xcb1 fonts-liberation \
    libgbm1 libasound2 libatk-bridge2.0-0 libgtk-3-0 libdbus-1-3 \
    libx11-6 libxext6 libxfixes3 libxi6 libxtst6 && \
    rm -rf /var/lib/apt/lists/*

# Copy compiled code, production dependencies, and browser binaries from builder
COPY --from=builder /build/dist ./dist
COPY --from=builder /build/node_modules ./node_modules
COPY --from=builder /build/package.json ./
COPY --from=builder /ms-playwright /ms-playwright

# Copy config
COPY config/ ./config/

# Create secrets directory (will be mounted from host at runtime)
RUN mkdir -p /app/secrets

# Set browser path to the location where Firefox was installed
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Environment variables
ENV NODE_ENV=production

# Health check
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD node -e "const net = require('net'); const c = new net.Socket(); c.connect(6379, 'redis', () => { c.destroy(); process.exit(0); }); c.on('error', () => process.exit(1));" || exit 1

# Run the worker
CMD ["node", "dist/worker.js"]
