# Changelog

All notable aggregate platform changes will be documented here. Platform
versions follow Semantic Versioning, but upgrade compatibility is declared
separately in each release manifest and migration document.

The initial platform release is `v0.1.0`. It has no predecessor or supported
upgrade path.

## [Unreleased]

## [0.3.51] - 2026-12-14



## [0.3.50] - 2026-12-14

- Studio 0.33.2 groups model usage by gateway catalog ID instead of upstream aliases. It also fixes MCP catalog loading when Downloads descriptions contain links.
- Studio batches OAuth status checks and loads live tools on demand. ContextForge 1.1.3 keeps administrator discovery working through a dedicated team grant for the Studio service account. Bootstrap now verifies disabled tool associations too.
- **Before the ContextForge migration:** Confirm backups, pause MCP callers and scheduled OAuth setup, drain Studio publication work, then stop Studio and old ContextForge pods before the pre-upgrade hook runs. Preserve databases, encryption keys, credentials, IDs and selections. Resume Studio, jobs and traffic after the new setup verifies registrations and discovery. If setup fails, fix forward rather than downgrading the database.
- **Before upgrading:** Replace `piiEnabled: true` with `piiMode: enforce` and `piiEnabled: false` with `piiMode: disabled` on models and MCP destinations. The gateway rejects the old key, including on disabled entries. Omission still defaults to `enforce`; `observe` remains opt-in.

## [0.3.49] - 2026-12-12

- HTTP and HTTPS forward-proxy clients share the same caller allowlist, inspected provider routes, usage accounting, and destination policy when both transports are enabled. Standalone HTTPS installations keep their existing listener.
- Enable public HTTPS passthrough on the shared listener to reach public destinations without registering each hostname. Governed hosts remain reserved and special-use addresses are blocked. Fluent Bit records the hostname and outcome and can warn on unreviewed hosts. Passthrough is off by default and requires the served `v1alpha2` TLSRoute API.
- Start and stop encrypted diagnostic sessions without rolling out shared services. CONNECT discovery is scoped to the prepared installation and source; the receiver uses Tooling 0.24.0.
- Optionally approve workstation capture-reader login with an exact loopback callback and PKCE. The reader needs no realm role or gateway permission; OpenBao authorizes the individual. The reader package pins Tooling 0.24.1.
- Run chart validation once per pull request and reduce redundant setup and fixture work.
- **Before upgrading a dual-transport proxy:** include existing HTTPS callers in the shared allowlist and configure trusted ingress to send PROXY v2. Allow a brief proxy interruption while Traefik and AgentGateway reconcile.

## [0.3.48] - 2026-12-11

- Select `piiMode: enforce`, `observe`, or `disabled` per model or MCP destination. Observe reports text findings and sends the original text. Existing `piiEnabled` settings keep their previous behavior; MCP source and attachment policies remain separate.
- Support OVH DeepSeek chat streaming, reasoning, and streamed tool calls. The processor handles OVH's assistant label and paired tool fragments and still checks that streams finish explicitly.
- Update native Copilot Chat routing and tracing, request capture and its reader connectivity, and Studio. Pin PII Engine 0.18.0, extProc 0.29.0, and Studio 0.32.0.
- Add-on OIDC 0.2.6 supports an exact approved loopback callback for public clients using PKCE S256 and k8s-stack-tooling 0.22.3 or later.
- **Before upgrading:** Split any AgentGateway binding that combines profiles requiring different provider credential headers. Such a binding now fails validation.

## [0.3.44] - 2026-12-01

- Upgrade the operations database to DocumentDB 1.2.0 on PostgreSQL 18. The first startup updates the existing extension catalogs. Back up the instance before adoption; see the [migration and recovery notes](release/migrations/v0.3.44.md).
- Add optional on-demand physical backups for auth and operations PostgreSQL. Jobs publish a tar archive and checksum without a recipient certificate.
- Pin the Studio API, web and collector images to 0.28.2, including MCP popup sign-in and discovery retry fixes. Add opt-in Studio OAuth app setup, ContextForge 1.1.2 with scoped Studio provisioning, and per-group nested Active Directory membership using Tooling 0.22.0.
- Fix Asana MCP OAuth by validating the expected token audience without sending the `resource` parameter during authorization, token exchange or refresh. Existing app credentials are retained.
- Allow MCP OAuth registrations to specify a same-origin `resource` when the provider requires a path in the token audience. Adding it to a verified Studio-managed registration preserves the existing app credentials.
- Scope External Secrets token issuance to reader accounts and disable kube-state-metrics Secret collection by default. Support approved public-browser OIDC clients and keep the add-on OIDC chart in the compatible 0.2 series.
- Update Brave Search MCP to 2.2.0 and Tailscale to 1.104.7. Accept standalone add-on selection JSON, move LibreChat reporting settings to the add-on, and pin the standalone `stack-setup` CLI to 0.8.14 where required.

