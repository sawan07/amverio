# Strapi CMS for amverio.co.uk (blog posts and page SEO). See ../docs/cms.md.
FROM node:22-bookworm-slim

# Build tools in case a native module (better-sqlite3) has no prebuilt binary
RUN apt-get update && apt-get install -y --no-install-recommends python3 make g++ \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY . .
ENV NODE_ENV=production
RUN npm run build

# Persistent data (mount volumes here in Coolify):
#   /opt/app/data            SQLite database (DATABASE_FILENAME=/opt/app/data/data.db)
#   /opt/app/public/uploads  uploaded images
RUN mkdir -p /opt/app/data /opt/app/public/uploads
EXPOSE 1337
CMD ["npm", "run", "start"]
