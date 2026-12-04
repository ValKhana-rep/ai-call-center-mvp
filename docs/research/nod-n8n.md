# Research: Nod, n8n, OpenRouter, Frappe-native automation (fact-only)

Collected 2026-11-28 with `gh api`/`gh release list` and official docs fetched from the web. Nothing was installed, posted or changed.
Abbreviations: GH = https://github.com ; ND = https://github.com/n8n-io/nod/blob/main/docs/src/content/docs
Items marked **UNVERIFIED** could not be confirmed against a primary source within the time box.

## 1. Nod (github.com/n8n-io/nod)

| Fact | Value | Source |
|---|---|---|
| What it is | "Open source personal agent with its own computer… Runs on your machine with the model you choose. By n8n." | `gh api repos/n8n-io/nod` (description) |
| Status | Badge "Status: research preview"; FAQ: "Nod is a research preview" | GH/n8n-io/nod README |
| Stars | 4,873 (2026-11-28) | `gh api repos/n8n-io/nod` |
| Created / last push | 2026-09-25 / 2026-11-28T15:06Z | same |
| Last commit on main | 4178ac0f, 2026-11-27T18:38Z | `gh api repos/n8n-io/nod/commits` |
| Latest release | **Nod v0.10.3** (tag `nod-v0.10.3`), 2026-11-27. v0.10.0–0.10.3 all shipped on 2026-11-27, which is a very fast cadence. No release is ≥2 weeks old in the latest-5 list. | `gh release list -R n8n-io/nod` |
| License | **Apache-2.0** (SPDX) | `gh api repos/n8n-io/nod` .license |
| Hosting forms | Desktop app (Electron): macOS 14+, with Windows 11 and Linux x64 as "preview". Self-hosted server: Docker Compose, "One Node process and a few Docker containers". | README; ND/deploy/self-host.mdx |
| Components | Nod server (Pi agent runtime, trust check, Vault, memory, schedules), a Linux workspace sandbox container, a Chromium browser container, and PostgreSQL (pg-boss). Built with TypeScript, Node 24, Fastify, React, Composio, MCP and Electron. | README "Under the hood" |
| Chat channels | The app, Telegram and WhatsApp | README; ND/use/channels.mdx |
| Tool/data connections | (a) Composio apps such as Gmail, Calendar and Slack. (b) Custom apps over MCP (Streamable HTTP, falling back to HTTP+SSE), with browser OAuth, an access token or an API key. (c) HTTP API or CLI "access paths", with tokens kept in Vault. (d) Browser/computer use. | ND/connect/mcp-api-cli.md |
| Local MCP | An address you type yourself may be private, e.g. `http://127.0.0.1:8080/mcp` or a Tailscale name. HTTP is allowed only for private addresses. | ND/connect/mcp-api-cli.md |
| n8n integration | Optional ("Do I need n8n? No."). It connects through n8n's **Instance-level MCP**, using OAuth consent or the instance-level MCP token; "An n8n API key doesn't work here". Nod builds, tests and publishes n8n workflows and Agents. Workflows stay drafts until published, and Nod never creates or reads n8n credentials. | README FAQ; ND/use/n8n.md; ND/connect/mcp-api-cli.md#n8n |
| Approvals | A server-side "trust check" reviews each app action. Anything it doesn't cover waits for the user's yes. | README; ND/trust/approvals.mdx |
| LLM providers | OpenAI/ChatGPT, Anthropic, Gemini, **OpenRouter (API key or browser sign-in)**, Bedrock, Vertex, Azure, Groq, DeepSeek and others, plus a generic **OpenAI-compatible** server address with an optional key. Local models are supported. | ND/connect/models.mdx |
| Model guidance | The safety check is a model's judgement. In 240 test decisions, "worker model let 8 unsafe actions through", so the docs recommend a capable model. | README FAQ |
| Auth/identity | Self-host: a single `NOD_AUTH_TOKEN` in `.env`. "Its access token grants full access to that person's assistant and connected accounts." | ND/deploy/self-host.mdx |
| **Multi-user / roles** | **Not supported.** "One server belongs to one person… There is no registration or multi-user setup." "Nod for your team" appears only under "Next on the list". **Nod cannot do role-scoped access natively.** One independent install per person is possible: a separate folder, `PORT` and Compose project. | ND/deploy/self-host.mdx; README "Next" |
| Phone calls | Not available. "Make phone calls" appears under "Next on the list". | README |
| Server requirements | Linux AMD64/ARM64 or a Mac with Docker Desktop. Start with 2 CPU, 8 GB RAM and 50 GB disk. Docker Engine ≥25 with Compose v2, OpenSSL and sha256sum. Remote access by SSH tunnel or a domain with ports 80/443. | ND/deploy/self-host.mdx |
| Server distribution | The Releases page lists only desktop `nod-v*` builds. Server bundles are CI artifacts that expire after 14 days, or you build from source (`deployment/self-host`). | ND/deploy/self-host.mdx |
| Always-on | Schedules run only while the host machine is on. Use a server or Mac mini to keep it always on. | README FAQ |
| Data egress | App connections go through "a connection service that n8n hosts by default" (Composio apps). Usage data is shared with n8n **on by default**; turn it off in Settings → Privacy & data. | README FAQ; ND/trust/privacy.md |