## [0.3.43] - 2026-11-23

- Adopt extProc 0.25.0 with official Docling schema negotiation and visible partial-extraction warnings, including when optional notices are disabled.
- Accept valid nonempty partial PDF page subsets; reject partial extraction for structured or tool-enabled requests. Follow the [adoption notes](release/migrations/v0.3.43.md).

## [0.3.42] - 2026-11-20

- Add optional role-free LDAP directory groups.
- Adopt Studio 0.27.0 with whole-number MCP invocation accounting and explicit tool checks.
- Upgrade the gateway, Fluent Bit, OpenSearch permissions and Studio images together; the collector now reads OpenSearch events.
- The one-time cutover resets previous MCP summaries only; LLM history is preserved. Approve this reset and configure client USD pricing before adoption; see [Studio usage cutover](docs/operations/studio-usage.md).
- Use official Docling Serve with internal CPU processing or a complete external GPU service for layout, OCR and tables.
- Adopt extProc 0.24.0 for standard conversion and the Langfuse rejection-retention worker.
- Default document extraction to two pages with client-configurable limits, and preserve canonical table cells and source formula text.
- Add optional client-configurable HTTPS conversion access with Serve's fixed API key; retire the custom model-server and `native-first` paths. Follow the [Docling migration notes](release/migrations/v0.3.42.md).

## [0.3.41] - 2026-11-19



## [0.3.40] - 2026-11-19

- warning - this upgrade will reset usage statistics

## [0.3.39] - 2026-11-12

- Add exact-model MCP source overrides with compatible PII Engine `0.17.0`, extProc `0.23.0`, and Studio `0.25.0` images.
- Upgrade Engine and its policy chart together before upgrading extProc and Studio; apply model-scoped client policies only with the compatible Engine ready. Preserve session restrictions by changing the client policy version when adopting changed rules.

## [0.3.38] - 2026-11-11

