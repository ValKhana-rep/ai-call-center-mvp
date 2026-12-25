# Deployment Preparation (FND-01)

> **Status:** Preparation only. Host-dependent execution on the product host (image build, container startup, site creation, `bench version` capture) is **DEFERRED until owner confirmation** of the product host. Nothing here is deployed. WF-02 CI exercises the image build path and a fresh test site (§6).

## 1. Pinned Inputs — single source of truth

Every upstream input is recorded once, in [`pins.json`](pins.json), and read only through the shared helper [`lib/pins.py`](lib/pins.py). The same helper is used by [`build-image.sh`](build-image.sh), inside [`compose/Containerfile.ai-call-center`](compose/Containerfile.ai-call-center), by [`create-site.sh`](create-site.sh) and by the WF-02 CI test-site setup:

- `pins.py fetch DEST` — for frappe and every app: `git init` → `git fetch --depth 1 <url> <commit_sha>` → detached checkout → assert `git rev-parse HEAD == commit_sha` and a clean tree, **before any of that code is installed or executed**. Tags (`ref`) are labels only and are never used to fetch, so a moved tag cannot change what is built.
- `pins.py verify-apps APPS_DIR` — after Bench has cloned the verified checkouts, re-assert each `apps/<app>` HEAD (in the image this runs before `.git` is removed).
- `pins.py verify-frappe-docker DIR` — HEAD equals the pinned frappe_docker commit and `git status --porcelain --ignored --untracked-files=all` is empty.
- `pins.py validate --containerfile …` — schema check (40-hex SHAs, digest-pinned images, checksums) and the Containerfile's `# syntax=` frontend digest must equal `pins.json`.

### Pin and licence register — see `docs/10`

The register of record for every pinned input (source, tag/version, commit SHA or digest, licence, scope and the CI run that verified it) is [`docs/10_UPSTREAM_AND_LICENSE_REGISTER.md`](../docs/10_UPSTREAM_AND_LICENSE_REGISTER.md). This README keeps no copy of that table, so the two cannot drift; the values themselves live only in [`pins.json`](pins.json), [`requirements-bench.txt`](requirements-bench.txt) and the digest-pinned Compose files.

- **App licence:** `ai_call_center` is AGPL-3.0-or-later — approved by owner 2026-11-30.
- **Owner-accepted design notes (2026-11-30):** the commit-pinned source verification above (`pins.json` + `lib/pins.py`) and the derived Containerfile (§2) are accepted by the owner; the current `ci` duration (about 31 minutes, cold image build) is accepted — no additional dependencies or build optimization solely to reduce it. Recorded in `docs/10`.
- **WF-03 note (2026-12-01, measured):** the single `ci` job on `main` took 23m43s (CI run 46572884180); WF-03 runs the image build in parallel with the other checks as separate jobs behind the final `ci` gate (run 46663443341 on commit f70ca0e, before remediation round 3: 16m55s wall clock, still a cold build; job structure in `docs/10`).

## 2. Building the Image

```bash
# On the product host (DEFERRED). Fetches frappe_docker by commit SHA into /opt/frappe_docker if absent.
bash deploy/build-image.sh
```

**frappe_docker location:** `/opt/frappe_docker` is only the default. `build-image.sh` and `create-site.sh` both honour `FRAPPE_DOCKER_DIR` (e.g. `FRAPPE_DOCKER_DIR=$HOME/frappe_docker bash deploy/build-image.sh` on a host without write access to `/opt`); the checkout is verified by `pins.py verify-frappe-docker` wherever it lives, and the Compose `-f` paths in §3 then use the same directory.

