import { loadConfig } from './src/lib/config.js';
import { createApp } from './src/app.js';
import { logger } from './src/lib/logger.js';

const config = loadConfig();
const app = createApp(config);

app.listen(config.server.port, () => {
  logger.info('remediation listening', {
    port: config.server.port,
    clients: config.server.clients.map(c => c.name).join(',') || 'none',
    mcp: config.mcp.enabled,
    dagster: config.dagster.url,
    cask: config.cask.apiUrl
  });
});