- Pin ContextForge `1.1.1` and remove named-operator discovery, chart-owned MCP publication and the ignored OAuth publication input while preserving existing Studio-managed registrations and selections.
- Adopt verified Studio API/Web `0.24.0` with OAuth callback issuer forwarding and explicit rejection of retired discovery mode, completing the source pairing for ContextForge `1.1.1`.
- Require the [coordinated maintenance and preservation checks](https://github.com/neurwerk/k8s_stack_base/blob/v0.3.38/docs/operations/contextforge-upgrade.md); these source changes do not establish live acceptance or authorize deployment.

## [0.3.37] - 2026-11-10



## [0.3.36] - 2026-11-09



## [0.3.35] - 2026-11-07

- Upgrade AgentGateway and its CRDs to `1.7.0` with coordinated monitoring updates, including kube-prometheus-stack `92.21.2`, and group Langfuse sessions by verified principal and detected session.
- Adopt verified PII Engine `0.15.4`, extProc `0.20.5`, API Key Bridge `0.12.1`, Studio `0.22.1`, and shared Tooling `0.18.3` across application and auxiliary consumers; require published setup `0.8.6`.
- Restore Prometheus access to ContextForge provider metrics and align pinned validation tools and lock checks.
- Use a coordinated maintenance window and follow the [AgentGateway upgrade procedure](docs/operations/agentgateway-upgrade.md): update the separately owned monitoring and gateway CRDs in order, then allow the gateway request-log database migration to complete before reopening traffic. Preserve persistent data; recovery is forward-fix and downgrades are unsupported.

## [0.3.34] - 2026-11-05

- Exclude reviewed stateless MCP GET/405 noise from GlitchTip reporting, including complete credential identity pairs, while retaining unfamiliar diagnostics and other failures.
- Group repeated MCP authorization failures by caller and destination while preserving credential distinctions; group explicit LibreChat MCP authentication failures without collapsing destination-less errors.
- Adopt Tooling `0.18.1` and extProc `0.20.4`, fixing exact `codemode=false` compatibility and discouraging model-generated PII notices.
- Preserve reporting state during the brief service restart; see [the upgrade notes](release/migrations/v0.3.34.md).

## [0.3.33] - 2026-11-04

- Preserve trusted MCP identity after stripping caller-supplied headers and include enabled subscription providers in Codex discovery.
- Add configurable reporting policies, readable event metadata, Studio log links and reporting-pipeline health alerts; conservative defaults continue counting error events.
- Correct harmless `error=null` classification, preserve dependency-authentication failures and allow scoped application-error email ownership without muting service-health alerts.
- Adopt the extProc `0.20.3` notice fix and reporting adapter Tooling `0.17.0`.
- Allow a brief API Key Bridge restart during adoption; preserve existing credentials and reporting state as described in [the migration notes](release/migrations/v0.3.33.md).

## [0.3.32] - 2026-11-02

- Select gateway identity and provider credentials by endpoint, replacing legacy credential-mode headers with default, override and dedicated Codex routes.
- Add route-specific model discovery and support realistic 100-model catalogs within native metadata limits; ignore unsupported credential headers without weakening required authentication or allowing personal-to-global fallback.
- Adopt the matching gateway services and setup prerequisite in the release manifest; coordinate caller changes in one maintenance window as described in [the migration notes](release/migrations/v0.3.32.md).

## [0.3.31] - 2026-11-01

- Require explicit credential modes for LLM inference, with per-model allowed modes. MCP and model discovery remain header-optional.

## [0.3.30] - 2026-10-31

### Fixes and improvements

- Use `global` and `override` provider credentials with explicit mode selection through `X-Neurwerk-Credential-Mode`, no fallback to global billing, and configured/missing/disabled global-credential status.
- Show usage by person, application and named API key using verified caller information.
- Isolate attachment-policy overrides between models and preserve Ollama timing data in streamed responses.
- Use Neurwerk branding for PII protection notices and improve MCP forwarding readiness and GlitchTip ingestion and connection checks.
- Raise shared PostgreSQL defaults to 200 connections and 512 locks per transaction, with configurable limits, and honor the Alertmanager disable switch.
- Fix maintenance startup with a read-only filesystem by removing the unused control socket.
- Adopt Studio `0.21.1`, extProc `0.20.1`, API-key bridge `0.11.0`, PII Engine `0.15.3`, shared runtime Tooling `0.15.6` and setup `0.8.4`; only maintenance uses runtime Tooling `0.15.7`.
- Remove the optional WireGuard package.

### Optional features

- Add GlitchTip error tracking, log forwarding, public status pages, uptime and private-network checks, and an MCP connection; management access stays private.
- Add Tailscale private access with separately selected Kubernetes API transport; operator and API access are disabled and suspended by default.
- Provide Studio gateway endpoint and operation references, plus optional model-limit and capability metadata without changing routing or enforcement.

### Separately released add-ons

- Support independently versioned add-on definitions, tooling and credentials, with approved login/logout URLs, origins, gateway permissions and directory groups; Base does not install add-ons automatically.
- LibreChat adds optional subagents and current-message file sharing, both off by default; parent agents must opt in and sibling sharing stays disabled.
- Pipecat fixes private-page login and app-local logout; signing out clears the app session without ending the Keycloak session.
- Dify refreshes its custom API and Web images.

### Upgrade

Manual fixes might be required for add-on configuration, provider credentials and login/logout settings, database capacity settings, and replacement of removed WireGuard access.

## [0.3.29] - 2026-10-21

- Group gateway bindings by provider category, with admitted API and MCP operations for Studio's developer reference.
- Allow browser requests from the exact configured Studio HTTPS origin on external gateway routes without relaxing gateway authentication.
- Adopt verified Studio `0.20.3` API/Web, extProc `0.19.17`, API-key bridge `0.10.4` and Tooling `0.12.0` images, including the Langfuse cleanup image; restore MCP DELETE authentication without changing access rules.
- Move public MCP endpoints to `/mcp/<server-id>` without old-path aliases; coordinate external clients and the matching LibreChat `0.1.6` add-on revision.
- Disable optional Langfuse product telemetry by default without disabling application traces.
- Before reconciliation, follow the [upgrade checklist](https://github.com/neurwerk/k8s_stack_base/blob/v0.3.29/docs/releases/upgrade-0.3.29.md) for grouped-only configuration, ordered MCP metadata migration and retained Valkey storage.

## [0.3.28] - 2026-10-20

- Make Fluent Bit bulk retries idempotent with bounded responses, and recognize native severity prefixes.
- Adopt verified Studio `0.19.8` API and Web images.
- Adopt verified extProc `0.19.16` for stable timestamps in local Ollama chat streams, including the Langfuse cleanup image pin.

## [0.3.27] - 2026-10-18

- Add binding-based AI Gateway routes, inspected proxy trust, personal-provider and Codex subscription access, with explicit user permissions and no fallback to company billing.
- Adopt Studio `0.19.7`, extProc `0.19.14`, PII Engine `0.15.3`, API-key bridge `0.10.1` and Tooling `0.11.2`, including current fixes for gateway activity, request IDs, reasoning histories, Responses buffering and error diagnostics.
- Move LibreChat into an independently selected add-on; share generic database and OIDC provisioning while making network access, monitoring and maintenance explicit.
- Require standalone setup CLI `0.4.3` at the manifest's exact revision, and explicit gateway bindings and browser-client approvals before application activation.
- Retire gateway rejected-request capture while retaining cleanup of existing debug data; support separate process logging and expanded client error diagnostics.
- Follow [the upgrade steps](https://github.com/neurwerk/k8s_stack_base/blob/v0.3.27/docs/operations/upgrade-0.3.27.md), including the coordinated LibreChat ownership crossover, before reconciliation.

## [0.3.26] - 2026-10-09

- Adopt verified Studio `0.17.1` API/Web images for administrator-owned MCP setup, shared-key management, tool selection, Publish and Disable, including the native Refresh response fix.
- Authorize MCP discovery through `mcp-admin` and the caller's own provider connection, with a two-minute native grant and separate invocation permissions.
- Deliver isolated shared keys through OpenBao and External Secrets; verify the active credential version and exact native tool membership before Publish succeeds, and preserve Studio selections across later bootstrap runs.
- Use no-surge rolling updates for managed MCP consumers, including the fix for retained rollout settings during the cutover.
- Adopt verified PII Engine `0.14.0` for bounded, process-local NER caching, enabled by default with a 128 MiB accounted-byte budget per process and a fixed 24-hour entry lifetime; current rules and policy still run on every request.
- Require `openbao-stack-setup` `0.2.27`; activating Studio MCP Setup needs a separately approved clean cutover with matching charts and images, and does not import old MCP selections, shared credentials or personal connections. Follow `release/migrations/v0.3.26.md` before activation.

## [0.3.25] - 2026-10-08

- Adopt the single, digest-pinned PII Engine `0.13.0` image for Engine and model-sync; local recognition runs on CPU and remote inference services own their hardware.
- Add independent CPU rules and explicit local, remote or disabled NER selection, including language-to-model profiles; existing clients retain legacy selection until they opt in.
- Adopt Studio `0.16.3` for named operator MCP discovery, publication status and automatic checks of approved integrations.
- Isolate MCP provider publication failures and verify approved catalog identity; operator discovery remains disabled until explicitly configured.
- Before activation, adopt the compatible Base release, remove obsolete Engine device/accelerator settings and follow the NER and operator-discovery guidance in `release/migrations/v0.3.25.md`.

## [0.3.24] - 2026-10-07

- Install ContextForge by default with private TLS and encrypted database-backed OAuth storage; Vault OAuth support awaits upstream changes. Context7, Brave and GitHub presets remain disabled until explicitly selected.
- Require `openbao-stack-setup` `0.2.26` and ready ContextForge runtime/database Secrets before adoption; existing standalone ContextForge stages need a single-owner handoff to the default Base stages without deleting the database or encryption keys.
- Adopt Studio `0.16.1`, extProc `0.16.2` and API-key bridge `0.8.2` for native MCP identity, personal connections, approved-tool catalog and connection checks.
- Adopt PII Engine `0.12.0-cpu` with opt-in remote GLiNER and KServe NER; local analysis remains the default. Remote inference requires approved endpoints, narrow network access and model configuration; KServe also requires pinned tokenizer assets.

## [0.3.23] - 2026-10-06

- Prepare the AgentGateway chart's MCP assertion for `2026-07-28` alongside `2025-11-25`, retaining the existing default. New protocol traffic still requires a separately published and adopted compatible extProc image; this chart change does not upgrade the processor.
- Adopt extProc `0.16.0` for scoped MCP `2026-07-28` support alongside `2025-11-25`, retaining stateless operation, argument inspection and request-local reversal. Multi-round-trip calls, subscriptions and tasks remain unsupported; mirrored argument headers are rejected when PII is enabled.
- Update extProc to `0.16.1` so chat tool-call continuations preserve common provider reasoning metadata.

## [0.3.22] - 2026-10-06

- Remove legacy Dify charts, releases, and namespace from Base. Clients using Dify need a separately reviewed retirement or add-on handoff before adoption; the new add-on is not selected automatically.
- Move Active Directory federation to an optional Keycloak stage. Existing installations need a planned single-owner handoff before changing the platform source.
- Add unselected shared PostgreSQL and Keycloak interfaces for independent add-ons, without enabling an add-on by default.
- Improve K3s metrics, logging, and shared-service stability.
- Add private inspection controls and update pinned inspection images.
- Pin verified Tooling 0.7.4 across its Base chart consumers.

## [0.3.21] - 2026-10-02

- Adopt verified Studio 0.13.0 API and Web images with personal LLM and MCP activity, log and notice improvements. Personal activity remains off unless a client enables it.
- Require `openbao-stack-setup` 0.2.24 before adoption; reconcile the credential catalog before enabling personal activity so Studio receives its separate Langfuse project keys.
- Group MCP traces by session and reduce routine gateway, ClickHouse, and chart-source logs without disabling application traces or warnings.

## [0.3.20] - 2026-10-02

- Lower routine service, storage, gateway, and collector log volume while retaining warnings and errors; pin extProc 0.14.1.
- Disable unused ClickHouse diagnostic tables without changing application traces or Prometheus metrics.
- Allow an optional add-on source and configurable Flux log levels in client compatibility checks.

## [0.3.19] - 2026-09-30

- Pull Langfuse 4.28.1 web and worker directly from Docker Hub instead of the vendor registry.
- Remove the optional Forgejo package from Base. Clients selecting it must migrate to an independently published add-on before adopting this release; clients without it need no Forgejo action.

## [0.3.18] - 2026-09-30

- Fix PostgreSQL provisioning so Kubernetes preserves its SQL delimiters, and restore public Studio API access after adding the private notice listener.
- Deliver the existing Keycloak OIDC client Secret to Dify Beat so it can start with the Dify 1.17.1 image.
- Upgrade Dify to 1.17.1 with reviewed, digest-pinned API/Web images, Agent backend, isolated local sandbox, and scoped proxy.
- Align the plugin daemon with upstream 0.6.10 and deliver Dify Agent credentials from OpenBao.
- Dify's schema migration runs automatically; pgvector installations need no manual data move or Dify reset solely for this upgrade.
- Replace Langfuse with v4 and fresh storage. Previous Langfuse projects, traces, prompts, datasets, and other data are not migrated.
- Before adopting this release, install ClickHouse Operator Helm chart `0.0.5` from `oci://ghcr.io/clickhouse/clickhouse-operator-helm` in `clickhouse-operator-system` after cert-manager is Ready, with `certManager.enable=false`, `webhook.enable=false`, and `metrics.enable=false`; verify the operator and its `ClickHouseCluster` and `KeeperCluster` CRDs before Langfuse reconciles. These settings disable the operator's admission webhook and metrics, not cluster-wide cert-manager.
- Require Studio `0.12.0`, extProc `0.14.0`, and PostgreSQL-only API-key bridge `0.8.0` for private, verified notice-preference lookups.
- Add nine per-user notice-display settings: a master switch plus no sensitive data, policy pass, changed sensitive data, reroutes, timing, no faces, detected faces, and faces not scanned. All user settings default On.
- Let each personal API key choose Inherit, On, or Off for each setting, including the master switch; a key can turn notices On even if its user's master is Off. Master Off hides extra notices on successful answers only. Blocks and errors stay visible, and PII enforcement is unchanged.
- Require the two database credential Secret-sync packages and `openbao-stack-setup` `0.2.23` from Tooling commit `2d4af9c757366ecdf573c9aac64614545bf6a5ba`. Before adopting this level, reconcile the credential catalog and confirm all four target database Secrets are ready. The bridge starts with an empty PostgreSQL database; existing SQLite keys are not copied. The operator confirmed no relevant keys need preserving for the current clients. Remove only the old bridge PVC after the new bridge is healthy.

## [0.3.17] - 2026-09-28

- Adopt neurwerk studio `0.11.0` with its light dashboard and daisyUI theme.
- Adopt extProc `0.13.0` for attachment policy 4.1 image inspection and bounded failure reports.
- Adopt API-key bridge `0.7.1` for consistent validation error responses.
- Include optional private image-reader credential delivery with Tooling `openbao-stack-setup` `0.2.22` and `inference-runtime-manager` `0.2.0`.

### Upgrade Steps

Before enabling image inspection, install the exact Tooling prerequisites from the release manifest, reconcile OpenBao, provision the image-reader API key, and verify the optional Secret delivery.

## [0.3.16] - 2026-09-24

- Adopt extProc `0.12.0` for typed attachment policy v4 and local unchecked image normalization.
- Adopt extProc `0.11.4` for short image-policy errors, preserving successful response tables and structured API reports.
- Fix stalled log ingestion from conflicting application JSON types; preserve raw-log search and initialize collector metrics before the first error.

## [0.3.15] - 2026-09-23

- Adopt Studio `0.10.0` and link application-error emails to bounded Studio log
  searches for faster diagnosis.
- Preserve Docling error-level logs while continuing to suppress lower-level
  output, so conversion failures remain visible without logging document content.
- Use dashboard reporting version `0.1.1` to wait for captured report downloads
  and fit dashboard panels to the generated PDF.
- Give the read-only OpenSearch reporting identity access to Dashboards' saved-object
  index and stop report Jobs before email when that access is denied.
- Enable the OpenSearch Dashboards data-source feature required for convergent
  Prometheus connection and reporting dashboard provisioning, using the 3.8
  local-cluster API routes and Explore saved-object support.
- Require `openbao-stack-setup` `0.2.21` before enabling OpenSearch reporting.
  Reconciliation adds the data-source encryption key, reporting identities, and
  the OpenSearch SMTP credential copy without rotating existing values.
- Add an opt-in Prometheus-backed OpenSearch performance dashboard and hardened
  daily PDF email reporting with dedicated least-privilege identities.
- Replace OpenSearch and OpenSearch Dashboards 2.18 with fresh 3.8 installations.
  OpenSearch receives new workload, service, certificate, PVC, and archive bucket
  identities; existing indices, snapshots, and Dashboards saved objects are not migrated.
- Exclude DocumentDB's expected Atlas capability probe from application-error alerts while retaining the log and alerting on other gateway failures.
- Make application-error email timing, resolved notifications, and active hours client-configurable without delaying critical availability alerts.

### Upgrade Steps

Before enabling OpenSearch reporting, install `openbao-stack-setup` `0.2.21` and
complete one catalog reconciliation. Do not start the reporting workloads until
the `monitor-opensearch` ExternalSecret is Ready with the new fields.

Expect OpenSearch downtime and a temporary log-ingestion gap while the empty 3.8
cluster starts. Verify log ingestion, Studio log search, Dashboards login, ISM, and
snapshot creation before manually deleting PVC
`opensearch-cluster-master-opensearch-cluster-master-0` and the retained
`opensearch-archive` bucket.

## [0.3.14] - 2026-09-22

- Require `openbao-stack-setup` `0.2.20` for OpenBao reconciliation so accepted
  asynchronous token-store maintenance no longer aborts stale-accessor cleanup.
- Simplify repository validation without changing platform runtime artifacts.

### Upgrade Steps

Before upgrading, run openbao-stack-setup 0.2.20 reconciliation and wait for
`OpenBao reconciliation completed.` Existing credentials and persistent data are preserved.

## [0.3.13] - 2026-09-21

- Add an authenticated, internal-only OpenSearch Dashboards interface for operational log inspection.
- Add grouped email notifications for application errors, timeouts, stream-processing failures,
  and unavailable chat/API dependencies, with bounded Fluent Bit metrics and optional Studio log links.
- Adopt verified extProc `0.11.3` in chart `1.3.7`: cached PII reroutes retain
  historical reports without incorrectly requiring current reversal mappings,
  preventing adapter-generated HTTP 503 failures on retries.
- Adopt verified Tooling `0.7.2`: absent mapped AD groups warn and remain
  configured for later discovery; genuine synchronization failures still block activation.
- Improve extProc stream capacity, Service endpoint routing and graceful drain; keep PII suffix validation offline.
- Add opt-in policy-aware image forwarding: `pass` detections permit images;
  text transformations send extracted, policy-processed text without images and
  preserve reversible replacement. Face actions and approved reroutes still apply.
- Distinguish empty image text from extraction failures and policy blocks with
  configuration-specific messages. Successful text-only fallback is a notice.
- Adopt PII Engine `0.10.1` with its exact image digest. AgentGateway chart `1.7.3`,
  Fluent Bit chart `1.0.2`, and monitoring chart `1.0.2` supply the updated runtime.

### Upgrade Steps

Before upgrading, run openbao-stack-setup 0.2.18 reconciliation to provision the required OpenSearch Dashboards credentials.
Deploy the compatible extProc `0.11.3` runtime before selecting
`imageForwarding: if-policy-allows` under attachment policy v3. Then migrate the
intended client model entries from the existing strict mode. The new mode requires
enabled extraction, text PII and face protection; explicit client settings retain
their meaning. See [policy-aware image forwarding](https://github.com/neurwerk/k8s_stack_base/blob/ba7aab63b6029496f9b5983401f7a825e3924b55/README.md#policy-aware-image-forwarding).

## [0.3.12] - 2026-09-21

- Allow explicit HTTP opt-in for private Docling inference backends; HTTPS remains the default.

## [0.3.11] - 2026-09-20

- Fix LDAP provisioning and allow client-configured connection/read timeouts with Tooling 0.7.1.

## [0.3.10] - 2026-09-20

- Allow Ceph health warnings through readiness while retaining storage checks.

## [0.3.9] - 2026-09-20

- LDAP group-to-access mappings without a Keycloak extension; verified LDAPS by
  default, with explicit plain LDAP support.
- Docling processing for PDF, Office, text, Markdown and CSV, using local CPU
  parsing/OCR or a private vision reader.
- JPEG/PNG processing and opt-in HEIC/HEIF phone photos, with rotation, resizing
  and metadata removal.
- Per-model attachment rules: block, process/extract, or explicit passthrough;
  separate controls decide whether extracted text or checked images are forwarded.
- Face policies can block, send text only, or route to an approved local model;
  text PII checks remain separate, and failed required checks stop processing.
- Clearer photo errors, bounded processing, temporary-result cleanup and stronger
  storage readiness checks.
- Verified runtime pins: Tooling `0.7.0`, extProc `0.10.1`, PII Engine `0.10.0-cpu`
  and Docling `1.33.0`. New features stay opt-in.

### Upgrade Steps

1. Verify backups and the supported signed-release transition; preserve existing
   data, credentials and local administrator access. Downgrades are unsupported.
2. Use `openbao-stack-setup 0.2.17` at the exact revision in the manifest.
   Do not bootstrap an existing installation or rotate valid credentials.
   Deploy PII Engine `0.10.0-cpu` and extProc `0.10.1` before starting Docling or
   selecting explicit attachment modes, policy v3, image uploads or face actions.
3. For **Docling**, stage its namespace, selected values and secret delivery first;
   run approved `stack-setup reconcile` before starting it. For `private-vlm`
   (also called `remote`), use `stack-setup secret set docling-inference` only
   for missing/changed credentials; complete certificate and
   Reloader setup before enabling the service and uploads.
4. For **LDAP**, apply enabled values, secret delivery and directory egress first;
   use `stack-setup secret set active-directory` only for missing/changed bind
   credentials. CA trust is required for LDAPS, not plain LDAP; use one group list.
   Mapping changes briefly disable federation and stay disabled on failure.

Exact setup commands and the normal custody procedure are in the
[OpenBao runbook](https://github.com/neurwerk/documentation/blob/main/dev/operations/openbao.md);
see [attachments](https://github.com/neurwerk/documentation/blob/main/dev/architecture/docling.md)
and [face policies](https://github.com/neurwerk/documentation/blob/main/dev/architecture/face-image-policy.md)
for feature activation details. Publication does not activate these features.

### Limits

- Plain LDAP sends passwords without TLS. A private vision reader sees original
  content before PII checks; passthrough requires PII/face protection off.
- Split-line/table-cell PII reconstruction is unsupported.
- The existing partial-stream completion limitation (#108) remains accepted for
  interactive chat, not unattended actions.

## [0.3.8] - 2026-09-15

- Make Forgejo, the one-device WireGuard pilot, and maintenance pages available
  as optional stable features. They stay disabled until selected by a client.
- Reuse operator-confirmed testing; no disposable-server or restore rehearsal
  is required for release or upgrade approval.

## [0.3.7] - 2026-09-15

- Accept tool descriptions up to 20,000 characters with PII Engine `0.8.1-cpu`
  and extProc `0.7.1`. PII also supports usage reporting in streamed chat.
- Fix Studio startup: `0.9.1` stops the API if initialization fails.
- Fix DocumentDB background workers that could not connect to their database.
- Let `platform-admin` manage supported applications, with per-client exclusions.
  Model/MCP access remains separate.
- Add trusted group information to gateway requests with API-key bridge `0.7.0`.
  This does not grant additional permissions.
- Add offline checks for application access settings and dependencies. These
  checks do not enforce network restrictions.
- Make release notes and migration sections optional; the manifest defines compatibility.
- Add staged Forgejo hosting, a one-device WireGuard pilot, and maintenance pages
  using Tooling `0.6.2`. These packages remain excluded from stable use.

### Upgrade Notes

An already-configured `v0.3.6` installation using supported packages needs no new
OpenBao reconciliation.
Model bundles are unchanged; this release updates the CPU image, not CUDA.

### Known Limitations

- An interrupted streamed answer can still look complete (#108). This is accepted
  for interactive chat, not unattended actions.

## [0.3.6] - 2026-09-14

- Fix delayed model/MCP streams and incorrect MCP cleanup/error responses.
  Use API-key bridge `0.6.0` and agentgateway_extproc `0.7.0`.
- Update Studio to `0.9.0` with user search and recent sign-in summaries.
- Fix Keycloak's Remember me label contrast with theme `0.1.2`.

### Upgrade Notes

- Gateway MCP is now stateless. Existing clients must initialize again without
  `Mcp-Session-Id`; persistent sessions and standalone event subscriptions are
  unsupported. PII checks remain per call, but a previous blocked MCP call does
  not automatically block later calls. Model conversation handling is unchanged.
- `keycloak-admin` gains `realm-management/view-events`, which grants broader
  event access than Studio's summaries. After role provisioning completes,
  administrators must obtain fresh tokens, for example by signing in again.
- No database migration or PII Engine upgrade is required. Preserve existing data.

### Known Limitations

- An interrupted answer can still look complete (#108). This remains accepted
  for interactive chat; reassess before unattended actions.

## [0.3.5] - 2026-09-10

- Support company name and PNG/SVG logos in Keycloak.
- Breaking changes: N/a.

## [0.3.4] - 2026-09-09

- Support verified TLS for static MCP servers (`tls: true`, explicit upstream port).
- Update Studio to `0.8.0`: daily model usage, Tokens/USD charts, and self-profile landing.

## [0.3.3] - 2026-09-09

- Standardize platform-owned access groups and separate application, model, and MCP permissions.
- Define 13 canonical `neurwerk-` groups in
  `charts/keycloak/realm-config/realm-roles/files/standard-access.yaml`; application
  realm roles and composites are unchanged. Seven chart versions advance; runtime
  images, prerequisites, package exclusions, and exceptions remain unchanged.

### Breaking Changes

- Remove `authKeycloak.accessGroups`, `authKeycloak.realmRoles`, and
  `authKeycloak.realmRoleComposites` overrides, including empty keys. Use canonical
  initial-admin and directory memberships, and require
  `openrouterCatalog.grantToAccessGroups: false` in effective client values.
- Grant model and MCP permissions explicitly through
  `authKeycloak.agentgatewayAccessGroups`, only to `/access/neurwerk-llm-all-users`
  and `/access/neurwerk-mcp-all-users` respectively. No application/admin group
  grants, cross-resource grants, or automatic grants for future catalog additions.
- Follow [the migration instructions](release/migrations/v0.3.3.md) for separate
  client/source changes and one-time manual cleanup of superseded unprefixed
  groups in unused development realms. Fresh installs use canonical defaults
  without cleanup. Stable upgrades are supported; alpha promotion and downgrades
  are unsupported. Recovery is forward-fix; no live transition is claimed.

## [0.3.2] - 2026-09-08

- Preserve required network access in public-DNS mode.

## [0.3.1] - 2026-09-07

### Compatibility

- Support fresh installation only into an independently verified empty or
  replacement environment. Disposable existing data does not establish that
  prerequisite and does not authorize deletion.
- Stable upgrades, alpha promotion, and downgrades are unsupported. Recovery
  requires replacement restore; no in-place migration or live recovery evidence
  is claimed. The signed predecessor is `v0.3.0`.

### Fixed

- Route canonical public endpoint traffic from applications and the Keycloak
  initial-administrator email Job through selected Traefik Pods on TCP `443` by
  default, while preserving explicit `public-dns` behavior for clients whose
  canonical endpoints resolve publicly.
- Include routing PR #70 and Studio pin PR #74 through
  `d839c17743dea6ce88c0e83da9a204d4edcecf8a`. Application and Keycloak
  initial-admin charts advance from `1.0.1` to `1.0.2`.
- Pin Studio API and Web images and application versions to `0.7.1`, fixing
  valid nullable `stream_options` responses being rejected with HTTP 502
  (Studio #14). API chart `1.1.0` advances to `1.1.1`; Web chart `1.0.1` advances
  to `1.0.2`. The historical Studio `0.1.1` to `0.7.0` change was numbering only,
  not a feature rollout. Other image pins and release prerequisites are unchanged.

### Breaking Changes

- Set `canonicalEndpointRouting.mode: public-dns` explicitly for affected
  workloads whose canonical endpoints resolve publicly. The default is
  `internal-traefik`; unknown values fail rendering. In default mode the Keycloak
  action-email Job no longer permits general public HTTPS egress.
- For internal routing, stage client values, adopt the reviewed platform release,
  and verify policies before separately enabling exact CoreDNS rewrites. Do not
  assume the client and platform sources reconcile atomically.

## [0.3.0] - 2026-09-04

This version jump avoids conflicts with versions from the removed historical repository.

### Added

- Persist metadata-only AgentGateway request usage in the operations PostgreSQL
  service and expose authorized usage queries through Studio's private API path.

### Changed

- Move concrete OpenRouter model selection and complete model pricing to
  client-owned ConfigMaps while retaining platform rendering, authorization,
  Dify wiring, limits, and fail-closed validation.
- Pin AgentGateway extProc 0.1.3 so PII-disabled full-duplex responses preserve
  provider response bytes.
- Replace future stable-source allowlists with an explicit supported or
  fresh-install-only release policy.

### Compatibility

- Support fresh installation into a verified empty or replacement environment
  and promotion from exact alpha commit
  `dbcac5d1b3069edd5bb65dd57df95dccfba1f6d1`.
- Do not support stable upgrades or downgrades; recovery requires a replacement
  restore.

## [0.1.1] - 2026-09-03

### Changed

- Make installation into a verified empty or replacement environment a platform
  invariant instead of a release-specific compatibility option.
- Update Agentgateway to 1.5.0, including its controller, data plane, Helm
  dependency, and out-of-band CRD prerequisite. The release requires JWT issuer
  and configured audience claims and normalizes cached-token usage accounting.
- Send the initial Keycloak administrator's required-action email only after
  the public HTTPS issuer is ready, with a configurable 30-minute link lifetime.
- Update the Kubernetes initialization Tooling image to `0.1.1`.
- Pin PII Engine 0.1.1 and Agentgateway extProc 0.1.2 images, including support
  for standard streamed usage request and response shapes.

### Fixed

- Complete signed-tag release publication from the exact tag checkout and bound
  release evidence validation at the released tag.
- Prevent K3s Traefik rolling updates and ServiceLB from competing for host ports
  80 and 443.

### Compatibility

- Support promotion only from alpha commit
  `5a392c5cb4485fb9faef41840c63af1db6aa60fb`; no stable source upgrade or
  downgrade is supported.
- Classify recovery as a configuration revert to the validated alpha commit.
- Continue to support installation into a verified empty or replacement
  environment as a platform invariant.

## [0.1.0] - 2026-09-01

### Added

- Establish the aggregate platform package with immutable application and image
  pins, signed-tag trust, and complete-history provenance.
- Include the namespace, infrastructure, and application packages by default.
- Record optional packages and reviewed exceptions explicitly.

### Compatibility

- Fresh installation is supported. Upgrades and downgrades are unsupported.
- Recovery requires replacement restore.
