/**
 * Formats key=value pairs from a fields object into a single string.
 * Values with spaces are quoted.
 *
 * @param {Object} fields
 * @returns {string}
 */
function formatFields(fields) {
  return Object.entries(fields)
    .map(([k, v]) => {
      if (v !== null && typeof v === 'object') return `${k}=${JSON.stringify(v)}`;
      const s = String(v);
      return s.includes(' ') ? `${k}="${s}"` : `${k}=${s}`;
    })
    .join(' ');
}

/**
 * Emits a single log line: ISO timestamp, level, message, and optional fields.
 *
 * @param {string} level
 * @param {string} msg
 * @param {Object} [fields]
 */
function emit(level, msg, fields) {
  const line = `${new Date().toISOString()} [${level}] ${msg}${fields ? ' ' + formatFields(fields) : ''}`;
  if (level === 'ERROR') {
    console.error(line);
  } else {
    console.log(line);
  }
}

export const logger = {
  /** @param {string} msg @param {Object} [fields] */
  info:  (msg, fields) => emit('INFO',  msg, fields),

  /** @param {string} msg @param {Object} [fields] */
  warn:  (msg, fields) => emit('WARN',  msg, fields),

  /** @param {string} msg @param {Object} [fields] */
  error: (msg, fields) => emit('ERROR', msg, fields),

  /** @param {string} msg @param {Object} [fields] */
  debug: (msg, fields) => emit('DEBUG', msg, fields),
};