## 2. n8n

| Fact | Value | Source |
|---|---|---|
| Latest stable (GitHub "Latest") | **n8n@2.49.8**, 2026-11-27 | `gh release list -R n8n-io/n8n` |
| Latest stable ≥2 weeks old | **n8n@2.47.7** (2026-11-13) and **n8n@2.48.4** (2026-11-13). 2.47.x is the newest line with a ≥14-day-old patch; 2.48.x got further patches through 2.48.8 (2026-11-23). | same |
| Other lines | 2.50.x and 3.4.x are pre-release (beta). 1.123.x is still patched (1.123.102, 2026-11-26). | same |
| License | GitHub SPDX = `NOASSERTION`. The repo uses the **Sustainable Use License 1.0**: "use or modify the software only for your own internal business purposes or for non-commercial or personal use"; you may distribute it "only… free of charge for non-commercial purposes". Files with `.ee.` in the name or path need an Enterprise License. | GH/n8n-io/n8n/blob/master/LICENSE.md |
| Internal MVP fit | Running n8n for one business's own internal automation falls under "own internal business purposes" (LICENSE.md text). Whether *reselling or hosting it for clients* is allowed is **UNVERIFIED** (the FAQ page faq.n8n.io could not be resolved). | LICENSE.md |
| Paid-only features (avoid) | Custom variables, Environments, External secrets, External binary storage, Log streaming, Multi-main mode, **Team projects**, **SSO (SAML/OIDC/LDAP)**, **Sharing of workflows and credentials**, Git version control | https://docs.n8n.io/hosting/community-edition-features/ |
| Free after registering CE | Folders, Debug in editor, Custom execution data | same |
| ERPNext node | Built-in. Resource `document`; operations **Create, Delete, Get, Get Many, Update**. It calls `/api/resource/{DocType}`. Node versions 1 and 1.1. | GH/n8n-io/n8n/blob/master/packages/nodes-base/nodes/ERPNext/{ERPNext.node.ts,DocumentDescription.ts} |
| ERPNext credential | API Key + API Secret. Header `Authorization: token {apiKey}:{apiSecret}`. Environment: Cloud-hosted (erpnext.com / frappe.cloud subdomain) or Self-hosted (FQDN), with an option to ignore SSL errors. | .../credentials/ERPNextApi.credentials.ts |
| ERPNext node gaps | The node covers document CRUD only. Calling a whitelisted method (`/api/method/...`) needs the HTTP Request node. This is an inference from the operation list. | ERPNext.node.ts |
| Webhook / HTTP | Core nodes: Webhook, Respond to Webhook, HTTP Request (V3) and Schedule Trigger | n8n source tree: packages/nodes-base/nodes/{Webhook,RespondToWebhook,HttpRequest/V3,Schedule} |
| MCP server | **MCP Server Trigger** exposes connected tool nodes and workflows (via the Custom n8n Workflow Tool) to MCP clients. Transports: SSE and streamable HTTP; no stdio. Auth: None, Bearer, Header, or n8n User Auth (OAuth2, node v2+). | https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-langchain.mcptrigger/ |
| MCP client | `McpClient` node and `McpClientTool` node (a tool for AI Agent) | packages/@n8n/nodes-langchain/nodes/mcp/{McpClient,McpClientTool} |
| Instance-level MCP | A Settings → Instance-level MCP toggle exists, with its own token. Nod uses it. | ND/connect/mcp-api-cli.md#n8n |
| AI Agent + OpenRouter | AI Agent node (`nodes/agents/Agent`) plus the **OpenRouter Chat Model** node (`LmChatOpenRouter`). The `openRouterApi` credential has an API key and a URL defaulting to `https://openrouter.ai/api/v1`, checked against `/key`. | packages/@n8n/nodes-langchain/{nodes/agents/Agent,nodes/llms/LmChatOpenRouter,credentials/OpenRouterApi.credentials.ts} |
| Docker | Image `n8nio/n8n`, port 5678, data at `/home/node/.n8n` (volume `n8n_data`; keep it, because it holds the encryption key). The docs now recommend Docker Compose. | https://docs.n8n.io/hosting/installation/docker/ |
| Database | SQLite by default. For Postgres set `DB_TYPE=postgresdb` and `DB_POSTGRESDB_{DATABASE,HOST,PORT,USER,SCHEMA,PASSWORD}`. | same |
| Queue mode | Not required. The single-instance default works, and MCP Trigger "works as expected" with a single webhook replica. | mcptrigger doc |
| Hardware minimums | Not stated on the Docker page (**UNVERIFIED**) | docker doc |

## 3. OpenRouter