[`compose/Containerfile.ai-call-center`](compose/Containerfile.ai-call-center) is our own multi-stage Containerfile, **derived minimally from** frappe_docker v4.2.0 [`images/custom/Containerfile`](https://github.com/frappe/frappe_docker/blob/v4.2.0/images/custom/Containerfile). The upstream file cannot consume verified sources: it runs `bench init --frappe-branch <tag> --apps_path`, which clones frappe and every app by tag inside the build and strips `.git`, and it installs unpinned `frappe-bench`, Node (`nvm install 24`) and Yarn. Our differences:

1. **Sources by commit.** The builder stage runs `pins.py fetch` (by SHA, HEAD asserted) and then hands the verified local checkouts to Bench 5.31.1: `bench init --frappe-path /home/frappe/verified/frappe` (no `--frappe-branch`, so Bench never resolves a tag) and `bench get-app /home/frappe/verified/<app>` for erpnext, crm, telephony, helpdesk and insights. Bench clones the local path, so `apps/<app>` keeps the verified commit; `pins.py verify-apps` asserts it before `.git` is removed. `apps/ai_call_center` is copied from this repository.
2. **Tooling pinned and verified.** `frappe-bench` from the hash-locked [`requirements-bench.txt`](requirements-bench.txt) (`pip --require-hashes`), then `bench --version` asserted; Node from the sha256-verified official tarball (placed where upstream's nvm layout puts it, so `PATH` is unchanged); Yarn from the sha512-verified npm tarball; the wkhtmltopdf `.deb` sha256-verified; the `# syntax=` frontend pinned by digest.
3. **frappe_docker resources** (nginx template, entrypoints) come from a named build context that is a `git archive` of the verified frappe_docker commit.
4. One build (no separate `custom-base` image); assets are built once with `bench build` after all apps are present.
5. **NLTK data for Helpdesk search (P-104, P-131).** `/usr/share/nltk_data` holds the three names that Helpdesk search checks, so `bench migrate` and the scheduled corpus job do not download them. Only the POS tagger `taggers/averaged_perceptron_tagger_eng` is the real NLTK package, pinned to one `nltk/nltk_data` commit and checked by sha256. `tokenizers/punkt_tab` and `corpora/brown` are placeholder zips written by the build, each holding one README text; `tokenizers/punkt_tab/english/` holds four empty files. The real packages are not in the image. Helpdesk search therefore has no noun phrases (its `MissingCorpusError` is caught) and falls back to single nouns. [`check-image-offline.sh`](check-image-offline.sh) proves this offline during the build.
6. **procps.** The image installs `procps`, so `ps` exists for the flow-server PID check (`frappe/flow/daemon/lifecycle.py`, P-121).

[`build-image.sh`](build-image.sh) steps: `pins.py validate --containerfile`; fetch frappe_docker by SHA if absent, then `pins.py verify-frappe-docker`; `git archive` it to a temp context; `docker buildx build --load` with every pin passed as a build arg from `pins.json` (the Containerfile's ARGs have no defaults, so bypassing the script fails); smoke test: `bench --version` = 5.31.1, `node --version`, `yarn --version`, and `bench version` app versions = `pins.json` versions (+ `ai_call_center 0.0.1`). Extra `docker buildx build` arguments (e.g. CI cache flags) go after `--`.

## 3. Compose Stack and Overrides

Upstream frappe_docker v4.2.0 Compose files are combined at runtime with local overrides, reading the **same verified** `/opt/frappe_docker` tree (`create-site.sh` re-runs `pins.py verify-frappe-docker` before every use):

- Base: [`compose.yaml`](https://github.com/frappe/frappe_docker/blob/v4.2.0/compose.yaml)
- MariaDB (required; CRM/Helpdesk/Telephony are untested on PostgreSQL): [`overrides/compose.mariadb.yaml`](https://github.com/frappe/frappe_docker/blob/v4.2.0/overrides/compose.mariadb.yaml)
- Redis: [`overrides/compose.redis.yaml`](https://github.com/frappe/frappe_docker/blob/v4.2.0/overrides/compose.redis.yaml)
- Digest pins for MariaDB and Redis: [`compose/compose.pins.yaml`](compose/compose.pins.yaml). `redis-cache` runs `redis:8.6.8-alpine`, not Redis 7, because Helpdesk's knowledge-base search builds its index with `FT.CREATE` (RediSearch) on `redis_cache`; Redis 8 bundles that module, and upstream frappe_docker v4.2.0 uses Redis 8 too. `redis-queue` stays on `redis:7.4.12-alpine`: its volume holds queued jobs, and the search index does not need it. Redis 8 is tri-licensed (RSALv2, SSPLv1 or AGPLv3). Without RediSearch, Helpdesk's scheduled job `helpdesk.search.build_index_if_not_exists` fails on every tick and article search returns nothing. Moving `redis-cache` between these two images (`up -d --no-deps --force-recreate redis-cache`) starts it with an empty cache in both directions: the 7.4 image declares an anonymous `/data` volume, the 8.6.8 image does not, and Compose does not carry the data across. Unexpired sign-ins continue, because Frappe reloads sessions from MariaDB. Afterwards restart `backend`, `queue-short`, `queue-long` and `scheduler` (Frappe's in-process cache does not recover when Redis is replaced), then `frontend`, and rebuild the article index with `bench --site <site> execute helpdesk.search.build_index_if_not_exists`. Verify with `redis-cli FT._LIST` (one entry ending in `helpdesk_idx`). Rollback is the previous pin with the same recreate.
- Loopback-only HTTP publish (`127.0.0.1:8080`, replacing upstream `overrides/compose.noproxy.yaml` which binds `0.0.0.0`): [`compose/compose.noproxy-local.yaml`](compose/compose.noproxy-local.yaml)
- Flow daemon service and its shared socket volume (section 14): [`compose/compose.flow-server.yaml`](compose/compose.flow-server.yaml), layered after `compose.pins.yaml`

### Environment file contract (shared by Compose and `create-site.sh`)

Copy [`compose/.env.example`](compose/.env.example) to `deploy/compose/.env` and replace every `CHANGE_ME_*` value. The **same file** is passed to Compose (`--env-file`) and to `create-site.sh`, so both must read identical values. [`lib/envfile.py`](lib/envfile.py) therefore accepts only the dotenv subset on which both parsers agree and **rejects** anything else with the line number:

- blank lines and full-line `#` comments;
- `KEY=VALUE`, `KEY` = `[A-Za-z_][A-Za-z0-9_]*`, no spaces around `=`, no `export`, **no duplicate keys**;
- `VALUE` unquoted (no whitespace, quotes, `#`, `$`, `\`, backtick), `'single-quoted'` (no `'` inside) or `"double-quoted"` (no `"`, `$`, `\`, backtick inside) — i.e. **no inline comments, no interpolation, no escapes, no multi-line values**.

`create-site.sh` also refuses to run while `DB_PASSWORD`, `ADMIN_PASSWORD` or `N8N_ENCRYPTION_KEY` is empty or still a `CHANGE_ME*` placeholder.

```bash
FRAPPE_COMPOSE=(
  docker compose -p frappe
  --env-file deploy/compose/.env
  -f /opt/frappe_docker/compose.yaml
  -f /opt/frappe_docker/overrides/compose.mariadb.yaml
  -f /opt/frappe_docker/overrides/compose.redis.yaml
  -f deploy/compose/compose.pins.yaml
  -f deploy/compose/compose.noproxy-local.yaml
)
"${FRAPPE_COMPOSE[@]}" up -d                       # DEFERRED
docker compose -p n8n --env-file deploy/compose/.env -f deploy/compose/compose.n8n.yaml up -d   # DEFERRED
```

## 4. Site Creation, Resume and App Installation

Once `db` is healthy and `configurator` has exited, run (DEFERRED):

```bash
bash deploy/create-site.sh        # optional: SITE_NAME=…, DB_USER_HOST_SCOPE=…, ENV_FILE=…
```

Preflight: the env-file contract above; frappe_docker tree verified; `sites/common_site_config.json` must **not** contain `root_password`, `mariadb_root_password` or `admin_password` (otherwise `bench new-site` would not prompt and the two stdin answers would be misread). Passwords are fed to `bench new-site` over stdin (`exec -T`; frappe v16.56.0 prompts for the MySQL root password, then the Administrator password) and never appear as CLI arguments.

The script is safe to re-run and distinguishes three site states:

| State | Detection | Action |
|---|---|---|
| (i) absent | `sites/<site>` does not exist | `bench new-site`, then install apps |
| (ii) partial | directory exists but no `site_config.json`, or `bench --site <site> list-apps` cannot connect | **stop** with recovery instructions; never deletes anything |
| (iii) bootstrapped | `site_config.json` present and `list-apps` succeeds | skip `new-site`; install only apps missing from `list-apps` |

**Safe recovery for (ii):** inspect `sites/<site>` and the `db_name` in its `site_config.json`. If it is a failed first creation with no data to keep, drop it explicitly with `"${FRAPPE_COMPOSE[@]}" exec backend bench drop-site <site> --no-backup --force` (prompts for the MariaDB root password), or move the directory aside and drop its database by hand, then re-run the script. If the database is merely unreachable, fix connectivity and re-run.

Apps are installed in dependency order — `telephony` (required by `helpdesk`), `erpnext`, `crm`, `helpdesk`, `insights` (configured per §5.1), `ai_call_center` (requires `erpnext` + `helpdesk`) — followed by `bench migrate` and `bench version` on every run. `ai_call_center` seeds its synthetic data from `ai_call_center/seed/` on install and every migrate (see [`../apps/ai_call_center/README.md`](../apps/ai_call_center/README.md)).

**Encryption key and the service user's API key (FND-02):** `create-site.sh` persists the site's `encryption_key` (`bench execute frappe.utils.password.get_encryption_key`, output discarded) before installing apps. Frappe v16.56.0 creates that key lazily on first use, and request-serving processes cache `site_config.json` for up to 60 s (`frappe.config._cached_get_site_config`); a worker whose cached config predates the key generates a *different* key and overwrites `site_config.json`, after which secrets encrypted under the first key fail with "Encryption key is invalid". This is what made API secrets generated about a minute after site creation unusable during FND-02's first host phase. With the key persisted at creation time no process can see a key-less config. The seeded service user `ai-receptionist@example.test` (role `AI Receptionist` only) ships **without** keys. Provision its key after `create-site.sh` has finished, as Administrator, either in Desk (User → Settings → API Access → *Generate Keys*; the secret is shown once) or from the CLI straight into a protected file — never onto a terminal or into the repository:

```bash
umask 077
"${FRAPPE_COMPOSE[@]}" exec -T backend bench --site demo-clinic.localhost \
  execute frappe.core.doctype.user.user.generate_keys --args '["ai-receptionist@example.test"]' \
  > /path/to/secret-store/ai-receptionist.secret.json   # {"api_secret": ...}; the api_key is on the User
```

Store key and secret only in the receptionist runtime's secret store; rotate every 30 days and on exposure (ADR-032, docs/12 §1). If a site ever lost its key, regenerate the API keys after fixing `encryption_key` (old secrets cannot be recovered).

**MariaDB user host scope:** `bench new-site --mariadb-user-host-login-scope` defaults to `DB_USER_HOST_SCOPE=172.%.%.%`, which covers Docker's default bridge address pools (`172.17.0.0/16`–`172.31.0.0/16`) used by the Compose network. If the host's Docker daemon uses different `default-address-pools` (check with `docker network inspect frappe_default`), set `DB_USER_HOST_SCOPE` to match before creating the site; the scope is fixed into the DB user's grant at creation.

## 5. Resource Notes for `target demo host` (2C / 4T)

The target demo host (`target demo host`, 2 cores / 4 threads) is **below the recommended 4 vCPU / 16 GB** in the architecture specification. Mitigations:

- Reduce Gunicorn concurrency (`GUNICORN_WORKERS=2`, `GUNICORN_THREADS=2` in [`compose/.env.example`](compose/.env.example); drop to `GUNICORN_WORKERS=1` if RAM is tight).
- `frappe/insights` is a required app (owner decision 2026-12-10). `create-site.sh` installs it (it is in `APPS_IN_ORDER`) and then runs `bench migrate`. It is configured **only with the security settings in the next subsection**. No other analytics app is allowed on the demo host. Insights adds in-process Python dependencies to every Gunicorn worker that serves its pages, so its RAM cost must be measured on OMEN staging before it reaches the demo host.
- Keep n8n on SQLite ([`compose/compose.n8n.yaml`](compose/compose.n8n.yaml)) rather than adding a second database container.
- Keep LiveKit media on LiveKit Cloud rather than self-hosting LiveKit Server + TURN.
- Limit Frappe background workers to one short/default queue worker if memory pressure occurs.

### 5.1 Insights security settings (required)

Insights (`frappe/insights`, pinned in `pins.json`, installed by `create-site.sh`) reads the site database through Desk permissions. Its default configuration is not safe for ACC data, so every site where it is installed must have all of the following set. A site that does not match is not compliant.

1. **No Data Store copies of ACC doctypes.** Never mark an ACC doctype or any table that holds call, session, appointment or ticket data as stored (`stored = 1`). The Data Store `sync_tables` job copies rows with no per-user check. Enforced at run time: the `before_job` hook `ai_call_center.insights_security.refuse_protected_import_job` refuses Insights' Data Store import job for a protected table before it reads a row (see "Data Store import guard" below).
2. **AI Action Log is excluded** from every Insights data source, query and dashboard. Insights lists every site table on install and on every save of its `Site DB` data source, so on a site where `ai_call_center` is already installed (the Hub) the listing of `tabAI Action Log` appears by itself; the hook below deletes that unstored listing row (see "Remediation" below). A stored copy, or a query, chart or dashboard that names the log, fails the migrate. Its read access and retention are still open (L14, `docs/15`). Management may use the count-only `ai_actions_audited` metric from `mis.py` instead. The other AI DocTypes that have a table (`AI Confirmation`, `AI Event Delivery`, `AI Handoff Grant`, `AI Management Proposal`, `AI Operation`, `AI Operation Event`, `AI Session`, `AI Verification Challenge`) stay listed in `Insights Table v3` on purpose. Setting 2 excludes only AI Action Log; a listing gives no access (Insights reads a site table through the reader's Desk permissions and refuses a reader who has none); setting 7 keeps both Insights roles without a permission on them; setting 1 forbids a stored copy of any of them.
3. **No public dashboards.** Share dashboards only with named roles.
4. **`Run as owner` is off** on every chart and dashboard. With it on, the chart runs with the owner's rights and ignores the reader's Desk permissions.
5. **Native SQL and scripts are admin-only.** Grant `Insights Admin` to one or two named people only.

Also: grant `Insights User` only to named management users. That role makes the user a System User with Desk and MCP sign-in, so it must be reviewed against the MCP-execute-disabled rule. No AI principal receives any Insights role. Insights must not read `TP Call Log` numbers or transcripts, nor the free-text `reason` and `details` fields.

Settings 1 to 5 are checked on every `bench migrate` by the `after_migrate` hook `ai_call_center.insights_security.assert_compliant`. When Insights is installed and its content breaks one of them, the migrate fails.

**Remediation (final OMEN rehearsal F-1, 2026-12-11).** `assert_compliant` does not only throw. In order: (1) it writes `allow_download = 0` and commits, so a later failure cannot roll the setting back to Insights' shipped `1`; (2) it deletes the `Insights Table v3` rows that list `AI Action Log` and are not stored, and commits; (3) it reads the site again and throws on whatever is still non-compliant (a stored copy of the log, a query, chart or dashboard that names it, every other setting). A remediation that removes nothing therefore still fails the migrate. Two doc events keep the listing from coming back: `insights_security.purge_action_log_tables` (`Insights Data Source v3` `on_update`; Frappe runs it right after Insights' own `update_table_list`, also during `sync_fixtures` on every migrate) and `insights_security.refuse_action_log_table` (`Insights Table v3` `validate`: a document INSERT of such a row is refused; a save of an existing row is not, because Insights' own import ends with a save that sets `stored = 1`, and refusing it would hide a Data Store copy). Insights' "Update Tables" call (`insights.api.data_sources.update_data_source_tables`) writes with `frappe.db.bulk_insert`, which fires no document event, so `upstream_guard.insights_update_data_source_tables` (an `override_whitelisted_methods` wrapper) runs the native and then the same purge in the same request. Any `Insights Table Import Log` entry for AI Action Log, of any status, fails the migrate as a breach of settings 1 and 2 (a Data Store copy may exist; remove the copy and the log). Apps install in the order `ai_call_center`, then `insights`, so content a future Insights upgrade ships is checked at the migrate after it, not the same one. Runbook 8.9a: after the fix also confirm that no `Insights Table Import Log` row exists for `tabAI Action Log`. The row is a listing only: Insights reads site tables through Desk permissions whether or not the row exists, and setting 7 keeps every Insights role without a permission on an AI or protected DocType. Insights does not block native SQL for an Insights User, so setting 5 is detected after the fact and not prevented.

**Data Store import guard (setting 1 at run time).** Insights 3.51.2 copies a table into its Data Store in one background job, `execute_warehouse_table_import` (`data_warehouse.py`). Five paths queue it: `insights.api.data_store.import_table`; the `Insights Table v3` method `import_to_warehouse`; the `Insights Query v3` method `refresh_stored_tables`; the scheduled `insights.api.data_store.sync_tables`, for rows already stored; and any run of a query with `use_live_connection` = 0 over a table not stored yet. That field's DocType default is 0 while the Insights UI creates queries with 1, so a query created through the API or a script takes this path.

The `before_job` hook refuses that job for exactly the tables setting 1 protects (`boundary.AUDITED_DOCTYPES`, `TP Call Log`, `HD Ticket`, `Appointment`, `Contact`, and every `AI ` table), before it reads a row. No copy and no `Insights Table Import Log` row is written; other tables import as before. A user sees a normal answer to the call that asked for the import. The job fails in the worker with the refusal message, and a query left on the Data Store shows no rows for that table; the fix is to set that query to the live connection.

`enable_data_store` only hides the Data Store page and the per-query switch in the Insights UI; it does not stop imports, so the guard above is the control. A copy made before the guard existed is not removed by it: clear it with the `Insights Table v3` method `clear_warehouse_data` (Insights Admin), which drops the copy and sets `stored = 0`. Until then the migrate fails on setting 1, and the scheduled sync queues a refused job on every tick.

Two more rules (owner decisions 3 and 4, 2026-12-10) are enforced by the same hook:

6. **No data download for ordinary users.** `Insights Settings.allow_download` is written to `0` on every migrate, and a site where it is on is reported as non-compliant. Insights 3.51.2 reads it in `permissions.can_download` for every user; only users Insights treats as admins can still download: Administrator, members of the Insights admin team and every System Manager (`insights_team.is_admin`, Insights 3.51.2). A staff account given System Manager for an unrelated reason therefore keeps CSV/XLSX, image and preview access.

   **Run `bench migrate` right after `bench install-app insights`.** Insights ships `allow_download` on (default 1), so downloads and dashboard images stay open until the next migrate writes it to `0`. That migrate passes on a site where `ai_call_center` is already installed: the hook deletes the `tabAI Action Log` listing that Insights has just created instead of failing on it (before this fix it failed and left `allow_download` at 1). Afterwards verify it: `bench --site <site> execute frappe.client.get_single_value --kwargs "{'doctype': 'Insights Settings', 'field': 'allow_download'}"` must print `0`. Toggling it back on in Insights Settings at runtime reopens downloads and images until the next migrate. `deploy/create-site.sh` migrates after installing; an in-place upgrade of an existing site must do the same.
7. **No AI or Flow access through Insights.** Neither Insights role (`Insights User`, `Insights Admin`) may be an AI or Flow access role, and neither may hold a DocPerm or Custom DocPerm on an AI, protected or native protected DocType (`HD Ticket`, `Appointment`, `Contact`, `TP Call Log`). AI access comes only from the separately authorized Flow role.

**Dashboards are deferred.** Insights is installed and configured, but no dashboard, chart or query is shipped. The MIS/DSS requirements must be determined and approved by the owner first (owner scope correction, 2026-12-10). Settings 1 to 7 already apply to any dashboard someone creates in the meantime.

**Guarded Insights endpoints (owner decisions 3 and 4).** Two Insights 3.51.2 gaps are closed by `override_whitelisted_methods` wrappers in `ai_call_center.upstream_guard` (`GUARDED_UPSTREAM_CALLS`), which apply on every route (`/api/method`, `/api/v2`, MCP `call_method`, Flow `call_api`):

- `insights.api.view.get_dashboard_image` (POST) and `get_dashboard_preview` (GET) draw or serve a dashboard as a JPEG and never call Insights' `can_export`, so setting 6 did not cover them. They are now refused unless Insights' own `can_download()` passes for the caller, so while `allow_download = 0` only Administrator, Insights admin-team members and System Managers can use them (Insights 3.51.2 `is_admin`). Dashboard card thumbnails are therefore off for ordinary users (Insights falls back to a placeholder); re-enabling them is a separate owner decision.
- `insights.api.ai.search.search_content`, `search_columns`, `insights.api.ai.lineage.describe_query` and `insights.api.ai.verify.verify_workbook` are refused for every caller, System Manager and Administrator included. No Insights screen calls them.
- **Row reads (Option C-M, owner ruling 2026-12-10).** Rows beyond the chart as saved are gated: a page past the first, the reader's own sort or card filter, `get_chart_count`, `get_drill_data`, `get_drill_rows_values`, `get_drill_rows_range`, and the dashboard and card value lists (`get_filter_values`, `get_filter_range`, `get_card_values`, `get_card_range`) are open only to Administrator, System Managers and Insights admin-team members (Insights' `can_download()`) and to users with the `AI Operations Manager` role (`upstream_guard.INSIGHTS_ROW_READ_ROLES`). Everyone else gets the chart as saved: page 1, the saved order, no card filter. Every caller is capped at 10 pages (`INSIGHTS_MAX_PAGE`). A row reader who is not an administrator is limited to 20 calls per minute and 300 per day (`INSIGHTS_ROW_CALLS_PER_MINUTE` and `INSIGHTS_ROW_CALLS_PER_DAY`), counted together across these endpoints by Frappe's rate limiter. The Builder's `insights.api.authoring` row reads are administrator-only. Downloads and dashboard images keep `can_download()` alone.

Re-check these lists on every Insights pin bump (new `api/ai/*` modules, new whitelisted export, image or row methods). `tests/test_insights_row_read.py` pins the whitelisted endpoints of `insights/api/view.py` and `insights/api/authoring.py` and compares them with the installed source whenever Insights is installed. Also confirm that the Data Store import job's dotted name still equals `insights_security.DATA_STORE_IMPORT_JOB` and that no new code path writes the Data Store.

**Known limitations (each needs an owner decision; none is fixed here):**

- Insights methods are not reachable via MCP or Flow (the native MCP and Flow `call_api` allowlists do not include Insights methods); re-check if those allowlists or the pilot role change.
- Insights' own row-read rule (`can_read_rows`) lets any reader who can open a chart page past it, so setting 6 covers file downloads only and the row wrappers above (Option C-M) do the limiting. The same rows are also reachable as controller (document) methods, which `override_whitelisted_methods` does not cover, so `upstream_guard.check_insights_doc_methods` gates them in the boundary's document-method hook on every route (v1 and v2 `run_doc_method`, `/document/<dt>/<dn>/method/<m>`, the resource `run_method`, `cmd`): `Insights Query v3` `execute`, `get_count`, `get_distinct_column_values`, `get_column_range` and `profile_column` are administrator-only; `Insights Dashboard v3` `get_distinct_column_values` and `get_filter_column_range` follow the row-read rule above (administrators, and `AI Operations Manager` within the same windows); an Insights DocType named with an unresolvable method is administrator-only. See `docs/12` §1.11. Known limitations (non-blocking; check on the OMEN rehearsal site): (1) a table card's count call (`get_chart_count`) spends one call of a row reader's 20-per-minute budget, so a dashboard with about ten table cards reaches the limit on a second load within a minute, and an ordinary user's table cards show a refused count; (2) `can_download()` is true for every reader without an Insights role whenever `Insights Settings.allow_download` is 1, and `assert_compliant` resets that setting only on migrate, so an administrator who turns it on between migrations opens full, uncounted row reads (a runbook check, inherited from #57); (3) the wrappers are not guest methods, so a guest loses chart data (Public and Everyone dashboard visibility are already forbidden by setting 3); (4) ordinary users lose the filter and card value pickers, and date presets come from `get_filter_range` and `get_filter_values` with a granularity, so check on the rehearsal site that ordinary readers' dashboards stay usable, and take a narrow exception (for example granularity-only period lists) to the owner if not; (5) the document-method gate does not read a `page` argument, so an administrator's `Insights Query v3.execute` is not page-capped (an administrator can download the full result anyway), and the Insights methods are not reachable via MCP or Flow (the native MCP and Flow `call_api` allowlists do not include Insights methods); re-check if those allowlists or the pilot role change (README 5.1). Re-enabling dashboard card thumbnails for ordinary users (they are off, see above) is an open owner decision.

The exact Insights setting names are to be confirmed on OMEN staging before the first real-data use. Source: `frappe-upgrade/R3-INSIGHTS.md (owner workspace, not in this repo)` and `R6-INFRA-SECURITY.md` section 5.

## 6. Verification Scope and Deferred Steps

- **WF-02 CI (GitHub Actions, `ubuntu-24.04`-equivalent containers):** builds a fresh test site from the same `pins.json` through the same `pins.py fetch` / `verify-apps` path (frappe + all apps verified by SHA before use, Bench version asserted), installs all apps, migrates, verifies the seed, runs `bench run-tests --app ai_call_center` once per shard on every event, and **twice on the same site** (re-runnability, then the residue check) on `merge_group` runs and on push-to-`main` runs that change `deploy/pins.json` or `agent/uv.lock` only (PR runs do one pass), and builds the image by running `deploy/build-image.sh` itself (in-image SHA verification + smoke test). It does **not** exercise Docker Compose, n8n or `create-site.sh`. The n8n workflow exports and `compose.n8n.yaml` are checked offline only, by `tests/test_n8n_contract.py` in the gateway test job (§7). (Runs on GitHub-hosted runners.)
- **Product host (DEFERRED until owner confirmation):** running `build-image.sh` and `create-site.sh` on the host, starting the Compose stack and n8n, and capturing `bench version` there.
- **Interop checks belong to later tickets**, not FND-01: `Customer` ↔ `HD Customer` sync and `TP Call Log` visibility on `HD Ticket`/`Contact` (**KB-TKT**), `Appointment` + `Event` creation and double-booking behaviour beyond the capacity test (**BOOK-03**), and telephony call flows (**CALL-01**).

## 7. n8n Activation on the product host (AUTO-02 chunk e)

> **Status:** written for the product host; **not executed by this branch.** Offline proof is limited to `tests/test_n8n_contract.py` (static checks of the workflow JSON and of [`compose/compose.n8n.yaml`](compose/compose.n8n.yaml)). The live proofs E2E-13, E2E-23 and E2E-36 with a running n8n are **not** claimed. Open items: [`../n8n/README.md`](../n8n/README.md) "To verify on the product host".

Secrets are provisioned on the host only (n8n's encrypted credential store, Frappe's `__Auth`), never in git, never on a command line or terminal output. Only credential **names** appear below.

1. Start the Frappe stack first (§3, project `frappe`); its default network `frappe_default` must exist (`docker network inspect frappe_default`). Set `N8N_ENCRYPTION_KEY` and `N8N_WEBHOOK_URL` in `deploy/compose/.env`, then start n8n with the §3 command. [`compose/compose.n8n.yaml`](compose/compose.n8n.yaml) attaches n8n to `frappe_default` as an external network (Frappe reaches `http://n8n:5678`, n8n reaches `http://frontend:8080`), publishes `127.0.0.1:${N8N_PORT}` only, allows the Code node the built-in `crypto` module only (`NODE_FUNCTION_ALLOW_BUILTIN=crypto`), prunes executions older than 168 h, and has a `/healthz` healthcheck.
2. In n8n (via the loopback port, e.g. an SSH tunnel), create the owner account, then the three Data Tables and two credentials listed in [`../n8n/README.md`](../n8n/README.md): `AI Call Center signing secret` (Crypto) and `AI Call Center ai-automation API key` (Header Auth).
3. Generate the `ai-automation@example.test` API key as Administrator (as for the receptionist in §4, into a protected file) and enter it only into the `AI Call Center ai-automation API key` credential.
4. Generate one random signing secret (≥ 32 characters) on the host; enter it into the `AI Call Center signing secret` credential and into Frappe from `bench console` with `delivery.configure(endpoint_url="http://n8n:5678/webhook/ai-call-center/events", signing_secret=<read from the protected file>, enabled=True)`. Never paste it into a shell argument.
5. Import [`../n8n/workflows/ai-call-center-error-callback.json`](../n8n/workflows/ai-call-center-error-callback.json), then [`../n8n/workflows/ai-call-center-event-router.json`](../n8n/workflows/ai-call-center-event-router.json); bind each node's credential by name; check the router's error workflow setting; activate both.
6. Live checks to record as evidence (not done here): a signed synthetic `ticket.resolved` reaches `delivered`; a wrong signature and a stale timestamp get 401 with no Data Table row; `followup.requested` without consent sends nothing (E2E-23); an n8n failure reaches Frappe as `retryable_failure` and the ticket is unchanged (E2E-13); a lost acceptance becomes `unknown` and a late callback delivers once (E2E-36).

## 8. Refreshing acc-demo

`refresh.sh` deploys a commit that is on `origin/main` to the running acc-demo compose project, migrates, verifies and writes an evidence file. It is owner-attended: it takes a new backup on every run, never runs `down`, never removes volumes, and never touches n8n's data or the db and redis containers. Its gates and messages are unchanged from the reviewed procedure; `--dry-run` prints every state-changing step without changing anything.

```bash
~/acc-demo/refresh/refresh.sh <SHA> [--dry-run] [--accept-divergence] [--set-reset-keys] [--with-fixtures] [--with-n8n] [--live-sha <SHA>] [--mem-floor-mib <MiB>]
```

What the recreate step does, in order (all with `--no-deps`):

1. The overlay's single ACC app source line is rewritten to `releases/<SHA>/apps/ai_call_center`. Both the legacy `app/ai_call_center` line and a previous release-tree line are accepted; anything else refuses.
2. `configurator` is recreated as a one-shot. The script waits (bounded) for it to exit and requires exit status 0. It is never waited on as healthy.
3. `backend`, `queue-short`, `queue-long`, `scheduler` and `websocket` are recreated together.
4. `frontend` is recreated after them. nginx resolves `backend:8000` and `websocket:9000` once, when it starts, so a backend recreate without a frontend recreate leaves 502s. The frontend entrypoint (`deploy/compose/acc-nginx-entrypoint.sh`) waits up to `ACC_DNS_WAIT_SECONDS` (default 120; it needs a compose overlay `environment:` entry to reach the container, `.env` alone has no effect) for the hosts named in `BACKEND` and `SOCKETIO` to resolve (`getent ahosts`) before nginx starts, skipping unset or empty values, `0.0.0.0`, `localhost` and IP literals, and not waiting at all if none is left. It polls every `ACC_DNS_POLL_SECONDS` (default 1), the deadline is shared by all names, and both settings need the compose overlay entry; the recreate order stays as written.
5. `/login` and `/api/method/ping` must both return 200 through the frontend, within at most thirty attempts (about 300 s of probes, plus up to 30 s per attempt for the address lookup when `ACC_FRONTEND_URL` is not set). Otherwise the script exits non-zero and prints the rollback procedure.
6. After migrate, every app-image service (the seven above) must run the image ID its configured image reference resolves to. A stale image fails the run.

**Flow (only when `dc.sh` renders the `flow-server` service; section 14).** The refresh reads the Flow state in its preflight and refuses while any Flow run is Paused. With the layer present it switches the Flow pilot off, waits for Running runs to finish (it never aborts one), stops every local daemon, writes `flow_server_manager` = `supervisor` and `flow_server_url` = `http://backend:8000` only where they differ, recreates the app services (they must mount `<project>_flow-runtime`), runs the callback migration (dry run, then apply), starts `flow-server` before `bench migrate`, runs the Flow checks, and restores the pilot switch only after the final health gate. Without the layer it leaves Flow ownership unchanged and skips these steps; a layer-less `dc.sh` with `flow_server_manager` = `supervisor` is refused. The Flow step needs `flow_cutover.sh` next to `postcheck.py` and refuses without it. When the layer is in use, the rollback text starts with the Flow steps. The scheduler watchdog (`ai_call_center.flow_watchdog`, every 5 minutes) only raises an Error Log row when the daemon does not answer; it never starts it.

Step b builds the release tree `releases/<SHA>/` with umask 022, so the container's user can read it, and sets `u=rwX,go=rX` on it, also when a tree built earlier is reused. A failing `git archive`, `tar` or `sha256sum` stops the run there. Before the backup, the script proves that every entry of the tree is readable by other users (directories searchable) and that the `releases` folder itself is searchable by other users. If the `releases` folder is not searchable, the script refuses with `REFUSED:`; the running stack has not been changed. Make the folder searchable (`chmod o+x`) and rerun. Backups, snapshots and evidence keep umask 077.

The rollback copy `snapshots/pre-refresh-<ts>/compose.acc-demo.yaml.before` is saved before the overlay changes and names the previously live app source, even when the overlay was repointed by hand earlier.

Environment (all optional):

| Variable | Default | Meaning |
|---|---|---|
| `ACC_DEMO_DIR` | `$HOME/acc-demo` | the deployment directory (`dc.sh`, `compose.acc-demo.yaml`, `secrets/`, `snapshots/`, `evidence/`) |
| `ACC_REPO_DIR` | `$HOME/projects/ai-call-center-mvp` | the checkout that holds `origin/main` (read with `git archive`) |
| `ACC_REFRESH_DIR` | `$ACC_DEMO_DIR/refresh` | where `postcheck.py`, `fixtures.py`, `compose.n8n.override.yaml` and the lock file live |
| `ACC_FRONTEND_URL` | the host address compose publishes for the frontend's port 8080 | base URL for the frontend health check |
| `FRONT_HEALTH_ATTEMPTS`, `FRONT_HEALTH_INTERVAL`, `FRONT_HEALTH_MAX_TIME` | `30`, `2`, `4` | bounds of the frontend health check (seconds) |
| `FRONT_DISCOVERY_MAX_TIME` | `30` | bound of each frontend address lookup (seconds); a failed lookup is retried on the next attempt |

**Installing a new version on the Hub** (the script is copied, not run from the repository; keep the old files as backups):

```bash
cd ~/acc-demo/refresh
TS=$(date -u +%Y%m%dT%H%M%SZ)
cp -p refresh.sh "refresh.sh.bak-$TS"
cp -p postcheck.py "postcheck.py.bak-$TS"
cp -p fixtures.py "fixtures.py.bak-$TS"
cp /path/to/checkout/deploy/refresh.sh refresh.sh && chmod 755 refresh.sh
cp /path/to/checkout/deploy/refresh/postcheck.py /path/to/checkout/deploy/refresh/fixtures.py .
cp /path/to/checkout/deploy/lib/realtime_conf.py .
cp /path/to/checkout/deploy/lib/flow_cutover.sh .
bash -n refresh.sh && bash -n flow_cutover.sh
```

Before the first refresh after the Flow cutover change, copy `deploy/lib/flow_cutover.sh` into the Hub refresh directory (`cp <checkout dir>/deploy/lib/flow_cutover.sh <hub refresh dir>/`); the refresh refuses at preflight without it.

Re-running a refresh whose services already run the target release on their intended images skips the configurator and app-service recreate, still restarts `frontend` and runs its health check. A re-run after a partial failure past step d warns that the live backend already mounts the target: its new `.before` snapshot names the target, so use the snapshot from the run that first changed the overlay. Tests for the script are `tests/test_deploy_refresh.py` (static checks, and behavioural checks with stubbed docker, compose, curl and python; no Docker needed).

**Before a migration that changes the Frappe version:** expire approved-but-unexecuted management proposals so none can be executed afterwards (owner decision 13). Run as Administrator with traffic stopped and the scheduler paused: `bench --site <site> execute ai_call_center.management.expire_approved_before_migrate` is a dry run that lists the proposals; add `--kwargs "{'confirm': True}"` to expire them. Each one moves from `approved` to `expired` (never deleted, never executed) and gets one `AI Action Log` row (`management.proposal_lapsed`, reason `expired_before_migrate`); `executed`, `rejected`, `proposed` and `revoked` proposals are untouched. It is a bench-only action, not an HTTP method; re-run the dry run afterwards to confirm the list is empty.

### Acceptance fixtures and the session-day manifest (A-10)

`--with-fixtures` runs `refresh/fixtures.py` inside the backend container. It refuses unless the demo marker is set, is idempotent, and creates only synthetic `@example.test` users, teams, tickets, customers and appointments. Since A-10 it also does the following:

- **Due dates.** Every `demo-fx-*` ticket gets `response_by` and `resolution_by` set relative to run time (`DUE_HOURS`). `demo-fx-in-team-1`, `demo-fx-complaint-2` (Team A) and `demo-fx-out-of-team-1` (Team B) are overdue. `demo-fx-report-1` is overdue on response only. All others are on time. The dates are re-applied on every run, so the states stay true on the session day.
- **Free slots.** No fixture appointment is booked at 14:00, 15:00 or 16:00 on any weekday. The 10:00 appointment stays on every weekday, so the existing `postcheck.py` checks are unchanged. A candidate start is free only when no open appointment overlaps it: an open 13:45 appointment blocks 14:00. The slot length is `appointment_duration` from Appointment Booking Settings (30 minutes when unset). The manifest lists the free candidates per weekday. The writer reports a failure if a weekday has none left. Business hours and pool capacity are not checked by the writer.
- **Reruns.** The customer for each 10:00 appointment is chosen by weekday (Monday, Tuesday, …), not by position in the window. An open `demo-fx` appointment already at that date and time counts as present, whichever customer it names. A Sunday run followed by a Monday run therefore adds only the new Monday, and does not collide with the appointment the Sunday run made.
- **Failure output.** A failed step is printed as its label and the exception type name only (for example `ticket demo-fx-x: IntegrityError`). Exception messages are never printed, because they can carry values from the database.
- **Identities (orchestrator ruling 2026-12-08).** Labels as in `IDENTITY-MAPPING-DECISION-2026-12-08.md`:
  - `SUP-A` = `nod-feasibility-sup@example.test`, the supervisor used for the SUP-A acceptance checks. The writer never creates it, never adds it to `USERS`, and never changes its roles, keys or HD Agent records. If it is enabled and its roles other than automatic ones (`All`, `Guest`, `Desk User`) are exactly `AI Team Supervisor`, the writer adds it to Demo Support A, and nothing else. It never gets an `HD Agent` record. Otherwise it records `SUP-A missing or wrong role: skipped` (or `disabled: skipped`, or `active HD Agent: skipped`), and the manifest marks SUP-A not ready (`sup_a_ready: false`). An active `HD Agent` on SUP-A also makes `sup_a_ready` false at the end of the run, even if the membership step ran earlier. `sup_a_ready` is true only if the roles are still exact after the run. The run still exits 0.
  - `SUP-B` = `ai.supervisor@example.test`, the second own-team supervisor (Demo Support A, AI Team Supervisor only, no HD Agent).
  - `SUP-OUT` = `ai.supervisor.b@example.test`, the out-of-team supervisor (Demo Support B only, AI Team Supervisor only, no HD Agent). Created by the writer.
  - Why no HD Agent for supervisors: inserting an `HD Agent` runs Helpdesk's controller, which adds the `Agent` role. The SEC-02d hook then clears that user's API key and secret. Team scope and the AI Team Queue use `HD Team` membership only. Restricted supervisor principals are never valid reassign targets, so no supervisor needs an `HD Agent`. The writer refuses an `HD Agent` for any supervisor. `HD Agent` is created only for plain `Agent` staff (`support.one` to `support.four`).
  - Earlier runs may already have created `HD Agent` records for SUP-B and SUP-OUT. The writer does not delete them (existing records are never deleted), and it never modifies them. The gate fails while a supervisor (SUP-B, SUP-OUT, or SUP-A when it exists) has an **active** HD Agent, and `sup_a_ready` stays false while SUP-A has one.
  - **Clearing a leftover (manual, owner-approved step; not run by `refresh.sh`).** On the Hub, in Desk, open the `HD Agent` record for that supervisor and untick *Is Active* (deactivate it; do not delete it). Then re-run `refresh.sh --with-fixtures` or the verify-fixtures gate. Afterwards, check the supervisor's roles too: the gate requires exactly `AI Team Supervisor` for SUP-B and SUP-OUT, and non-automatic `AI Team Supervisor` only for SUP-A. Any extra role (for example `Agent`, which Helpdesk adds on insert) is removed by hand in Desk, with the owner's approval, never by the scripts. Log each change in the acceptance record.
  - `MIS` = `mis.mgr@example.test`, created by the seed split. The writer only reads it.
  - `STAFF-1` = `demo-agent@example.test` and `READBACK` = `acc.readback@example.test`. Read only.
  - `ops.manager@example.test` is still created for `postcheck.py`. It is a legacy refresh-fixture identity and is not used for SUP-A or MIS acceptance rows.
- **Manifest.** The writer prints one line, `@@MANIFEST@@{…}`. `refresh.sh` saves it as `fixtures-manifest.json` next to `fixtures.out` and prints its path. It holds:
  - `identities`: `SUP-A`, `SUP-B`, `SUP-OUT`, `MIS`, `STAFF-1` and `READBACK`, each with `user` (the Frappe User ID), `present`, `enabled`, `roles`, `hd_agent` and `teams`, read from the database. No keys, tokens or password fields.
  - `users` (each row keyed `user`, the Frappe User ID; schema 4 renames `appointments` to `bookings`), `teams`, `tickets` with IDs, team, assignees, due dates and `due_state`, `user_permissions`, `customers`, `bookings` (synthetic appointments: customer name and start time only, no contact fields) and `free_slots`.
  - `overdue_definition`, `overdue_ids`, `team_queues`. Two overdue lists are kept separate. `overdue_resolution` holds IDs whose `resolution_by` is past (`demo-fx-in-team-1`, `demo-fx-complaint-2`, `demo-fx-out-of-team-1`). `overdue_response` holds IDs that are overdue on response only (`demo-fx-report-1`), and it is never in `overdue_resolution`. The acceptance comparison uses the list its test case names.
  - `sup_a_ready`: true only when SUP-A is usable after the run.

  It contains no secrets and no contact details; the fixture phone number is not written.

Existing caveat, unchanged: an existing `@example.test` user whose roles differ from the fixture set is overwritten to those roles. The script never deletes records.

Tests: `tests/test_deploy_fixtures_manifest.py` loads `fixtures.py` with a stub `frappe` module. The stub models the Helpdesk rule (an `HD Agent` insert adds `Agent`) and the ERPNext capacity refusal. It covers the overdue set, the free-slot rule (including the 13:45 overlap and the booking duration), the HD Agent rule for supervisors, the Sunday-then-Monday rerun, the failure output (type names only, with a synthetic secret marker that must not reach stdout), the manifest contents and the refusal before any database call, and it checks that `refresh.sh` extracts only the marked line. It also covers an active `HD Agent` left on SUP-A (not ready). `tests/test_deploy_postcheck_supervisors.py` loads `postcheck.py` with a stub `frappe` and runs the supervisor checks: a clean site passes, an active `HD Agent` on SUP-B, SUP-OUT or SUP-A fails (an inactive one does not), and the SUP-A and SUP-OUT membership and role rules hold.

## 9. Operations: a stuck staff-session revocation (SEC-02d)

A staff user whose credential revocation did not complete is a Guest on every request until it does (fail closed; `docs/12` §1.7). The marker is a `tabDefaultValue` row with `defkey = 'ai_staff_session_revocation_pending'` (`staff_sessions.PENDING_KEY`) and the user as `parent`. The scheduler's one-minute sweep (`staff_sessions.retry_pending`) normally completes it within about a minute. If a user, Administrator included, stays locked out:

1. Find the marker: open `bench --site <site> mariadb` and run `SELECT parent, creation FROM tabDefaultValue WHERE defkey = 'ai_staff_session_revocation_pending';`.
2. Find and fix the cause. The sweep logs `staff session revocation retry failed` (exception type and frames only) to the `ai_call_center.staff_sessions` log in the bench `logs/` directory, once per user per minute. Typical causes: a stopped scheduler (check with `bench --site <site> doctor`, then `bench --site <site> scheduler resume`), Redis unreachable for the cache eviction, or a failing OAuth-token or API-key update.
3. Once the cause is fixed, run the sweep by hand: `bench --site <site> execute ai_call_center.staff_sessions.retry_pending`. It returns the number of revocations completed and only touches markers older than 60 seconds.
4. Confirm the marker is gone (step 1 returns no row) and that the audit row `staff_session_revocation` / `credentials_revoked` with `details.recovered` exists for the user.

Do not delete the marker row by hand: it is the only record that the old credentials may still be live.

## 10. Frappe v16.65 upgrade: approvals, QUERY and Automation (I6b)

Owner decision D1 (council 2026-12-10): before the Frappe v16.65 migrate, outstanding AI approvals are expired.

**Why.** Frappe v16.65 stores `sha256(sid)` where v16.56 stores the raw sid (`frappe/sessions.py:30, 286`, patch
`v16_0/hash_session_ids`). An approval bound to the old session form no longer matches after migration, so it fails
closed. The drain turns that into an explicit, audited expiry instead of a silent refusal.

**What runs.**

1. `before_migrate` (`hooks.py`) calls `ai_call_center.management.before_migrate_drain_approvals`, which expires every
   `AI Management Proposal` in status `approved` (proposed rows are not touched). It runs before any patch.
2. Bench-callable, for a manual run or to re-run after a failure:

   ```
   bench --site <site> execute ai_call_center.management.drain_outstanding_approvals
   ```

   It is idempotent and returns the drained names. Each expiry writes one `management.approval_drained` AI Action Log row.
3. `after_migrate` (`automation_guard.flag_automation_rows`) FLAGS, and changes nothing. Each enabled core **Automation
   Flow** or **Auto Repeat** that targets an ACC protected or audited doctype, or runs as (or is owned by) an AI role
   holder, gets one `Error Log` entry and one `automation.row_flagged` AI Action Log row (names only). The row stays
   enabled and unedited. At run time a write made by a flow run or an Auto Repeat to such a doctype, or as an AI
   principal, is refused (`automation_guard.guard_automation_write`, a `doc_events` `"*"` hook) and audited as
   `automation.write_refused`. Auto Repeats on ordinary doctypes are unaffected. Auto Repeat exists on v16.56.0 too, so
   its rows are flagged there; Automation Flow is new in v16.65.

**Order.** Enter maintenance mode, run the manual expiry from section 9 / decision 13, then migrate. The `before_migrate`
drain is the backstop and finds nothing left to do:

```
bench --site <site> execute ai_call_center.management.expire_approved_before_migrate --kwargs "{'confirm': True}"
bench --site <site> migrate
```

The drain commits once before it starts (Frappe runs `before_migrate` inside a transaction that already holds
uncommitted Module Def inserts; a rollback there would discard them), then isolates each proposal in its own
transaction.

**Check after migrate.**

```
SELECT status, COUNT(*) FROM `tabAI Management Proposal` GROUP BY status;   -- no 'approved' rows
SELECT action, reason, COUNT(*) FROM `tabAI Action Log` WHERE action IN ('management.proposal_lapsed', 'management.approval_drained') GROUP BY action, reason;   -- both names count: the manual expiry (expired_before_migrate) and the drain
SELECT target_doctype, target_name, reason FROM `tabAI Action Log` WHERE action = 'automation.row_flagged';  -- review each; reconfigure or retire it
```

**Known limitation.** The Automation guard does not cover Notification "set property after alert" or Assignment Rule
(System Manager surfaces outside the guard's scope).

**Owner-visible effect.** An approver with an approval in flight at cut-over must propose the action again. Nothing is
executed on the expired approval.

**Rollback.** Rollback is a database restore with the matching image, files, config and encryption key (council D1,
rehearsed on the OMEN). A restore returns proposals to their pre-drain state, which matches the old image's raw session binding.

**Verification status.** The pure policy, binding and verb tests (`test_i6b_http_verbs`, `test_i6b_approval_drain`,
`test_i6b_automation_policy`) run without a bench. The Frappe-site tests (`test_i6b_site_hardening`) need a bench and run
in the hosted `frappe-tests` shards.

## 11. Realtime (socket.io) settings

Live updates (Desk realtime, the Flow chat stream, the CRM and Insights pages) go through the `websocket` service, reached through nginx's `/socket.io` location. When the site is opened by an IP address or by a name other than the site name, or on a URL with a port, three settings decide whether they work. A socket refused by any of them is silent: the `/socket.io` polling handshake still answers 200, and the failure shows only when the page connects to the site's namespace.

| Setting | Where | Why | Applied by |
|---|---|---|---|
| `webserver_host` = `backend`, `webserver_port` = `8000` | `sites/common_site_config.json` | The websocket service authenticates each socket by calling Frappe (`frappe.realtime.get_user_info`). Without these keys it calls the request's Origin, which the nginx template sets to `FRAPPE_SITE_NAME_HEADER`; inside the websocket container that name does not reach the backend, so every socket fails with `Unauthorized: TypeError: fetch failed`. With them it calls `http://backend:8000` and names the site in `X-Frappe-Site-Name`. | `create-site.sh` (then restarts `websocket`, then `frontend`); `refresh.sh` step d (then recreates `websocket`, then `frontend`, and re-runs the frontend health check) |
| `socketio_port` = the published HTTP port | the site's `site_config.json` only | frappe-ui pages (Flow chat, CRM, Insights) connect to `host:<socketio_port>` whenever the page URL has a port, and take the number from the site configuration, which otherwise inherits the websocket's internal `9000` (not published). Never set it in `common_site_config.json`: the websocket server reads its listen port from there and must keep `9000`, where nginx sends `/socket.io`. Not set when the published port is 80 or 443: the page URL then has no port and the pages use the page origin. | `create-site.sh`, from `HTTP_PUBLISH_PORT` in `deploy/compose/.env` (default `8080`, as in `compose/compose.noproxy-local.yaml`); `refresh.sh` step d, from the host port compose publishes for the frontend's port 8080 |
| `/socket.io` sends `Host` = `${FRAPPE_SITE_NAME_HEADER}` | nginx template, `location /socket.io` | See "nginx `/socket.io` Host header" below. | `Containerfile.ai-call-center` edits the template at build time, with build-time guards (the image, not the host) |

Both scripts compare first and write only what differs, so a re-run changes nothing. [`lib/realtime_conf.py`](lib/realtime_conf.py) makes that decision: the config file is piped to it (never written to the host), and it prints only the settings above, never another key or value. The site setting is written before `bench migrate`, which clears the cached Desk boot info; open pages pick it up on their next reload (worker processes may keep the old value for up to a minute, see section 4). For a site reached by its own name on 80 or 443, the common keys change only the websocket's internal route to the backend (the `webserver_host` / `webserver_port` override in Frappe's `realtime/utils.js`), and the page URL has no port, so `socketio_port` is not used. `refresh.sh` needs `realtime_conf.py` in its directory (section 8) and refuses at preflight without it. A refresh rollback does not undo these keys; they are harmless for the earlier release.

**Checks.** `refresh/postcheck.py` (verify and verify-fixtures) adds three checks: the common `webserver_host` and `webserver_port`; the common `socketio_port` absent or `9000`; and the site's effective `socketio_port` equal to the published port that `refresh.sh` passes as `PUBLIC_HTTP_PORT`. That last check is recorded as not needed on 80 or 443, and as not checked when `refresh.sh` could not find the published port (it then warns and leaves `socketio_port` alone). `create-site.sh` re-reads both files after writing and stops if a setting did not persist.

**nginx `/socket.io` Host header.** The nginx template comes from the pinned frappe_docker commit: `Containerfile.ai-call-center` copies `resources/core/nginx/nginx-template.conf` to `/templates/nginx/frappe.conf.template`, and the frontend's entrypoint renders it at start. Its `location /socket.io` sends `Origin` = `<scheme>://${FRAPPE_SITE_NAME_HEADER}` but `Host` = `$host`, the host in the browser's URL. Frappe's socket.io server refuses a socket whose Host and Origin host names differ (`Invalid origin`), so with `FRAPPE_SITE_NAME_HEADER` set to the site name, every socket from a URL with another host (an IP address, another name) is refused, Desk realtime included. That location must send `proxy_set_header Host ${FRAPPE_SITE_NAME_HEADER};` instead (only there; `location @webserver` keeps `Host $host`). With the compose default (`FRAPPE_SITE_NAME_HEADER` unset, which compose turns into `$host`) the line renders as the stock `Host $host`, so a site reached by its own name is unchanged. The image makes this change: `Containerfile.ai-call-center` rewrites that one line in the template at build time (after the stock Origin line is found exactly once) and fails the build unless exactly one `Host $host` line remains. The change lands in the image, so a rebuilt image needs no bind-mounted copy of the template.

**Known limitations.**

- Helpdesk's pages take the socket.io port from their bundle, compiled at image build time, not from the site configuration, so `socketio_port` does not reach them: on a URL with a port other than 80 or 443, Helpdesk live updates stay unavailable. Not fixed here.
- If browsers reach the site through a proxy on a different explicit port than the published one, set the site's `socketio_port` to that port by hand (`bench --site <site> set-config -p socketio_port <port>`, then `bench --site <site> clear-cache`). A later `create-site.sh` or `refresh.sh` run sets it back to the published port.
- An existing `webserver_host` or `webserver_port` with another value is replaced by `backend` and `8000`.

Tests: `tests/test_deploy_realtime.py` (the helper, the postcheck realtime checks with a stub `frappe`, and static checks of `create-site.sh`, the README and the env template) and the realtime cases in `tests/test_deploy_refresh.py` (behavioural, stubbed docker and compose). No Docker, site or Frappe test is involved.

## 12. Voice worker container (receptionist, S1-2)

**A stop during a call may take up to 15 minutes, because the running call is allowed to finish; with no call it is immediate. Stop once and wait, and do not press Ctrl+C. A second stop or `docker kill` ends every running call at once.** Details and the check before a stop: *Stopping the worker* below.

Restart only when no call is live: a call that outlasts the 780 s is ended and its room deleted, also when a guest and a staff member are talking. Before a stop, look in the worker's log since its last start: `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> logs receptionist | grep -E "starting worker|draining worker" | tail -n 3`. A `draining worker` line after the last `starting worker` line, although nobody stopped the worker, means it has given up on LiveKit and is ending by itself. Do not stop it then: a stop would cut off the running call without its records. Wait for a NEW `starting worker` line: the container restarts by itself when the call has ended. Read the log as well as the health state: the container's check reports unhealthy only after the worker has been disconnected from LiveKit for more than 30 s, and Docker does not restart an unhealthy container by itself.

The AI receptionist's LiveKit worker (`agent/`) runs as a rootless container on the Hub instead of a workstation. Code and configuration only: nothing here is deployed by this change.

- **Build:** `bash deploy/build-receptionist.sh` builds the image from [`compose/Containerfile.receptionist`](compose/Containerfile.receptionist) (context allowlist: `compose/Containerfile.receptionist.dockerignore`). Its pins (`receptionist.*`, and the shared `image.python_base`) are read through `lib/pins.py`. uv is the version `agent/pyproject.toml` requires, fetched by its pinned SHA-256. The script prints the value for `RECEPTIONIST_IMAGE`.
- **Engine versions (required):** Docker Engine **28+** and Docker Compose **2.33.1+**. The `gw_priority` ingress pinning below needs both. Podman is **unsupported** for this file until the same ingress and isolation checks (below) pass there.
- **Run:** [`compose/compose.receptionist.yaml`](compose/compose.receptionist.yaml) (one service, `receptionist`). It runs as UID 10001 with a read-only root filesystem, all capabilities dropped and `no-new-privileges`; it uses no host network; `restart: unless-stopped`.
- **Healthcheck:** [`compose/acc-receptionist-healthcheck.sh`](compose/acc-receptionist-healthcheck.sh) (every 30 s, timeout 5 s, 5 retries, 60 s start period). It asks the worker's own health endpoint (`http://127.0.0.1:8081/`, livekit-agents, path `/`) for a 200. That answer is 503 at once before the first registration with LiveKit. After a registered connection is lost, it is 503 once the SDK's 30 s reconnect grace has passed. It is also 503 when the inference process is gone. A draining worker still answers 200 while it stays connected, because the drain does not change that answer; the guest endpoint, not this check, is what refuses new calls during a drain. The script checks the health endpoint even when the handoff endpoint is off. With the endpoint on it also needs a TCP connection to the listener. Each probe is limited to 2 s, follows no proxy variable and prints one short line on failure. Docker marks the container `unhealthy` only after 5 failed checks in a row, 30 s apart; failures during the 60 s start period do not count. So the mark comes minutes after the problem starts. Docker does not restart an unhealthy container: a restart is a decision for the operator, after the log check above.
- **Ports and network (topology):** the handoff listener is published only on the host loopback (`127.0.0.1:RECEPTIONIST_HANDOFF_PORT`). The container has two networks: `receptionist` (private bridge, the worker's fixed address `RECEPTIONIST_LISTEN_ADDRESS`, `gw_priority: 100`) and the external Frappe network named by `RECEPTIONIST_FRAPPE_NETWORK` (`gw_priority: 0`, Frappe must be up first, reached by service name). The listener binds `HANDOFF_ENDPOINT_HOST` = `RECEPTIONIST_LISTEN_ADDRESS` only.
  - *The Frappe network name:* `RECEPTIONIST_FRAPPE_NETWORK` is the network of the running Frappe stack, `<project>_default` (Compose names the default network of a project `<project>` as `<project>_default`). It has no default, so Compose refuses to start without it. Take it from the stack itself: `docker inspect --format '{{range $name, $net := .NetworkSettings.Networks}}{{$name}}{{"\n"}}{{end}}' <backend container of the Frappe stack>` prints the networks of its backend container; use the one ending in `_default`. Put it in the `--env-file` file (Compose reads it for the file's own variables), not in `RECEPTIONIST_ENV_FILE`. With a Frappe stack of project `frappe` it is `frappe_default`.
  - *Why not loopback inside the container:* a `127.0.0.1` bind inside a container cannot receive a published port, because published traffic arrives on the container's network address. So the listener binds its dedicated bridge address. The W2 loopback rule is kept at the host boundary (the published port is `127.0.0.1` only). The `receptionist` network holds the worker alone, so no sibling container shares the listener's network.
  - *Why the gateway priority:* Docker forwards a published port to the container's address on the network with the highest gateway priority. Without an explicit priority the choice between the two networks is not guaranteed, and if it picks the Frappe network, the published port reaches an address with no listener. `gw_priority` pins it to `receptionist`. Check 1 below proves the forwarding works after `up`.
  - *Why a sibling cannot connect:* a container on the Frappe network has no route to the `receptionist` subnet (Docker isolates bridge networks from each other), and the listener is bound only to the `receptionist` address.
  - The Hub's HTTPS front (W1) proxies to the loopback port.
- **Deploy verification (after `up -d`, with `HANDOFF_ENDPOINT_ENABLED=true`; the default stays `false`. If it was off, put it back after the check, but never with `GUEST_TOKEN_ENABLED=true`: the worker then refuses to start):**
  1. Host loopback reaches the listener, and the preflight is accepted for the staff origin. With a configured staff origin `<staff origin>` and the route `/handoff/room-token`, this must print `204 <staff origin>` (the status, then the echoed `Access-Control-Allow-Origin` header). The code returns `204` only for a configured staff origin, and echoes exactly that origin:
     `curl -s -o /dev/null -X OPTIONS -H 'Origin: <staff origin>' -w '%{http_code} %header{access-control-allow-origin}\n' http://127.0.0.1:<RECEPTIONIST_HANDOFF_PORT>/handoff/room-token`
     (`%header{}` needs curl 7.84 or newer.) A `403` here is a failure: the origin is not a configured staff origin. `000` means the published port is not reaching the listener.
     Then the POST check, with zero calls registered (the probe token is never issued, so it consumes no grant). This must print the body `{"result":"refused"}` followed by `403`. Every POST without a valid grant gets this exact refusal (wrong origin, bad content type, malformed body, unknown token, or no call), and the handler returns status `403`, never `200`:
     `curl -s -X POST -H 'Origin: <staff origin>' -H 'Content-Type: application/json' --data '{"handoff_token":"deploy-check-probe"}' -w '\n%{http_code}\n' http://127.0.0.1:<RECEPTIONIST_HANDOFF_PORT>/handoff/room-token`
  2. A sibling container on the Frappe network (`RECEPTIONIST_FRAPPE_NETWORK`) cannot connect to the listener. This must fail (timeout or refused):
     `docker run --rm --network <RECEPTIONIST_FRAPPE_NETWORK> --entrypoint python <RECEPTIONIST_IMAGE> -c "import socket; socket.create_connection(('<RECEPTIONIST_LISTEN_ADDRESS>', <RECEPTIONIST_HANDOFF_PORT>), 3)"`
  3. The container's `receptionist` address is the one set in the env file: `docker inspect -f '{{json .NetworkSettings.Networks}}' <container>` lists it under the `receptionist` network. Check 1 is the proof that the published port reaches it; inspect output alone does not show which network Docker forwards to.
  If check 1 returns `000` or check 2 succeeds, stop and do not enable the endpoint.
- **Startup refusals:** with `HANDOFF_ENDPOINT_ENABLED=true`, an invalid handoff configuration (a missing or bad `HANDOFF_STAFF_ORIGIN(S)`, port, or host) or a port already held stops the worker with a non-zero exit before it registers with LiveKit. The message names the variable only. Nothing is registered in that case, and `restart: unless-stopped` will keep retrying the same start: fix the env file first, then `up -d` again.
- **Listener lifecycle:** with `HANDOFF_ENDPOINT_ENABLED=true` the worker holds the port and starts the listener when it starts, before any call; with zero calls every request is refused (403). The default is off (`HANDOFF_ENDPOINT_ENABLED=false` in compose, and off in code).
- **Origins:** `HANDOFF_STAFF_ORIGINS` is a comma-separated list of exact origins (the Desk origin and the website's connected origin), at most 8, no wildcards, lower-cased and de-duplicated. `HANDOFF_STAFF_ORIGIN` (one origin) is still accepted; setting both is refused.
- **Secrets:** never in the compose file or the env file. Put one read-only file per variable into `RECEPTIONIST_SECRETS_DIR` (names: `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, `FRAPPE_RECEPTIONIST_API_KEY`, `FRAPPE_RECEPTIONIST_API_SECRET`, `FRAPPE_TRUSTED_RUNTIME_API_KEY`, `FRAPPE_TRUSTED_RUNTIME_API_SECRET`, `ACC_CALL_ADMISSION_KEY`). The entrypoint loads them at start and prints nothing. Values come through request_secret only.
- **`ACC_CALL_ADMISSION_KEY` (S1-3a, campaign admission).** The HMAC key that verifies the campaign admission JWT. Generate it on the Hub as 32 random bytes in base64url without padding, written to the file `ACC_CALL_ADMISSION_KEY` in the secrets directory with mode 600 (`umask 077; openssl rand -base64 32 | tr "+/" "-_" | tr -d "=\n" > "$RECEPTIONIST_SECRETS_DIR/ACC_CALL_ADMISSION_KEY"`; never print the value). It is mounted into the worker and the harness only, and it must differ from the hold-capability key and from `LIVEKIT_API_SECRET` (the config refuses an equal value).

Environment names and placeholders (values are never committed):

| Name | Where | Placeholder |
| --- | --- | --- |
| `RECEPTIONIST_IMAGE` | compose | printed by `build-receptionist.sh` |
| `RECEPTIONIST_ENV_FILE` | compose | `<uncommitted non-secret env file>` |
| `RECEPTIONIST_SECRETS_DIR` | compose | `<host directory, one file per secret>` |
| `RECEPTIONIST_SUBNET` | compose | `<private /29 or larger>` |
| `RECEPTIONIST_LISTEN_ADDRESS` | compose | `<fixed address inside RECEPTIONIST_SUBNET>` |
| `RECEPTIONIST_HANDOFF_PORT` | compose | `<port, same as HANDOFF_ENDPOINT_PORT>` |
| `RECEPTIONIST_FRAPPE_NETWORK` | compose (`--env-file`) | `<project>_default` of the running Frappe stack (no default; see above) |
| `HANDOFF_ENDPOINT_ENABLED` | compose (`--env-file`; it overrides `RECEPTIONIST_ENV_FILE`) | `false` by default |
| `HANDOFF_ENDPOINT_HOST` | env file | `<same as RECEPTIONIST_LISTEN_ADDRESS>` |
| `HANDOFF_ENDPOINT_PORT` | env file | `<same as RECEPTIONIST_HANDOFF_PORT>` |
| `HANDOFF_STAFF_ORIGINS` | env file | `<https://desk-origin>,<https://website-origin>` |
| `ACC_CALL_ACTION_KEY_FILE` | `--env-file` file | `/run/secrets/ACC_CALL_ACTION_KEY` (empty = the call-action route answers 503; section 16) |
| `ACC_CALL_ACTION_ORIGIN` | `--env-file` file | `<desk-origin>` (section 16) |
| `FRAPPE_BASE_URL` and the other agent variables | env file | see `agent/.env.example` |

- **Run order:** Frappe stack up → `build-receptionist.sh` → version check → `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> up -d`. `up -d` also stops a running worker that it recreates. A stop during a call may take up to 15 minutes, because the running call is allowed to finish; with no call it is immediate. Stop once and wait. Check first: *Stopping the worker*.
- **Version check (before `up`):** print the versions and stop unless both meet the minimums above (Engine 28.0.0 or newer, Compose 2.33.1 or newer):
  ```
  docker version --format 'engine {{.Server.Version}}'
  docker compose version --short
  ```
- **Rollback:** `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> down`. Nothing else depends on the service; the call path falls back to no handoff. A stop during a call may take up to 15 minutes, because the running call is allowed to finish; with no call it is immediate. Stop once and wait. Check first: *Stopping the worker*.

### Stopping the worker

A stop (`stop`, `down`, an `up -d` that recreates the container, or a host reboot) sends the worker a stop signal. The worker then takes no new calls and lets a running call finish, for up to 780 s (the `--drain-timeout` in `compose.receptionist.yaml`). Only then does it end a call still running, with its records (transcript, call log, cost), and exit. The container allows the whole stop 900 s (`stop_grace_period`). With no call running the stop is immediate.

1. **Check that no guest call is running.** Run both commands with the env file of this stack:
   ```
   docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> exec receptionist python -m receptionist.guest_ledger reconcile --db /var/lib/acc-receptionist/guest-ledger.sqlite3
   docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> exec receptionist python -m receptionist.guest_ledger status --db /var/lib/acc-receptionist/guest-ledger.sqlite3 --campaign <name>
   ```
   The first expires unused call tokens past their time. The second prints JSON. Go on only when `"present": true`, and `reserved`, `dispatched` and `active` are missing from `states` or are 0. `"present": false` means the wrong campaign name or database path, not "no call". `<name>` is `GUEST_CAMPAIGN` from the worker's env file, or `acc-ah-protocol` when it is not set. If the check is not clear, wait a few minutes and run both commands again: an unused token expires after 3 minutes, a call ends after 10 minutes at most. With `GUEST_TOKEN_ENABLED` not `true` the worker accepts no call: skip this step. A call can still start between this check and the stop; step 3 covers that.
2. **Stop the worker once.** Pass the timeout so that the wait is not cut short by a shorter default:
   ```
   docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> stop --timeout 900 receptionist
   ```
3. **Wait.** The worker lets that call finish. The command returns when the container has exited. To confirm, run `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> ps -a receptionist` and check that the state is `exited`.
4. **Never stop it a second time.** A second stop or `docker kill` ends every running call at once, without a goodbye or its records. Do not press Ctrl+C either: the container goes on stopping, but you no longer see when it has exited, and in a foreground `up` it is a stop of its own.

5. **Start it again** when the work is done, with the Frappe stack up first. A worker that was stopped by hand does NOT start by itself, also not after a reboot (`restart: unless-stopped`); until then no guest call is answered:
   ```
   docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> up -d
   docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> ps receptionist
   ```
   The second must show the state `running` and, after about a minute, `healthy`.

**Planned host reboot:** do steps 1 to 3, reboot, then do step 5. Rootless Docker runs under the host user's systemd, which may allow it only a few seconds at a reboot, whatever `stop_grace_period` says. So stop the worker first and wait until its container has exited. The host's own limit can be read with `systemctl show "user@$(id -u).service" -p TimeoutStopUSec`.

**What a killed call costs.** The caller hears the voice stop without a goodbye. The call has no transcript and no call-log end. At the next start of the worker, its reservation becomes `ambiguous` and the campaign is halted: every new guest call is refused until an operator settles it.

To settle it:
- `status` (step 1) shows `"halted": true` and `"halt_reason": "ambiguous"`.
- Find the reservation id. The ledger's own commands do not print it; this read-only query does (id, room, reserved minutes, reserved cost). Match the room with the provider's records:
  ```
  docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> exec receptionist python -c "import sqlite3; [print(*row) for row in sqlite3.connect('file:/var/lib/acc-receptionist/guest-ledger.sqlite3?mode=ro', uri=True).execute('SELECT id, room, reserved_minutes, reserved_cost_micros FROM reservation WHERE state = ?', ('ambiguous',))]"
  ```
- Settle it with the figures from the provider's records: `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> exec receptionist python -m receptionist.guest_ledger reconcile --db /var/lib/acc-receptionist/guest-ledger.sqlite3 --reservation <id> --minutes <M> --cost-micros <C>`. It prints `{"cleared": true}` when the row is settled. The campaign is unhalted only when no ambiguous row is left.

**Known limitations of a stop:**
- (L-91) A crash or an out-of-memory kill of the worker ends every running call as described above.
- (L-92) A power loss or an unplanned reboot does the same.
- (L-93) If Frappe is unreachable at the end of a call, the end writes are retried for up to 600 s. The 780 s drain limit cuts those retries short, and the shutdown then tries once more. What the shutdown itself still loses is in the stated limitations of [`agent/README.md`](../agent/README.md).

**First `up -d` after this change:** it stops the old container with its old 30 s limit. Stop the old worker with step 2 first, or run it only with no call running.

## 13. Demo Wren sidecar (S1-13)

The Demo Wren sidecar ([`wren-sidecar/`](wren-sidecar/README.md), started by [`compose/compose.wren-demo.yaml`](compose/compose.wren-demo.yaml)) answers the connected website's Wren chat from the published facts file only. It serves `POST /azure-haven/api/wren`, `GET /healthz` and `GET /usage`, and nothing else. It has no Frappe access, holds no chat history and writes only `wren-spend.json`. Limits are global: US$1.00 per UTC day, 30 requests per minute and 1000 per day. Any refusal is a non-200 JSON reply, so the website falls back to its local answer.

- **Key.** A separate Demo key named `WREN_DEMO_ANTHROPIC_API_KEY`. The owner supplies it through `request_secret` into a host file owned by uid 1000 with mode 400 (`chown 1000` and `chmod 400`), and `WREN_DEMO_ANTHROPIC_API_KEY_FILE` in `compose/.env` points at that file. The Preview key is never reused or rotated.
- **Knowledge.** The connected build's `assets/data/wren-knowledge.json`, at most 128 KiB, mounted read-only at `WREN_DEMO_KNOWLEDGE_FILE`.
- **Network.** The sidecar has one network, `wren_edge`, external and not internal, because it needs outbound access to the Anthropic API. Its Docker name is `WREN_DEMO_EDGE_NETWORK`, which is required and has no default: stacks on one Docker engine must never share a name. [`compose/compose.wren-frontend.yaml`](compose/compose.wren-frontend.yaml) creates that network and attaches only the Frappe `frontend` service to it. No other Frappe service and not `frappe_default` joins it, so the sidecar shares a network only with the frontend.
- **Demo wrapper.** The overlay belongs to the Demo stack only. No script adds it because the file exists. Before the frontend is recreated: (a) set `WREN_DEMO_EDGE_NETWORK` in the environment file that the Demo `dc.sh` uses, with the same value in the sidecar's `.env`; (b) add `-f <repo>/deploy/compose/compose.wren-frontend.yaml` to the Demo `dc.sh`; (c) check `dc.sh config -q`. `refresh.sh` and `flow-cutover.sh` go through `dc.sh`, so they then carry it. `create-site.sh` builds its own file list: for the Demo stack only, run it with `WREN_FRONTEND_OVERLAY=1`.
- **Start order.** (0) Set `WREN_DEMO_ALLOWED_HOSTS` in `compose/.env` (the sidecar refuses to start without it). (1) Bring the Demo stack up through the wrapper: `dc.sh up -d`. (2) Recreate the frontend so it joins the network: `dc.sh up -d --no-deps --force-recreate frontend` (a running container gains no new network). (3) From `deploy/compose/`: `docker compose -f compose.wren-demo.yaml --env-file .env up -d --build`.
- **Verify.** `docker network inspect -f '{{range .Containers}}{{.Name}} {{end}}' <WREN_DEMO_EDGE_NETWORK>` must list exactly two containers, the frontend and `wren-demo`. Nothing else may appear.
- **Ingress.** Add [`compose/nginx-wren-demo.location.conf`](compose/nginx-wren-demo.location.conf) to the Demo ingress server block by hand. It proxies only the exact POST path. If the ingress already defines a `resolver`, keep that one and drop the snippet's `resolver` line. Nothing in the repository applies it automatically. The snippet sets, on its proxy location, the four lines that every `proxy_pass` location must carry (hub-https runbook 3a(b)): `proxy_set_header X-Forwarded-For $remote_addr;`, `proxy_set_header Tailscale-User-Login "";`, `proxy_set_header Tailscale-User-Name "";` and `proxy_set_header Tailscale-User-Profile-Pic "";`. A copy of the snippet added by hand on a host before this change lacks them: replace it with the current file, then reload nginx.
- **Refusals and slots.** Invalid requests (wrong content type, oversize, bad JSON, refused host, refused origin) never take a per-minute slot. A request gets `403 host_refused` when its `Host` is not one of `WREN_ALLOWED_HOSTS`; that check comes first on every chat POST, also without an `Origin`. A request gets `403 origin_refused` when `Sec-Fetch-Site` is present and not `same-origin`, when `Origin` is `null`, or when `Origin` is not the site's own host and port (the check is same-origin only). Browsers send `Sec-Fetch-Site` only to HTTPS or localhost, and the Hub serves plain HTTP on a tailnet address and port, so the Hub's own chat POST arrives with an `Origin` and no `Sec-Fetch-Site`. The sidecar accepts it when the `Origin`'s host and port equal the request's `Host` header. That needs the ingress to pass the client's `Host` through: the location snippet sets `proxy_set_header Host $http_host;`. `WREN_ALLOWED_HOSTS` (required, no default) lists the exact `Host` values, `host` or `host:port` (IPv6 in brackets), that the site is reached on. A name must be dot-separated letters, digits and inner hyphens; a bracketed entry must be a valid IPv6 address. Browsers leave out the default port, so an entry like `host:443` or `host:80` never matches a browser; list the host alone. When the site is reached over HTTPS on another port, both `host:port` values belong in the list until the old port is closed. The sidecar refuses to start without it and names only the variable in errors.
- **Hub order (Demo).** Update the ingress first: add or replace the location snippet (it now sets the `Host` header) and reload nginx. Then set `WREN_DEMO_ALLOWED_HOSTS`, bump `WREN_DEMO_TAG`, rebuild and start the sidecar. A browser on an address the list does not name gets `403 host_refused` until it does. Starting the new sidecar before the ingress refuses every browser chat POST with `403` until the ingress is updated; the website then falls back to its local answer, so nothing else breaks.
- **Hub order (Preview).** The repository has no Preview Wren compose file and no Preview ingress location: `compose.wren-demo.yaml` and `nginx-wren-demo.location.conf` are Demo only. If the Preview ingress proxies the Preview Wren sidecar by hand, it needs the same `proxy_set_header Host $http_host;` line, applied before that sidecar is updated, and a Preview compose file for that sidecar needs `WREN_ALLOWED_HOSTS` set the same way before it is updated. This is a Hub-only step and is not applied from the repository.
- **Deploying this change.** The sidecar code changed, so the image must be rebuilt: bump `WREN_DEMO_TAG` in `compose/.env` (the tag is not changed in `.env.example` here), then run the start command above with `--build`. Restarting without a rebuild keeps the old code. A restart keeps the spend in `wren-spend.json`; an open reservation from before the restart is counted as spent. Follow the Hub order above.
- **Usage (P-16).** `curl -s http://127.0.0.1:8787/usage` returns the day, spend, reserved amount, request count and locked flag. It returns names and counts only.
- **Unlock.** If the ledger locks (`"locked": true`, `/healthz` returns 503), the file is unreadable or a write failed. Stop the service, inspect the state volume, remove `wren-spend.json` only after the owner agrees the day's spend, then start the service again. A locked ledger refuses every chat request until this is done.

## 14. Flow daemon: the `flow-server` service

The Flow daemon (`bench flow-server serve`) runs in its own Compose service, `flow-server`, from the same image as `backend`. Upstream's supervised mode is used (`flow_server_manager` = `supervisor`): the daemon is never started from another container, so a second daemon cannot appear. Docker's `restart: unless-stopped` plays the part of Supervisor's autorestart. The daemon calls back to `http://backend:8000`, which is the only callback host it accepts: upstream takes the allowlist from `flow_server_url`.

**Why a separate service.** The daemon's only channel is a Unix socket at `<bench>/flow-server/flow.sock` (mode 0600, bearer secret per site). The `flow-runtime` named volume mounts at `/home/frappe/frappe-bench/flow-server` in `flow-server`, `backend`, `queue-short`, `queue-long` and `scheduler` only, so the workers and the scheduler can call the daemon. `frontend` (nginx), `websocket` and `configurator` do not mount it, and no port is published. The volume is named per project: `<project>_flow-runtime`.

**Layering.** Every Compose call that runs the stack adds the override after the pins, with the stack's own project name:

```
docker compose -p <project> --env-file <env file> \
  -f <frappe_docker>/compose.yaml -f <frappe_docker>/overrides/compose.mariadb.yaml -f <frappe_docker>/overrides/compose.redis.yaml \
  -f deploy/compose/compose.pins.yaml -f deploy/compose/compose.flow-server.yaml \
  -f deploy/compose/compose.noproxy-local.yaml <command>
```

`create-site.sh` takes the project from `COMPOSE_PROJECT` (default `frappe`, validated against `^[a-z0-9][a-z0-9_-]*$`). The Demo and Preview stacks run as `acc-demo` and `acc-preview` through their own wrappers (`dc.sh`), which live outside this repository. Their owner adds `-f <repo>/deploy/compose/compose.flow-server.yaml` after `compose.pins.yaml` and before the overlay. If that overlay sets the backend's image, it sets the same `image:` for `flow-server`. Check the result with `dc.sh config -q`.

**Settings come from the cutover.** `deploy/flow-cutover.sh` and `refresh.sh` read `flow_server_manager` and `flow_server_url` first and write only the keys that differ: `supervisor` and `http://backend:8000`. `create-site.sh` does the same, and it refuses in two cases: a local daemon answers in the backend (run the cutover instead), or the backend does not mount `<project>_flow-runtime` (recreate the app services with the layer first). `flow-server` also writes `supervisor` itself when it starts.

**Cutover (Preview, then Demo).** `deploy/flow-cutover.sh --dc <wrapper> --project <project> --site <site> [--apply] [--state-dir <dir>]` is a dry run unless `--apply` is given. It refuses unless the wrapper runs the project, the layer is rendered, the backend and `redis-queue` are running, the configurator exited 0, and no Flow run is Paused. It then runs, in order: pilot switch off; drain (waits while a run is Running, never aborts one; a timeout leaves the pilot off); stop every local daemon (before the manager changes, because `bench flow-server stop` refuses in supervisor mode); settings; recreate of the app services so they mount `flow-runtime`; callback migration; start of `flow-server`; checks; pilot restored. Any failure after the first change prints the rollback below and exits non-zero. It never runs `down`, never removes a volume, never edits a compose file and never kills a process. Outputs go to the state directory (`pre.txt`, the migration JSON, `post.txt`).

Preview first (rehearsal, project `acc-preview`):

1. Read the facts that the wrapper must reproduce: `docker inspect <preview backend container> --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}'`, and the same with `com.docker.compose.project.environment_file`.
2. The owner creates `<preview dir>/dc.sh`, outside the repository: `exec docker compose -p acc-preview --env-file <environment file> -f <each recorded file> -f <repo>/deploy/compose/compose.flow-server.yaml "$@"`. Check `dc.sh config -q`, and that the environment file defines `CUSTOM_IMAGE` and `CUSTOM_TAG` for the image the backend runs.
3. A new backup: `dc.sh exec -T backend bench --site <preview site> backup --with-files`. The private files include `private/flow`.
4. One synthetic pilot session S0 with one finished turn, before the cutover.
5. `bash deploy/flow-cutover.sh --dc <preview dir>/dc.sh --project acc-preview --site <preview site>` (dry run). S0 must be listed in `to_rewrite`.
6. The same command with `--apply`.
7. Verification:
   - (a) After the cutover, `verify_sessions(["S0"])` reports `loaded` at `backend:8000` and `synced`. Then one more synthetic turn on S0 that uses a client tool, under the existing pilot authorization. Its Flow Run must end Success, which proves the callback reaches `backend`.
   - (b) Event delivery, during that turn: `timeout 120 <preview dir>/dc.sh exec -T redis-queue redis-cli PSUBSCRIBE 'harness:<preview site>:*' | wc -l`. The count must be above 3 (the subscribe lines and at least one message). Only the count is printed.
   - (c) Backend recreate: note flow-server's `State.StartedAt`, then `dc.sh up -d --no-deps --force-recreate backend` and `dc.sh up -d --no-deps --force-recreate --wait frontend`. `StartedAt` must be unchanged, the health `healthy`, and `dc.sh exec -T backend bench flow-server status` must say running.
   - (d) Kill test: `dc.sh kill flow-server`. Docker restarts it, and it is healthy again within 90 s.
   - (e) Cold start: `dc.sh stop flow-server`, then `dc.sh up -d --wait flow-server`. The configurator runs or is already complete, the service becomes healthy, and check 6 below reports `same`.

Demo (project `acc-demo`, site `demo-clinic.localhost`), only after Preview passes:

1. The owner adds the layer to `<demo dir>/dc.sh` as above, and checks `dc.sh config -q`.
2. Either `refresh.sh <SHA>` (section 8, which runs the same steps), or, when no release change is due, `deploy/flow-cutover.sh --dc <demo dir>/dc.sh --project acc-demo --site demo-clinic.localhost`: a dry run first, then `--apply`.
3. No model turn on Demo. Run checks (c) and (d) from Preview, and `verify_sessions` for every migrated session (the checks in the cutover run already do this).

**Callback migration.** A session meta written before the cutover stores the loopback callback (`http://127.0.0.1:8000/...` or `localhost`). Once the allowlist is `backend:8000`, upstream refuses that session, and no supported API rewrites a stored callback. `ai_call_center.flow_cutover.migrate` (run by the cutover) changes exactly one key, `callback_url`, and only for the exact loopback URLs on port 8000 or the webserver port. It takes upstream's `flow_server` lock, refuses while the daemon answers, and is a dry run unless `apply` is `True`. Before any write it copies every affected meta byte for byte and writes a manifest (sha256 before and after) under `<site>/private/backups/flow-callback-migration-<UTC time>/`, with mode 0600 files. A second run returns `nothing_to_do` and creates no backup. The backups hold the same callback tokens as the originals: they stay in the private site directory and are never copied out. Metas that point at another host or cannot be read are listed and left untouched; log them as an L-entry in the polish backlog. `bench execute --kwargs` evaluates a Python literal, so write `True`, not `true`.

Revert (before any daemon starts): `bench --site <site> execute ai_call_center.flow_cutover.revert --kwargs '{"manifest": "<container path of manifest.json>", "apply": True}'`. It restores only files that still hold the migrated bytes. A file edited since is reported as `changed_since` and left alone.

**Verification.** The cutover runs these checks, read-only, after every rollout and after an image update:

1. `flow-server` is `running healthy`.
2. `backend` and `queue-short` answer `bench flow-server status` for the site.
3. `backend`, `queue-short`, `queue-long`, `scheduler` and `flow-server` mount `<project>_flow-runtime`, and `flow-server` shares the backend's sites volume.
4. `flow-server` runs the same image ID as `backend`.
5. The site config reads `flow_server_manager` = `supervisor` and `flow_server_url` = `http://backend:8000`.
6. The daemon's `FLOW_REDIS_URL` matches `redis_queue`. Both sides are hashed and only `same` or `differ` is printed.
7. Every session that the migration touched or found current loads at `backend:8000` (`verify_sessions`, no model call).

After an image update, recreate the daemon explicitly: `dc.sh up -d --force-recreate flow-server`. A plain `up` does not replace a running container. A backend recreate does not touch the daemon.

**Cold start.** `flow-server` depends on `configurator` (`service_completed_successfully`) and on `redis-queue`. Because `depends_on` does not apply to `--no-deps` starts or to restart-policy restarts after a host reboot, the command also refuses to start the daemon until `redis_queue` is in `common_site_config.json`, and `restart: unless-stopped` retries until it is. `flow_redis_url` is not set: `redis_queue` stays the single source.

**Rollback (keeps all volume data; never `down -v`).**

1. Flow stays paused until the last step. The `flow-server` container is removed while the layer is still in `dc.sh`: `docker compose ... rm -s -f flow-server` (no `-v`). The `flow-runtime` and `sites` volumes stay.
2. Set the manager back: `docker compose ... exec backend bench set-config -g flow_server_manager local` (or `unset`, as it was before). Keep `flow_server_url` = `http://backend:8000`: a local daemon in the backend calls back to itself under that name, and the migrated sessions stay valid. Only if the owner wants the loopback callback back, revert the migration (above), then set `flow_server_url` back to its earlier value.
3. Remove the layer from `create-site.sh`'s list and from the `dc.sh` wrapper, then recreate the app services: `docker compose ... up -d --no-deps --force-recreate backend queue-short queue-long scheduler`. The volume mounts go away with the recreate.
4. If the previous manager was `local`: `docker compose ... exec backend bench flow-server start` (or the later migrate, as before this change).
5. Restore the pilot switch to its previous value.

Do not run a plain `up -d` while the layer is still in the wrapper after a rollback to local mode: `flow-server` would write `supervisor` again. To leave Flow off, turn the pilot switch off.

**Health alarm.** `ai_call_center.flow_watchdog` (every 5 minutes) writes one Error Log row per hour while Flow is enabled and the socket does not answer. It starts nothing. A missing alarm means the daemon answered, or Flow is not enabled.

**Status.** The cutover path, the callback migration and the compose changes are not yet run on Preview or Demo. The checks above are the acceptance evidence to collect there.

## 15. Request limits, response headers and the real client IP

The frontend image adds these through [`compose/nginx-acc-limits.conf`](compose/nginx-acc-limits.conf) and lines appended to `security_headers.conf`. The server template is not changed for them, so a bind-mounted template copy that includes the snippet gets them too.

| Limit (per client IP) | Requests | Rate, burst |
|---|---|---|
| Sign-in and password reset | `POST /`, and `POST` of `login`, `reset_password` or `update_password` under `/api/method/` (also `v1`, `v2`) | 10 per minute, 10 |
| API | everything under `/api/` | 20 per second, 100 |
| Website chat | `POST /azure-haven/api/wren` | 10 per minute, 5 |

**The limits start in dry-run mode: they are counted, nothing is refused.** When enforced, a refused request gets 429. To enforce them, set `ACC_NGINX_LIMIT_DRY_RUN=off` in the Compose environment file and recreate `frontend`. The variable reaches the container through `compose/compose.noproxy-local.yaml`; a stack that does not use that file needs its own `environment:` entry. Limit messages are not written to the error log, because they would hold query strings.

Pages under `/azure-haven/` get a `Content-Security-Policy` (framing by the same origin only, no plugins, same-origin base and forms) and a `Permissions-Policy` (microphone for the same origin, no camera). Uploaded `/files/` with active content (HTML, SVG, XML, XSL and MHTML extensions, any letter case) are sent as attachments.

### Real client IP (before enforcement)

Enforce only after `$remote_addr` is shown to be the real client. If it is a proxy or Docker gateway address, all clients share one limit.

**Never trust the header while a plain port is reachable.** Any visitor who can reach a plain port can send a made-up `X-Forwarded-For` value there. So `UPSTREAM_REAL_IP_*` is set (step 3 below) only after the plain port is closed for the frontend, and the check in step 4 runs from two devices. The step-by-step order is in [`hub-https/RUNBOOK.md`](hub-https/RUNBOOK.md) section 9.

1. Open the site from a client whose address you know, then read the first field of that request's line in the `frontend` container log.
2. If it is that client's address, nothing needs to change.
3. If it is the address of the proxy or gateway in front of nginx, set `UPSTREAM_REAL_IP_ADDRESS` in the environment file to that address (or the narrowest range that holds it), keep `UPSTREAM_REAL_IP_HEADER` as the header that proxy sets (default `X-Forwarded-For`), and recreate `frontend`. With more than one trusted proxy, also set `UPSTREAM_REAL_IP_RECURSIVE=on`. Trust only a proxy that sets or appends that header itself.
4. Repeat step 1, then send a request with a made-up `X-Forwarded-For` value: the log must still show the real address.

### Own `add_header` in a location

nginx drops the inherited `add_header` lines in any block that has its own. A location that adds a header must also `include /etc/nginx/snippets/security_headers.conf;`, or its responses lose the headers above. The image build checks this on the rendered server template: its only such location (the attachment rule for `/files/`) includes the snippet, and the pages under `/azure-haven/` are served by locations that inherit it.

The build cannot see what is added on a host. **The Hub's hand-added `^~ /azure-haven/` location is Hub-only: it must include `security_headers.conf`, and it must carry `error_page 404 /azure-haven/404.html;` inside that location, so a missing page shows the website's own page.** The same applies to a bind-mounted template copy. After a change, check the response headers of a page under `/azure-haven/` and of an uploaded `/files/` file.

## 16. Staff call actions: the call-action key (S1-4c E)

Staff Hold, Resume, Return to AI and Hang up on a live call are signed by Frappe and verified offline by the voice worker. The contract is [`docs/receptionist/contracts/hold-capability.md`](../docs/receptionist/contracts/hold-capability.md). This section sets up the key and the switches. Nothing here runs in CI, and the feature stays off until the last step.

### Two files, one key

The key is 32 random bytes, written as base64url text without padding (43 characters). Two files hold the same text, each with mode 400:

- `ACC_CALL_ACTION_KEY` in `RECEPTIONIST_SECRETS_DIR`, owned by the worker's user (UID 10001). The worker reads it at `/run/secrets/ACC_CALL_ACTION_KEY`. The entrypoint does not load it into the environment.
- `acc_call_action_key` in a host directory you choose (`<FRAPPE_KEY_DIR>`), owned by Frappe's user (UID 1000). The overlay `compose.call-action.yaml` mounts it read-only at `/run/secrets/acc_call_action_key`, in the `backend` service only.

Why two files: the worker refuses a key file that group or others can read, and the two sides run as different users. Why text: both sides read the same text bytes. The key must differ from `ACC_CALL_ADMISSION_KEY` and from `LIVEKIT_API_SECRET`. The worker refuses a call-action key equal to either. Never print the key, never commit it, and never paste it into a chat or an issue.

### Make the two files

Under rootless Docker the host sees the subordinate UIDs, not 1000 and 10001, so the owners must be set from inside a container. If the command stops part way, remove whatever it wrote (Turning off, step 4) before you run it again. This one command runs once, with the receptionist image you already built (`RECEPTIONIST_IMAGE`, a Debian-based image with `sh` and the coreutils). Its entrypoint is the worker's, so `--entrypoint sh` replaces it. The command uses no network, sets `umask 077`, refuses to overwrite either file, stops if a directory does not exist (`--mount` never creates one), and prints nothing of the key:

```bash
docker run --rm --network none --user 0 --entrypoint sh \
  --mount type=bind,source="<RECEPTIONIST_SECRETS_DIR>",target=/worker \
  --mount type=bind,source="<FRAPPE_KEY_DIR>",target=/frappe \
  <RECEPTIONIST_IMAGE> -eu -c '
    umask 077
    for f in /worker/ACC_CALL_ACTION_KEY /frappe/acc_call_action_key; do
      if [ -e "$f" ]; then echo "refused: $f already exists" >&2; exit 1; fi
    done
    key="$(head -c 32 /dev/urandom | base64 | tr "+/" "-_" | tr -d "=\n")"
    [ "${#key}" -eq 43 ] || { echo "refused: key generation failed" >&2; exit 1; }
    printf "%s" "$key" > /worker/ACC_CALL_ACTION_KEY
    printf "%s" "$key" > /frappe/acc_call_action_key
    chown 10001:0 /worker/ACC_CALL_ACTION_KEY
    chown 1000:1000 /frappe/acc_call_action_key
    chmod 400 /worker/ACC_CALL_ACTION_KEY /frappe/acc_call_action_key
  '
```

Check owners and modes, which shows names, numbers and modes only, never content:

```bash
docker run --rm --network none --user 0 --entrypoint stat \
  --mount type=bind,source="<RECEPTIONIST_SECRETS_DIR>",target=/worker,readonly \
  --mount type=bind,source="<FRAPPE_KEY_DIR>",target=/frappe,readonly \
  <RECEPTIONIST_IMAGE> -c '%u:%g %a %n' /worker/ACC_CALL_ACTION_KEY /frappe/acc_call_action_key
```

Expect `10001:0 400` for the worker file and `1000:1000 400` for Frappe's file. This check runs as root, so it does not prove that the worker can read its file. This one runs as the worker's user, prints nothing on success, and needs the secrets directory traversable for UID 10001 (fix the directory, never the key file):

```bash
docker run --rm --network none --user 10001:0 --entrypoint test \
  --mount type=bind,source="<RECEPTIONIST_SECRETS_DIR>",target=/worker,readonly \
  <RECEPTIONIST_IMAGE> -r /worker/ACC_CALL_ACTION_KEY
```

### Recreate backend and frontend

Used by operator step 3, Turning off step 3 and New key step 3. Run it only when no call is running. `$SNAP_DIR` is the runbook's snapshot directory; on a host without the HTTPS setup, set it to a new empty directory of mode 700.

1. **Header overlay, mounts before, recreate.** `<dc.sh>` does not add the header overlay, so paste this block as one piece. It sets `HDR_ARGS` as `refresh.sh` does, or stops before anything runs. The mount save and both recreates run only if the block succeeded:
   ```bash
   HDR_OVERLAY="$HOME/acc-hub-https/compose.nginx-header.yaml"
   HDR_REQUIRED="$HOME/acc-hub-https/header-overlay.required"
   if [ -f "$HDR_OVERLAY" ]; then
     HDR_ARGS=(-f "$HDR_OVERLAY")
   elif [ -e "$HDR_REQUIRED" ]; then
     echo "stop: $HDR_OVERLAY is required by this deployment but is missing; nothing was changed" >&2
     false
   else
     HDR_ARGS=()
   fi &&
   docker inspect --format '{{range .Mounts}}{{println .Destination}}{{end}}' "$(<dc.sh> ps -q backend)" > "$SNAP_DIR/backend-mounts.before" &&
   <dc.sh> "${HDR_ARGS[@]}" up -d --no-deps --force-recreate backend &&
   <dc.sh> "${HDR_ARGS[@]}" up -d --no-deps --force-recreate --wait frontend
   ```
   `backend` comes first: nginx resolves `backend` only when it starts, so the Desk answers 502 until `frontend` is recreated. The mount list is saved before the recreate, so the checks below can compare it.
2. **Checks.**
   a. The mounts differ from the saved list only by the key path (added in operator step 3, removed in Turning off step 3): `diff <(sort "$SNAP_DIR/backend-mounts.before") <(docker inspect --format '{{range .Mounts}}{{println .Destination}}{{end}}' "$(<dc.sh> ps -q backend)" | sort)`
   b. `backend` starts without `--wait`, so repeat for up to 60 seconds. If `ACC_FRONTEND_URL` is not set in your shell, set it as `refresh.sh` does: `ACC_FRONTEND_URL="${ACC_FRONTEND_URL:-http://$(<dc.sh> port frontend 8080 | head -n 1 | sed 's/^0\.0\.0\.0/127.0.0.1/')}"`
   ```bash
   for i in $(seq 12); do login=$(curl -s -o /dev/null -w '%{http_code}' "$ACC_FRONTEND_URL/login"); ping=$(curl -s -o /dev/null -w '%{http_code}' "$ACC_FRONTEND_URL/api/method/ping"); [ "$login" = 200 ] && [ "$ping" = 200 ] && break; sleep 5; done; echo "login $login ping $ping"
   ```
   Both must read 200. Otherwise stop.
   c. With the header overlay in use (`HDR_ARGS` is set), the running nginx must still blank the identity headers: the gate of runbook section 3a(d), on a fresh dump. In a shell that has run sections 0a and 0b(c) of [`hub-https/RUNBOOK.md`](hub-https/RUNBOOK.md), run the HDR part and then DUMP and GATE of section 0b(h). Continue only if the last line is `PASS header-gate`, which means `proxy_locations` at least 1, `proxy_locations_failing` 0 and `identity_headers_logged` false. No header value or dump content prints.

### Operator order

Each step must pass before the next one starts. Run from the repository root. `<dc.sh>` is the stack's wrapper (section 14), but it does not carry the header overlay.

1. **Versions.** Deploy the server and the worker versions that contain S1-4c A, B, C, D and F1. Server first, worker second.
2. **Files.** Make the two files (above).
3. **Frappe.** Add `-f <repo>/deploy/compose/compose.call-action.yaml` to `<dc.sh>`. Set `ACC_CALL_ACTION_FRAPPE_KEY_FILE=<FRAPPE_KEY_DIR>/acc_call_action_key` in the file given to that stack's `--env-file`. Set the site config key before the recreate, because gunicorn caches the site config for up to 60 seconds. It holds a path, not a secret:
   `<dc.sh> exec backend bench --site <site> set-config ai_call_center_call_action_key_file /run/secrets/acc_call_action_key`
   Then run **Recreate backend and frontend** above.
4. **Worker variables.** Note the present value of `HANDOFF_ENDPOINT_ENABLED` in the worker's `--env-file` (not set means `false`): step 6 and Turning off put it back. In the file given to the worker's `--env-file`, set `ACC_CALL_ACTION_KEY_FILE=/run/secrets/ACC_CALL_ACTION_KEY` and `ACC_CALL_ACTION_ORIGIN=<desk-origin>`. Then, with no call running (the check in section 12, *Stopping the worker*), run `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> up -d`. Use `up -d`: a plain `restart` keeps the old environment. Set the variables in the `--env-file` file, not in `RECEPTIONIST_ENV_FILE`, which the `environment:` block overrides. `<desk-origin>` is the staff Desk's HTTPS origin (`https://<hub-name>:<acc-https-port>`, no path, no trailing slash), the `ACC_HTTPS_ORIGIN` of [`hub-https`](hub-https/RUNBOOK.md).
5. **HTTPS mount.** Before adding the mount, check the HTTPS env file: it must have no `WORKER_HOLD_*` entry, since `check.sh` refuses unknown names. A hold path inside `SAME_ORIGIN_PATHS` is not refused by `check.sh`; it fails on its status. **A new window** is allowed only (a) after a complete rollback of the earlier window: section 9 step 6 first if section 9 ran, then all of section 7 (`MODE=rollback`, R1, R2, R3) with that window's own `STATE` and `SNAP_DIR`, until R3 has printed `same` twice; or (b) after a window that stopped before the marker or the overlay file of 3a(b) was written. The paragraph *A new window* in section 1 of [`hub-https/RUNBOOK.md`](hub-https/RUNBOOK.md) says how, and that every other window stays in place. After a complete rollback, R1 has put back the older `site_config.json` and `common_site_config.json`: before section 1 of the new window, repeat step 3's `set-config` (the call-action key path) and any other site setting made since that window's baseline. A new window after a complete rollback starts with runbook section 0b(a) (R2 removed the loopback publish), then sections 1 and 3a to 4. Mounts that are not the wanted ones (a hold mount, a handoff mount at another path, an `/acc-worker` mount) must leave the ACC port first: `MODE=rollback` of runbook section 0c, with the earlier window's `STATE` and values, removes its three planned mounts. Section 9 step 6, its (5), (3) and (2), comes first for every `MODE=rollback` after section 9, also in a window that stays in place and only changes its mounts. The section 6 run in its (2) is then a record: a failing result does not hold back `MODE=rollback`; what must hold before it is in runbook section 9 step 6 (2). Such a window runs no R block: after the rollback it runs section 4 and section 6 again, then section 9 again (step 5 only with its owner approval). The root block removes nothing else: on any other entry on the ACC port it stops (`STOP unexpected-acc-mount`) and removes nothing. The owner then removes such a mount by hand, with the `off` form of `tailscale serve` for the ACC port and that path, and records it in the change record. Then add the worker mounts: in a new window by sections 0b(a), 1 and 3a to 4 (0b(a) if the loopback publish is not in place), in a window that stays in place by section 4 with its own `STATE`, of [`hub-https/RUNBOOK.md`](hub-https/RUNBOOK.md), with `WORKER_HANDOFF_PATH=/acc-worker/handoff`, `WORKER_TOKEN_PATH=/azure-haven/api/call-token` and, for `<port>` = `RECEPTIONIST_HANDOFF_PORT`, `WORKER_HANDOFF_TARGET=http://127.0.0.1:<port>/handoff` and `WORKER_TOKEN_TARGET=http://127.0.0.1:<port>/azure-haven/api/call-token`. One mount serves `/acc-worker/handoff/room-token` and `/acc-worker/handoff/call-action`. Do not widen it to `/acc-worker` (runbook section 0).
6. **Checks.** The handoff listener must be running (`HANDOFF_ENDPOINT_ENABLED=true`, section 12). Two POSTs to the loopback port: with a Desk origin and an invalid token, `401`; with a foreign origin, `403`:
   `curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Origin: <desk-origin>' -H 'Content-Type: application/json' --data '{"capability":"not-a-token"}' http://127.0.0.1:<RECEPTIONIST_HANDOFF_PORT>/handoff/call-action`
   `curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Origin: https://foreign.invalid' -H 'Content-Type: application/json' --data '{"capability":"not-a-token"}' http://127.0.0.1:<RECEPTIONIST_HANDOFF_PORT>/handoff/call-action`
   Then the Frappe side, still before the switch. The first command prints nothing and must exit 0 (the backend's user can read the key). The second prints `set` and names the key only:
   `<dc.sh> exec -T backend test -r /run/secrets/acc_call_action_key`
   `<dc.sh> exec -T backend grep -q '"ai_call_center_call_action_key_file"' sites/<site>/site_config.json && echo set`
   `SAME_ORIGIN_PATHS` in the HTTPS env file must list both handoff paths with status `405`, next to its other entries. Add the website's call-token path, the third entry below, only with `GUEST_TOKEN_ENABLED=true`. Otherwise leave it out: the worker then answers 404 there, and `check.sh` never accepts a 404 as an expected status:
   `<WORKER_HANDOFF_PATH>/room-token|405,<WORKER_HANDOFF_PATH>/call-action|405,<WORKER_TOKEN_PATH>|405`
   `check.sh` sends a GET. The worker answers 405 to a GET on each listed path: room-token and call-token accept only POST and OPTIONS, and call-action answers 405 to every method but POST. Run the after-check (runbook section 6). Any other result stops the rollout. If a check in this step fails, put `HANDOFF_ENDPOINT_ENABLED` in the worker's `--env-file` back to the value noted in step 4 (staff Join and the website's calls use the same listener, and with `GUEST_TOKEN_ENABLED=true` the worker does not start without it), and, with no call running (the check in section 12, *Stopping the worker*), run `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> up -d`.
7. **Last: the switch.** In the Desk, open AI Settings and set the Check field `call_hold_recovery_enabled` to 1, then save. Nothing before this step may enable it.

### Turning off

1. Set `call_hold_recovery_enabled` to 0 in AI Settings. No restart is needed. A signed request is valid for up to 60 seconds, and the panel still shows the buttons on a live call, because it does not read this flag; a press then answers with an error.
2. Wait 60 seconds. Then set `ACC_CALL_ACTION_KEY_FILE` and `ACC_CALL_ACTION_ORIGIN` to empty values in the worker's `--env-file`. This does not hide the buttons: the staff panel still shows them, and every press is refused once the worker is recreated (the next step). Put `HANDOFF_ENDPOINT_ENABLED` back to the value noted in operator step 4. Leave it `true` if staff Join or the website's calls (`GUEST_TOKEN_ENABLED=true`) use it: the same listener serves them, and with `GUEST_TOKEN_ENABLED=true` the worker does not start without it. Then, with no call running (the check in section 12, *Stopping the worker*), run `docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> up -d`. The route then answers 503, or nothing when the listener is off.
3. Remove the site config key (`None` deletes it): `<dc.sh> exec backend bench --site <site> set-config ai_call_center_call_action_key_file None`. Remove `-f <repo>/deploy/compose/compose.call-action.yaml` from `<dc.sh>`, then run **Recreate backend and frontend** above.
4. Delete both files with a container, the same way they were made:
   `docker run --rm --network none --user 0 --entrypoint rm --mount type=bind,source="<RECEPTIONIST_SECRETS_DIR>",target=/worker --mount type=bind,source="<FRAPPE_KEY_DIR>",target=/frappe <RECEPTIONIST_IMAGE> -f /worker/ACC_CALL_ACTION_KEY /frappe/acc_call_action_key`

### New key

1. Set `call_hold_recovery_enabled` to 0 in AI Settings, then wait 60 seconds. There is no overlap: a new key is never accepted next to the old one.
2. Delete both files (Turning off, step 4) and make the two files again. Run these back to back: a `backend` that starts with the overlay listed and no key file does not start.
3. Run **Recreate backend and frontend** above. Then, with no call running (the check in section 12, *Stopping the worker*), recreate the worker with `--force-recreate` (`docker compose -f deploy/compose/compose.receptionist.yaml --env-file <env> up -d --force-recreate`). A plain `up -d` would leave the old key in the worker. Check as in operator step 6, then set `call_hold_recovery_enabled` to 1 last.
