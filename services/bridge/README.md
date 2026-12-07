# bridge

Makes PDFs accessible with argonath's `workspace_pdf_remediation` Dagster job (one PDF in, one
tagged PDF out: OCR text layer, PDF/UA-1 tagging, alt text, veraPDF check). Exposes this as a
REST API for apps (the Samwise Open WebUI tool) and as an MCP server for agents.

```
REST client (API key + user's Keycloak token)      MCP client (user's Keycloak token)
              \                                        /
               bridge (this service, ns argonath-prod)
                 ├── CaskFS: /workspace/<user>/remediation-<ts>-<rand>/
                 │     request.json, input/<file>.pdf, output/<file>.pdf
                 └── Dagster: one workspace_pdf_remediation run per PDF
```

1. A request's PDFs are written to `input/` in a new folder in the caller's workspace.
   `request.json` records the client, the context (e.g. an Open WebUI chat id), the files and
   each file's run id, and `expiresAt`. The user is granted read on the folder.
2. Each PDF is launched straight away as its own `workspace_pdf_remediation` run, with
   `input` = `input/<file>.pdf` and `output` = `output/<file>.pdf`. The job is unpartitioned, so
   there's nothing to wait for. It runs the tools in a scratch folder
   (`digtk workspace remediate`) and tags the run `remediation/result` with the veraPDF outcome.
3. Status is the runs' own Dagster status (QUEUED, STARTED, SUCCESS, FAILURE, CANCELED) plus
   that result tag. The folder has no `source/`, so it never becomes a workspace partition.
4. The `bridge-cleanup` CronJob deletes requests past `expiresAt` (once their runs are done).

Nothing is stored in the service. All state lives in the request folder and the Dagster runs,
tagged `remediation/user`, `remediation/client`, `remediation/context`, `remediation/request`,
`remediation/item` and `remediation/result`.

## REST API

Every route needs `Authorization: Bearer <client key>` (one per client in `API_KEYS`, e.g.
`samwise=<key>`) and `X-User-Token: <Keycloak access token>`. The token is verified against the
JWKS of the realm that issued it, and its `preferred_username` becomes the workspace user.
Tokens are accepted from every realm listed in `KEYCLOAK_TRUSTED`, as comma separated
`issuer=client1|client2` entries. The token's `azp` must be one of that realm's clients, and an
entry with no clients accepts any client. When `KEYCLOAK_TRUSTED` is unset, `KEYCLOAK_ISSUER` plus
`KEYCLOAK_CLIENT_IDS` (default `samwise`) describe a single realm. A request id only resolves
in its owner's workspace, so anyone else gets a 404.

| Method | Path | |
|---|---|---|
| POST | `/api/remediations` | multipart: `file` (1-`MAX_FILES` PDFs), `context`, `metadata` (JSON object), `sourceIds` (JSON array), `docLang`, `altText` |
| GET | `/api/remediations` | the caller's requests |
| GET | `/api/remediations/:id` | status, per-file run status and veraPDF results, download paths, `expiresAt`, links |
| GET | `/api/remediations/:id/files/:item` | the remediated PDF |
| PATCH | `/api/remediations/:id` | `{"days": n}` keeps the files n days from now (capped); `0` deletes them now |
| DELETE | `/api/remediations/:id` | delete the files now (only once the run has finished) |

## MCP

`POST /mcp`, stateless Streamable HTTP. Send the user's Keycloak access token as
`Authorization: Bearer <token>`.

| Tool | |
|---|---|
| `remediate_pdf` | `sources`: each a `cask_path` the user can read, an `https` `url` on `MCP_FETCH_HOSTS`, or `pdf_base64`; plus `doc_lang`, `alt_text`, `context`. Returns the request id. |
| `get_remediation` | status and per-file results |
| `list_remediations` | the user's requests |
| `download_remediated_pdf` | a tagged PDF as an embedded `application/pdf` resource |
| `set_remediation_retention` | keep n days, `0` deletes |

Cask paths are read as the user (via the trusted `x-anduin-user` header), so cask enforces their ACLs.

## Setup

1. **cask**: re-run `cmds/prod-init.sh`, which makes `bridge` a cask admin (`SERVICE_ADMIN_USERS`).
   Deploy an argonath-worker build that has the `workspace_pdf_remediation` job.
2. **Build**: `cork-kube build gcb` with this repo's `.cork-build` (image `bridge`).
3. **Deploy**: `kustomize/bridge` in argonath-deployment (deployment, service and cleanup
   CronJob `bridge*`), with the `bridge-api-keys` secret.
4. **Samwise**: set the Open WebUI tool's `ARGONATH_URL` and `API_KEY` valves.

## Development

```bash
npm install
npm test
```

### Local stack

argonath-deployment's `compose/local-dev` runs this service as `bridge` next to local dagster and
cask, with `index.js`, `src/`, `bin/` and `package.json` live-mounted from this directory and
`node --watch` restarting on save:

```bash
cd ../argonath-deployment
./cmds/local-dev/build.sh          # builds the bridge image, sets IMAGE_ARGONATH_BRIDGE in .env
./cmds/local-dev/up.sh
./cmds/local-dev/init-services.sh  # makes bridge a cask admin
curl localhost:3002/health
```

The REST client key is `samwise=dev` unless `BRIDGE_API_KEYS` is set in `.env`. Rebuild the image
only when dependencies change. Run the cleanup by hand with
`./cmds/local-dev/dc.sh exec bridge node bin/cleanup.js --dry-run`.

### Against prod

To run against prod argonath from a laptop:

```bash
kubectl -n argonath-prod port-forward svc/cask 3001 &
kubectl -n argonath-prod port-forward svc/dagster-ui 3000 &
API_KEYS=samwise=dev PORT=4000 \
  CASK_API_URL=http://localhost:3001/cask/api \
  DAGSTER_URL=http://localhost:3000/dagster \
  node index.js
```

Then `node bin/cleanup.js --dry-run` lists the expired requests without deleting anything.

### Manual end-to-end test

`bin/e2e.js` runs the whole flow against a running bridge and prints every step, for debugging
outside the test suite. It:

1. Logs in to Keycloak in your browser: it opens the login page and catches the redirect on a
   one-shot `http://localhost:8765/callback` server, the same pattern `digtk auth login` uses.
2. Uploads the PDF.
3. Polls until the run finishes.
4. Prints the final veraPDF results.
5. Saves `<name>-accessible.pdf` next to the original. If that file exists it adds `-1`, `-2`, ...
   and never overwrites anything.

```bash
export KEYCLOAK_CLIENT_SECRET=<secret>
npm run e2e -- ~/Documents/report.pdf                       # local compose, key "dev"
node bin/e2e.js report.pdf --url http://localhost:4000 --api-key <key> --verbose
```

The `--client-id` (default `samwise`) needs the Standard flow enabled and
`http://localhost:8765/*` as a valid redirect URI in Keycloak, and the bridge must trust it. Use
`--port` (or `KEYCLOAK_REDIRECT_PORT`) for another port and `--no-browser` to just print the URL.
`KEYCLOAK_CLIENT_SECRET` must hold the client's secret (or pass `--client-secret`); the script
stops before doing anything else when it's missing. Run `node bin/e2e.js --help` for all options. It
exits non-zero unless the run succeeds and every file downloads.

See `src/lib/config.js` for every env var.