| Fact | Value | Source |
|---|---|---|
| API base URL (OpenAI-compatible) | `https://openrouter.ai/api/v1` (e.g. `/chat/completions`) | https://openrouter.ai/docs/guides/features/tool-calling |
| Free variants | Model IDs end in `:free` | https://openrouter.ai/docs/api-reference/limits |
| Free rate limits | **20 req/min**. **50 req/day** if fewer than 10 credits purchased (all-time); **1,000 req/day** with at least 10 credits purchased. | same |
| Credits needed? | Free models work with 0 credits but are capped at 50/day. For more: "purchase at least 10 credits… or switch to the paid variant". BYOK requests are not gated by these limits. | same |
| Tool calling | Depends on the model. Filter models with `supported_parameters=tools`. Whether any given `:free` model supports tools must be checked per model (**UNVERIFIED** in general; the docs say nothing about free models). | tool-calling doc |
| Data/logging | Each provider has its own data policy and retention, shown per endpoint (tiers: ZDR, Safety Retention, other/may train). Training opt-out settings are **separate for paid and free models**. A data-policy filter can apply account-wide or per request, and you can require ZDR. EU/US in-region routing is Business/Enterprise only. | https://openrouter.ai/docs/guides/privacy/logging |
| Synthetic-data relevance | Free-model endpoints may come from providers that log or train (per-endpoint policy). That is acceptable only because the MVP data is synthetic. Whether OpenRouter itself stores prompts by default is **UNVERIFIED** (not stated on the logging page). | same |
| Nod + n8n support | Both support OpenRouter natively (Nod: Settings → Models; n8n: OpenRouter Chat Model node) | §1, §2 |

## 4. What Frappe/ERPNext/Helpdesk already automate natively (overlap check)

| Native feature | What it does | Source |
|---|---|---|
| **Notification** doctype | Channels: Email, Slack (webhook), System Notification, **WhatsApp (via Twilio)**, SMS (needs SMS Settings). Triggers: New, Save, Submit, Cancel, Days Before/After, Value Change, Method, Custom. Python-style conditions such as `doc.status == "Interested"`. | https://docs.frappe.io/erpnext/user/manual/en/notifications |
| **Auto Repeat** | Creates documents on a schedule: Daily, Weekly (specific weekdays), Monthly, Quarterly, Half-yearly, Yearly. Works for any doctype with "Allow Auto Repeat". Optional Submit on Creation and Notify by Email. | https://docs.frappe.io/erpnext/user/manual/en/auto-repeat |
| **Assignment Rule** | Auto-assigns documents and creates ToDos. Methods: Round Robin, Load Balancing, Based on Field. Has Assign, Unassign and Close conditions, priority ordering, and a due date from a field. | https://docs.frappe.io/erpnext/user/manual/en/assignment-rule |
| **Server Script** | Types: **DocType Event, Scheduler Event, Permission Query, API, Workflow Task** (source). An API script exposes `/api/method/...` with optional guest access and IP rate limit. Uses RestrictedPython. **Disabled by default since v15**: enable with `bench set-config -g server_script_enabled true`. Frappe Cloud needs a private bench. | GH/frappe/frappe/blob/develop/frappe/core/doctype/server_script/server_script.json; https://docs.frappe.io/framework/user/en/desk/scripting/server-script |
| Scheduled jobs | Server Script "Scheduler Event" type (above). Cron-expression detail is **UNVERIFIED** (not fetched). App-level `scheduler_events` in hooks.py is **UNVERIFIED** (not fetched). | server_script.json |
| **Helpdesk SLA** | `HD Service Level Agreement`: priorities with response/resolution times (`HD Service Level Priority`), Working Hours (`HD Service Day`), Holiday List, Default SLA, Default Priority, Rank, "Apply SLA for Resolution Time", Assignment Conditions (`condition`/`condition_json`), Ticket Reopen status and Default Ticket Status | GH/frappe/helpdesk/blob/develop/helpdesk/helpdesk/doctype/hd_service_level_agreement/hd_service_level_agreement.json |
| Helpdesk extras | Doctypes include HD Team/Team Member, **HD Saved Reply** (canned responses), HD Ticket Template, HD Article (knowledge base), HD Notification, HD Form Script and ERPNext HD Settings. Helpdesk license: AGPL-3.0. | `gh api repos/frappe/helpdesk/contents/helpdesk/helpdesk/doctype?ref=develop` |
| Frappe CRM automations | Not researched in the time box (**UNVERIFIED**) | — |

### Overlap reading (factual mapping only)
- Email, Slack, SMS and WhatsApp (Twilio) alerts on document events, field changes or date offsets → the native Notification doctype covers these.
- Recurring documents (invoices, journal entries) → Auto Repeat covers these.
- Ticket/lead routing to agents → Assignment Rule and Helpdesk teams and SLA cover these.
- Custom server logic, cron-like jobs and custom REST endpoints → Server Script (once enabled).
- The candidates left for n8n are cross-system flows and LLM agent chains (OpenRouter AI Agent), plus exposing tools over MCP (MCP Server Trigger) for LiveKit or Nod. Native Frappe has no LLM agent or MCP server among the features checked here; Frappe's own MCP/AI support is **UNVERIFIED** (not researched).
