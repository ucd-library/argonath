/**
 * Dagster GraphQL client, a server-side subset of ops/lib/dagster.js. Talks to
 * the dagster-ui service directly inside the cluster, so no auth is sent.
 *
 * @module dagster
 */

export const TERMINAL_STATUSES = new Set(['SUCCESS', 'FAILURE', 'CANCELED']);

/**
 * Creates a Dagster GraphQL client.
 *
 * @param {Object} config - loadConfig() result
 * @param {Object} [opts={}]
 * @param {Function} [opts.fetch=globalThis.fetch] - fetch implementation, for tests
 * @returns {Object} client
 */
export function createDagsterClient(config, opts = {}) {
  const fetchFn = opts.fetch || globalThis.fetch;
  const baseUrl = config.dagster.url;
  const repositorySelector = {
    repositoryLocationName: config.dagster.location,
    repositoryName: config.dagster.repository
  };

  /**
   * Runs one GraphQL request.
   *
   * @param {string} query - GraphQL query or mutation
   * @param {Object} [variables={}] - query variables
   * @returns {Promise<Object>} the response's data
   * @throws {Error} on HTTP or GraphQL errors
   */
  async function graphql(query, variables = {}) {
    const res = await fetchFn(`${baseUrl}/graphql`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query, variables })
    });
    const data = await res.json().catch(() => null);
    if (data?.errors?.length) throw new Error(data.errors.map(e => e.message).join('; '));
    if (!res.ok || !data) throw new Error(`Dagster responded ${res.status} ${res.statusText}`);
    return data.data;
  }

  return {
    graphql,

    /**
     * Launches a job run.
     *
     * @param {string} jobName - Dagster job name
     * @param {Object} [lopts={}]
     * @param {Object} [lopts.config] - run config
     * @param {Object} [lopts.tags] - run tags, as {key: value}
     * @param {string} [lopts.partitionKey] - partition to run (sets the dagster/partition tag)
     * @returns {Promise<{runId: string, status: string}>}
     * @throws {Error} if Dagster rejects the launch
     */
    async launchRun(jobName, lopts = {}) {
      const tags = { ...(lopts.tags || {}) };
      if (lopts.partitionKey) tags['dagster/partition'] = lopts.partitionKey;
      const executionParams = {
        selector: { ...repositorySelector, jobName },
        runConfigData: lopts.config || {},
        executionMetadata: {
          tags: Object.entries(tags).map(([key, value]) => ({ key, value: String(value) }))
        }
      };
      const data = await graphql(`
        mutation LaunchRun($executionParams: ExecutionParams!) {
          launchRun(executionParams: $executionParams) {
            __typename
            ... on LaunchRunSuccess { run { runId status } }
            ... on Error { message }
            ... on RunConfigValidationInvalid { errors { message } }
          }
        }
      `, { executionParams });

      const result = data?.launchRun;
      if (result?.run) return result.run;
      const details = result?.errors?.map(e => e.message).join('; ') || result?.message;
      throw new Error(`${result?.__typename || 'Launch failed'}: ${details || 'no details'}`);
    },

    /**
     * Looks up a run.
     *
     * @param {string} runId - Dagster run id
     * @returns {Promise<{runId: string, jobName: string, status: string,
     *   startTime: number|null, endTime: number|null, tags: Object}|null>}
     *   tags as {key: value}; null when the run doesn't exist
     */
    async getRun(runId) {
      const data = await graphql(`
        query RunStatus($runId: ID!) {
          runOrError(runId: $runId) {
            __typename
            ... on Run { runId jobName status startTime endTime tags { key value } }
            ... on RunNotFoundError { message }
            ... on PythonError { message }
          }
        }
      `, { runId });
      const run = data?.runOrError;
      if (run?.__typename === 'RunNotFoundError') return null;
      if (run?.__typename !== 'Run') throw new Error(`${run?.__typename || 'Run lookup failed'}: ${run?.message || 'no details'}`);
      return {
        runId: run.runId,
        jobName: run.jobName,
        status: run.status,
        startTime: run.startTime ?? null,
        endTime: run.endTime ?? null,
        tags: Object.fromEntries((run.tags || []).map(t => [t.key, t.value]))
      };
    },

    /**
     * Link to a run in the Dagster UI.
     *
     * @param {string} runId - Dagster run id
     * @returns {string}
     */
    runUrl(runId) {
      return `${config.links.dagster}/runs/${runId}`;
    }
  };
}
