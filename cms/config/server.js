module.exports = ({ env }) => ({
  host: env('HOST', '0.0.0.0'),
  port: env.int('PORT', 1337),
  // Public address, e.g. https://cms.amverio.co.uk (used for admin links and uploaded file URLs)
  url: env('PUBLIC_URL', ''),
  // Coolify's proxy terminates HTTPS in front of Strapi: trust its X-Forwarded-* headers
  proxy: { koa: env.bool('IS_PROXIED', true) },
  app: {
    keys: env.array('APP_KEYS'),
  },
  webhooks: {
    populateRelations: env.bool('WEBHOOKS_POPULATE_RELATIONS', false),
  },
});
