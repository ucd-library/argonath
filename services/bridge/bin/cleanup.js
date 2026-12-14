#!/usr/bin/env node
import { Command } from 'commander';
import { loadConfig } from '../src/lib/config.js';
import { createServices } from '../src/app.js';
import { logger } from '../src/lib/logger.js';

const program = new Command();

program
  .name('remediation-cleanup')
  .description('Delete expired remediation requests (/workspace/<user>/remediation-*)')
  .option('--dry-run', 'only list what would be deleted', false)
  .action(async options => {
    const config = loadConfig({ requireClients: false });
    // no user resolution needed, so skip building the JWKS resolver
    const { remediations } = createServices(config, { users: {} });
    let summary;
    try {
      summary = await remediations.cleanup({ dryRun: options.dryRun });
    } catch (e) {
      logger.error('cleanup failed', { error: e.cause?.message || e.message, cask: config.cask.apiUrl });
      process.exitCode = 1;
      return;
    }
    logger.info('cleanup finished', {
      dryRun: options.dryRun,
      checked: summary.checked,
      deleted: summary.deleted.length,
      errors: summary.errors.length
    });
    if (summary.errors.length) process.exitCode = 1;
  });

await program.parseAsync(process.argv);
