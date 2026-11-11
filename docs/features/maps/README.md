# Maps

## Overview
Maps owns provider-neutral geographic search/geocoding/reverse-geocoding/routing primitives and production integration with the configured open-source map stack. It does not own AOS marketplace location reference data.

## Responsibilities
Maps validates and bounds geographic inputs, normalizes provider results, calls configured map/routing providers with timeouts/retries, protects precise-location privacy, and defines service topology/caching/error behavior.

## Boundaries
Localization owns configured `AOS Location` labels/country membership. Sellers and Ads own their persisted marketplace/business location relationships while consuming Maps primitives for geographic capability. Maps does not own seller/ad lifecycle.

## Architecture
```text
Versioned Maps API -> maps service/provider abstraction -> shared cache -> Photon/OpenSearch / Valhalla / basemap services
Consumer domains -> Maps primitives + Localization location vocabulary
```

## Data Model
Maps is primarily a service domain. It consumes `AOS Location` as Localization-owned reference data and Seller/Ad coordinate fields through their owning domains; it does not introduce a second canonical location aggregate.

## Fields
| Owner | Field group | Constraint | Purpose |
|---|---|---|---|
| Localization / AOS Location | name/location/country/active | canonical reference | Marketplace location selection/labeling. |
| Seller/Ad owner | latitude/longitude/location links | bounded/validated | Persisted domain-specific geographic context. |
| Provider result | coordinates/label/provider ID | normalized transient data | Provider-neutral map/search response. |

## API
Maps endpoints expose current place-search/geocode/reverse/routing capabilities listed in the generated inventory. Inputs are bounded, coordinate ranges are validated, provider failures are normalized, and precise location is never inferred into another user's private state.

<!-- BEGIN CODE-DERIVED ENDPOINTS -->
## Endpoint inventory (code-derived)

This table is generated from the current `@frappe.whitelist` declarations. Business semantics are documented below; do not hand-edit this inventory.

| Endpoint | HTTP | Decorator access | Audience |
|---|---|---|---|
| `autocomplete_places` | GET | Guest allowed | Client |
| `calculate_route` | POST | Session required | Client |
| `reverse_geocode` | GET | Guest allowed | Client |
| `search_places` | GET | Guest allowed | Client |

`Any*` means the whitelist decorator does not restrict HTTP methods; the implementation contract below remains authoritative for intended client use.
<!-- END CODE-DERIVED ENDPOINTS -->

## Cross-feature Dependencies
Sellers and Ads consume Maps for geographic operations and Localization for marketplace location vocabulary. Maps consumes external/provider services only through its provider adapters and does not duplicate Seller/Ad authorization rules.

## Transaction / Concurrency Model
Provider calls are read-oriented and do not hold long database transactions. Durable owner-domain writes occur in Sellers/Ads after geographic validation. Shared cache/provider services make behavior independent of the application node handling a request.

## Caching
Provider-safe query/result caches use shared Frappe/Redis infrastructure with bounded TTLs and normalized keys; process-local mutable caches are not required for correctness.

## Performance / Scalability
Requests are bounded, timed out and cacheable where safe. Photon/OpenSearch, Valhalla, tiles and network latency are likely scaling bottlenecks rather than Python object creation. Horizontal capacity and data-region topology require load/latency testing.

## Testing
Maps tests cover validation, provider normalization, timeout/error behavior, caching, privacy-sensitive inputs and consumer integration boundaries. Provider calls are mocked at the adapter boundary so tests remain deterministic and do not create unrelated persistent marketplace records.

## Detailed Reference

### Feature overview

Maps owns the provider-neutral global place-search/reverse-geocoding contract, WGS84 coordinate validation, routing boundary, seller-location geospatial primitives shared with the Seller domain, Maps caching/limits/failure semantics, and the operational basemap/geocoder infrastructure in this repository. It does not own account identity, localization reference data, social relationships/capabilities, seller lifecycle, catalog data, or device geolocation permission state.

The production design is global. No country, marketplace, Localization country, or seller market limits map coverage. Localization may bias language/country ranking only when the client deliberately supplies that context.

### Global map behavior

The basemap covers the world. A client may pan, zoom, inspect and search globally. Search accepts an optional two-letter `country_code` filter, but no country filter is applied by default. Coordinates use WGS84 / EPSG:4326. Named API fields are always `latitude` then `longitude`; GeoJSON/provider geometry follows RFC 7946 order `[longitude, latitude]`. Latitude is `[-90, 90]`, longitude is `[-180, 180]`, and AOS stores explicit seller coordinates at seven decimal places.

The Maps client contract uses a MapLibre GL JS versioned PMTiles basemap. Initial camera fallback is: device location when permission is granted, otherwise existing Localization context when it can provide a useful coarse camera hint, otherwise a neutral global viewport. No Nairobi/Kenya fallback is part of the Maps contract.

### Device location and precise-location privacy

Browser/native geolocation is a client runtime concern. AOS does not request, continuously track, or automatically persist device GPS coordinates. The web phase should request location only from a secure origin and only when needed for current-location UX.

Precise coordinates remain client-side for simple centering/recentering. They are sent to AOS only when the user invokes a server operation that needs them: optional autocomplete bias, explicit reverse geocoding, routing, or an explicit seller-location mutation. Autocomplete/search/reverse/routing request coordinates are not persisted by Maps. They are excluded from Maps structured logs; cache keys use one-way SHA-256 digests rather than embedding queries or coordinates.

The existing explicit seller-location workflow persists the selected coordinates and normalized address snapshot on `AOS Seller`. That data is Seller-owned, requires the existing Seller authorization path, and remains until replaced, removed, or the owning Seller record is deleted. Maps does not silently copy current device GPS into Accounts or user profile data.

### Architecture

#### Rendering

The intended web renderer is MapLibre GL JS. Rendering stays client-side and does not depend on Photon/OpenSearch internals.

#### Basemap

The production path is:

`dated OpenStreetMap planet PBF -> offline Planetiler build -> versioned PMTiles -> S3-compatible object storage -> CDN -> MapLibre clients`

`infra/maps/scripts/download-planet.sh` validates a pinned snapshot SHA-256. `build-world-pmtiles.sh` runs Planetiler as an offline resource-isolated job and atomically publishes the local artifact only after PMTiles validation. `publish-basemap.py` uploads a versioned immutable object first and writes `basemap/current.json` last, so publication is atomic from the client/CDN perspective. Old object versions provide rollback.

AOS request/API containers never generate planet tiles. The supplied Nginx Maps origin only exposes `/basemap/*`, supports byte ranges needed by PMTiles, and proxies the private MinIO/object-storage endpoint. That object-origin location deliberately does not inherit the generic application proxy-header snippet: it sends one loopback MinIO `Host`, strips client `Authorization`, does not forward the browser-facing `X-Forwarded-*` chain, and publishes one deterministic `Accept-Ranges: bytes` response header. This prevents malformed duplicate-host S3 requests while preserving PMTiles range semantics. Production should put a globally distributed CDN in front of that origin. Public OpenStreetMap community tile servers are not an AOS production dependency.

Planetiler/OpenMapTiles-compatible vector content is chosen because world basemap traffic becomes static and CDN-cacheable. Martin/PostGIS are deliberately not introduced for the static basemap. They should be added only if future AOS-owned dynamic spatial layers require server-generated vector tiles/spatial queries.

#### Geocoding/search

The canonical geocoder is self-hosted Photon. AOS owns the public API and normalizes Photon GeoJSON into a stable place model; clients never call Photon/OpenSearch directly and never receive Photon/OpenSearch hostnames or raw documents.

Photon runs as stateless application replicas against an external OpenSearch 3.8.0 cluster. The repository pins Photon 1.2.0 with a verified JAR SHA-256 and a digest-pinned JRE base image. Operators must independently verify the artifact checksum before changing the pinned Photon release.

#### Production OpenSearch node template (non-deploying)

`infra/maps/opensearch/opensearch.node.yml.template` records the reviewed OpenSearch 3.8.0 node settings and remains **non-deployable** by design. It contains unresolved private node identity/address, three private seed DNS identities, three exact transport node certificate DNs, and a separate administrator certificate DN. Never substitute guessed peer addresses or reuse administrator certificates as node certificates. Node certificate SANs must match the approved private peer DNS names; private DNS, host firewall allowlists, and provider VLAN reachability require independent verification.

The template enforces the Security plugin, authenticated REST-layer HTTPS, transport mTLS with hostname verification, custom certificate paths relative to the OpenSearch config directory, memory locking, private address binding, and separate three-node discovery. Node certificates must have both appropriate client and server TLS usages unless a separately reviewed configuration enables distinct transport certificates. The REST authentication roles, import credentials, cluster-manager bootstrap, Docker host/bridge networking, JVM sizing, data-directory ownership, certificate distribution, snapshots, and Photon gateway are separate deliverables. This file is **not** a Compose manifest, cannot create certificate material, and does not authorize service startup.

For a brand-new cluster, `cluster.initial_cluster_manager_nodes` is a *one-time bootstrap* setting. It is deliberately absent from the steady-state template; operators must execute a separately approved initial-cluster bootstrap and remove that setting afterward. Never use `discovery.type: single-node` to bypass missing production peers. Check the non-deploying template with `python3 ci/validate_opensearch_node_template.py`; policy and negative-case tests run in repository CI. Even a passing template check does not replace `python3 ci/validate_opensearch_plan.py --require-ready`, live certificate and network evidence, or production deployment approval.

#### Production OpenSearch certificate preflight (non-deploying)

The production certificate authority (CA) must be operator-controlled; **no CA private key, node private key, administrator private key, certificate inventory containing secrets, or issued certificate is committed to Git**. The example `infra/maps/opensearch/tls/certificate-inventory.example.json` is intentionally incomplete. Its names, private addresses, DNS names, and distinguished names must match the approved three-node production inventory, rather than invented placeholders.

OpenSearch 3.8.0 requires node transport certificates with **both** TLS server and TLS client Extended Key Usages (EKUs) when using the shared transport certificate mode in `opensearch.node.yml.template`. Issue a distinct leaf certificate/key per node with `CA:FALSE`, the precise reviewed private DNS name and IP in its SAN, and an unencrypted PKCS #8 key protected by file mode `0600` or stricter. The superadministrator must use a **different client-only certificate/key**, whose RFC2253 subject DN matches `plugins.security.authcz.admin_dn` but none of the node DNs. Never copy the superadministrator private key onto OpenSearch serving nodes or the Photon gateway. Keep the CA signing private key offline or in approved controlled PKI; distribute only the CA trust certificate and approved leaf material. Certificate rotation must preserve verified issuer/SAN/DN expectations or use a separately planned change.

After all three nodes and their verified identities exist, operate the check on a **separate, access-controlled certificate provisioning/verification workstation**, before distributing node keys. Keep the temporary verification bundle (CA certificate, three node cert/key pairs, and administrator cert/key) outside the repository, in an owner-only directory. Fill a private copy of the example inventory at an operator-only path; confirm its expected private IPs and names match the reviewed `production-inventory.json` and the node template. The command is:

```bash
python3 ci/validate_opensearch_tls.py \
  --plan infra/maps/opensearch/production-inventory.json \
  --inventory /secure/operator/tls-inventory.json \
  --cert-root /secure/operator/tls-bundle
```

The checker compares identities against the reviewed plan, validates CA trust and remaining validity (at least 30 days), explicit node DNS/IP SANs, dual node EKUs, client-only administrator EKU, certificate-to-key matching, distinct certificate keys/DNs, PKCS #8 encoding, and private-key permissions. It fails closed on placeholders, unverified nodes, unsafe permissions, symlinks, repository-local secret material, and incorrect chains. It **does not** issue certificates, copy/distribute keys, verify live host connectivity, attest the operator's identity, or authorize startup. All test X.509 keys are ephemeral and removed by the unit suite; the tests create no persistent production material.

Certificate validation must be repeated for each issued/rotated certificate bundle and independently verified against the actual node/host deployment. Operational readiness additionally requires private DNS/transport reachability, node isolation and firewall, RBAC, Photon gateway restrictions, snapshot restore, and approval under `ci/validate_opensearch_plan.py --require-ready`. These remain separate blockers; a green CI run does not authorize deployment.

#### Production OpenSearch RBAC design (non-deploying)

The non-deploying review templates `infra/maps/opensearch/security/roles.yml.template` and `roles_mapping.yml.template` establish **two different application identities**. They follow OpenSearch Security's version-2 role and role-mapping schemas, but contain deliberately unresolved usernames and must **not** be loaded into a running cluster. Credentials, role administration, and deployment remain separate operator-controlled actions; the superadministrator certificate is not an application credential.

The `aos_photon_query` role currently grants only `indices:data/read/search` on the exact staging-verified `photon` index. It has **no cluster, write, tenant, wildcard, snapshot, security-administration, or alias-management privileges**. The separate `aos_photon_import` role grants **no privileges at all** until the actual Photon 1.2.0 import sequence has been recorded against an isolated disposable OpenSearch target and its minimal actions reviewed. This fail-closed importer definition is deliberate, not a functional import implementation. Assign the query and importer identities separately; never map an identity by a wildcard host, `*` username, broad backend role, or default administrator role. The index name and action list must be changed only through reviewed evidence from the exact running Photon release.

**Important:** OpenSearch roles grant internal actions, **not a REST path/method allowlist**. A single REST call may need multiple permissions. The existing `PHOTON_OPENSEARCH_TRANSPORT_ADDRESSES` contract alone does not establish the exact HTTP request sequence or whether the intended gateway works with Photon 1.2.0. Before approving production credentials or a restricted gateway, capture representative search, reverse, readiness and import traffic on disposable isolated services, derive necessary OpenSearch permissions, and run both successful-operation and **denied-write/denied-administration** integration tests. The gateway must separately constrain routes, methods, request size, rate and authentication, avoid forwarding user-supplied credentials, and deny public access. No general-purpose authenticated proxy may be substituted without those tests.

Check the review templates with `python3 ci/validate_opensearch_rbac.py`. Eleven negative/contract tests run through repository-quality CI. Passing these tests **does not** provision or verify identities, authenticate Photon, demonstrate gateway compatibility, or authorize startup. The cluster inventory's `security_roles_verified` and `gateway_isolation_verified` flags stay false until independent live evidence and approval exist.

#### Photon 1.2.0 / OpenSearch compatibility evidence (non-deploying)

`infra/maps/opensearch/photon-compatibility.json` is a **source-level compatibility inventory**, checked by `ci/validate_photon_compatibility.py` and its isolated unit tests. It verifies that the AOS Photon Dockerfile retains the authoritative SHA-256 artifact pin and identifies OpenSearch client calls from the upstream `komoot/photon` tag `1.2.0`. It is not an observed HTTP trace or proof that the proposed gateway works. The validator deliberately rejects an unsupported release/digest, broadened query/import roles, an exposed gateway contract, or claims of observed traffic/verified tests without new reviewed evidence. Use `--require-runtime-evidence` to demonstrate that the current release readiness gate remains blocked.

**Observed staging prerequisites:** Photon is running with the pinned JAR; the `photon` index and its metadata exist; `synonymsInstalled: false`. AOS enables Photon metrics in Compose. Upstream Photon 1.2.0 creates external clients with explicit `http` scheme and no native authentication configuration in its externally configured transport path. It calls OpenSearch for startup cluster health, index mapping and index refresh; place, reverse and structured search; and metrics count, index statistics and cluster health. The index refresh operation is not interchangeable with pure document read permissions. Conditional synonym update can additionally close an index, change settings and reopen it. The operator must demonstrate that the serving configuration does not enable this mutation path, or isolate it into a separately authorized maintenance workflow.

**Importer risk:** The upstream import path can inspect and delete an existing `photon` index, create a new index and mapping, and perform bulk indexing. The AOS `import-photon.sh` script guards its target by operator confirmation, but this is **not sufficient on its own** to prove the target cannot touch an active production index. The `aos_photon_import` role therefore remains privilege-free until an inactive disposable target, independent network/identity separation, and observed import operations are reviewed.

**Required isolated runtime proof before gateway or RBAC expansion:** use a disposable OpenSearch 3.8.0 service (never the staging or production index), a version/digest-verified Photon 1.2.0 container, and an instrumented private HTTP ingress to the proposed gateway. Record only **sanitized** method, path template, operation phase, status class, and authorization result; never retain search query terms, coordinate parameters, headers, credentials, bodies, cert/private-key material, or full URLs. Exercise startup, `/api`, `/reverse`, `/structured`, status and enabled metrics, plus isolated import/rebuild and expected denials of write, index deletion, snapshot and security-administration requests. Verify gateway HTTPS upstream CA/hostname validation, server identity, credential injection **without** forwarding client credentials, ingress isolation (no public bind), request size/timeouts, and explicit method/path allowlisting. Derive narrowly scoped OpenSearch *internal action* permissions from observed denials; do not conflate them with REST routes. No wildcard roles, no unrestricted authenticated proxy, and no unverified automatic reindex or synonym mutation.

The source-derived entries in the inventory are **candidate operations**, not permission grants or verified wire requests. All wire-traffic and integration gates are false. Tests and a green PR confirm only that the repository retains the restrictive design; they do not mark `security_roles_verified` or `gateway_isolation_verified` true or approve service startup. Those gates require the separate compatibility experiment and operational approval.

#### Photon gateway isolated TLS experiment (non-deploying)

`ci/photon_gateway_experiment.py` is an **import-only disposable test fixture**, not an application gateway. It exposes no CLI, Compose service, public listener, credentials, or runtime configuration. Its unit tests `ci/test_photon_gateway_experiment.py` use an ephemeral test CA/server certificate, temporary private keys deleted at teardown, a fake HTTPS OpenSearch response server bound to loopback, and a synthetic HTTP client. No traffic reaches staging or production, and no actual Photon container or OpenSearch process is started.

The fixture demonstrates mechanics that a future gateway must preserve: HTTP ingress restricted by the test to loopback; a verified-certificate HTTPS loopback upstream; a synthetic upstream Basic identity that is never accepted from an incoming client; method/path allowlisting; refusal of client Authorization, Cookie, proxy and hop-by-hop headers; bounded JSON request/response sizes; rejection of dangerous index writes, index refresh, index deletion, snapshot or security management, unapproved query strings, redirect responses, and invalid TLS trust. The gateway forwards no client headers or untrusted Host, and records only successful *method*, fixed *route template* and *status class* in transient memory. No full URL, request bodies, coordinates, search terms, client headers or credentials are retained. All allowed paths are **provisional source-derived candidates**, not observed Photon 1.2.0 wire requests.

**Not yet compatible:** Real Photon 1.2.0 startup includes `POST /photon/_refresh` or an equivalent OpenSearch refresh operation; this isolated fixture denies index refresh rather than silently simulating success or granting the query role an unreviewed index-maintenance privilege. It also does not prove the client's actual HTTP methods, paths, cluster-health parameters, response expectations, metrics collection, or authentication authorization against OpenSearch Security. It is not safe or sufficient to package the fixture as a production proxy. The release checks `python3 ci/validate_photon_compatibility.py --require-runtime-evidence` and `python3 ci/validate_opensearch_plan.py --require-ready` must continue failing until those separate findings are addressed with independently verified evidence.

The **next** gated experiment must run actual digest-verified Photon 1.2.0 against a disposable isolated OpenSearch 3.8.0 and dedicated authentication/TLS gateway. Capture only sanitized operation metadata; verify startup, place/reverse/structured search, metrics, deliberately denied mutations and a destructive import *exclusively against a disposable inactive index*. Derive exact permitted OpenSearch internal actions from audited request/denial evidence, review a production-grade proxy implementation and its network isolation independently, and never change the current RBAC templates based solely on this synthetic fixture.

#### Disposable real Photon/OpenSearch HTTP wire capture (manual CI-only)

`ci/run-photon-wire-probe.sh` is an **opt-in, non-deploying experiment** that starts the real, checksum-pinned AOS Photon 1.2.0 image and the existing production-inventory-pinned OpenSearch 3.8.0 image on an **ephemeral GitHub-hosted Ubuntu runner**. The test also uses the exact Python image digest already pinned by the Translation Dockerfile for a disposable HTTP recorder. All images are downloaded/built by the runner. It has no GHCR publication, SSH, host-port publishing, production credentials, persistent data volumes, or dependency on `aos-staging` or `aos-maps-prod`. The test runs only inside a newly created Docker `--internal` network with automatic cleanup of its containers, network and locally built Photon image. The CI runner's `vm.max_map_count` is adjusted only in this opted-in workflow, never on an AOS host.

**Explicit invocation after this PR has passed review and merged:** open GitHub Actions → **CI** → **Run workflow**; select `main`, tick **run_disposable_photon_wire_probe**, and launch the run. The checkbox defaults to false. All normal PR, push and manual CI runs without that checkbox skip this experiment; the existing CI Required Gate remains unchanged and still requires every job to pass. Only operators authorized to trigger the repository workflow should start this resource-intensive experiment. No additional production Maps servers are needed for it.

The experiment imports two **fictional** place records from `ci/fixtures/photon-wire-probe.jsonl` into a throwaway single-node OpenSearch index, verifies nonzero document count, then runs an actual Photon serving container and calls `/status`, `/api`, `/reverse`, `/structured` and `/metrics`. The recorder runs in distinct import and serve phases. For real Photon requests it writes only the known fixed HTTP method and route template, status class and forwarded flag; unknown paths become `unclassified`. The resulting artifact contains `import.jsonl`, `serve.jsonl` and an aggregated `summary.json`. It excludes query strings, search text, coordinates, headers, credentials, request bodies and raw client request URLs. Serving mode denies bulk writes, deletion and security-administration access and verifies that the throwaway index survives.

**Security limitation:** the disposable OpenSearch node intentionally uses `DISABLE_SECURITY_PLUGIN=true` and `discovery.type=single-node` *only within its internal, throwaway container network*. The recorder uses unauthenticated HTTP solely to observe the upstream Photon client's actual request methods. These settings are categorically forbidden for production. This experiment therefore **does not** prove HTTPS, mutual TLS, OpenSearch RBAC, gateway credential isolation, resilience or production compatibility. The earlier PR #39 fixture proves some synthetic TLS and denial mechanics only; neither experiment by itself authorizes changing `aos_photon_query` or `aos_photon_import` roles. Any captured methods and paths must be reviewed before designing authenticated gateway allowlists and minimum OpenSearch internal action permissions.

If the disposable probe fails, inspect the sanitized artifact and amend the test on a new PR. **Never** point the import at staging or production, enable the script on an AOS host, upload actual customer coordinates, or bypass safety controls for a green check. The canonical `photon-compatibility.json` evidence flags and `ci/validate_photon_compatibility.py --require-runtime-evidence` remain blocked pending independent authenticated TLS/RBAC end-to-end proof and approval.

#### Photon request evidence → OpenSearch Security experiment contract (non-deploying)

The real disposable Photon 1.2.0/OpenSearch 3.8.0 test passed on <https://github.com/Janja-Programmers/aos/actions/runs/42788281411>. Its `photon-disposable-wire-evidence` artifact contains sanitized import/serve HTTP operations and status classes, not HTTP headers, query strings, coordinates, passwords or bodies. It used a temporary single-node OpenSearch instance with the Security plugin **disabled** on a Docker internal network. Accordingly, that run proves actual HTTP methods and index interactions, **not** authentication, authorization, encrypted transport or production compatibility.

`infra/maps/opensearch/photon-authz-evidence.json` pins the exact aggregate operation counts from the artifact, distinguishes *recorder-denied* requests from upstream OpenSearch authorization failures, and lists only **unapproved candidate internal permissions** for serving. The successful serving calls were `GET /_cluster/health` (3), `GET /photon/_mapping` (3), `POST /photon/_refresh` (1), `POST /photon/_search` (3), `POST /photon/_count` (1) and `GET /photon/_stats` (1). Recorder-side denied requests were `DELETE /photon`, `POST /_bulk` and an unclassified security-administration request. The import created a new disposable index through `HEAD/PUT /photon`, mappings and settings changes, bulk indexing and refresh; it did not exercise deletion of an existing index.

The candidate serving actions `cluster:monitor/health`, `indices:admin/mappings/get`, `indices:admin/refresh`, `indices:data/read/search` and `indices:monitor/stats` are OpenSearch **internal action names, not permissions yet granted**. Their sufficiency, exact index scope and possible extra transitive authorization checks require a new independent integration with OpenSearch Security enabled. In particular the real startup `POST /photon/_refresh` conflicts with PR #39's deliberately denied refresh in the synthetic gateway; do not conceal this failure by simulating a successful response or broadening query access without negative permission tests.

The next security experiment must be entirely ephemeral on a reviewed, explicitly opted-in GitHub-hosted runner: generate unique disposable CA/certificates and non-demo credentials, require upstream HTTPS CA and hostname verification, initialize OpenSearch Security with independently scoped query/import identities, and test actual Photon start/serve/metrics and disposable import using those identities. Run negative requests directly against OpenSearch Security for unauthenticated requests, write, index deletion, snapshot and Security-administration endpoints, and prove query and import identity separation. Capture only sanitized request *method, fixed route template, status class and authorization outcome*. Do not copy private certificates, credentials, raw logs, Docker data or customer information into GitHub artifacts. For destructive reimport, use a separate throwaway **inactive** index and verify the unrelated index survives.

Run `python3 ci/validate_photon_authz_evidence.py` and the CI `test_photon_authz_evidence.py` negative suite to ensure the observed contract and current restrictive roles remain unchanged. This increment only defines **reviewed evidence and security test requirements**; it does not start real services, create an authenticated gateway or declare any readiness gate passed. Existing query role remains search-only; importer remains disabled. `ci/validate_photon_compatibility.py --require-runtime-evidence`, `ci/validate_opensearch_plan.py --require-ready`, image promotion's branch-protection guard and all production deployment gates remain unchanged.

#### Disposable OpenSearch 3.8 Security-plugin + HTTPS authorization probe (opt-in CI)

`ci/run-opensearch-security-probe.sh` is a **manual, non-deploying GitHub-hosted CI experiment**, not a deployable gateway or production configuration. The ordinary PR and main CI checks run only its disposable offline certificate, role-boundary and safety tests; they **do not** start Security-enabled OpenSearch. After this PR is reviewed and merged, select GitHub Actions → **CI** → Run workflow → branch `main` → enable `run_disposable_opensearch_security_probe` (off by default). All runs continue to use the existing fail-closed Required Gate. The experiment is contained entirely within the ephemeral runner; never run it on an AOS staging or production host.

The runner reads the immutable OpenSearch 3.8.0 and Python 3.14.6 image digests from their existing reviewed inventory/Dockerfile, generates a **new two-day disposable CA** and a node certificate with `DNS:opensearch` SAN and both TLS server/client Extended Key Usages, and creates a distinct client-only administrator certificate. It generates two unrelated random Basic credentials and uses the Security plugin's own bcrypt hashing utility. CA signing keys are never mounted into a container, the **admin key is mounted solely in a temporary bootstrap helper** (not on the serving OpenSearch node), and no private keys/passwords or raw OpenSearch logs are committed or uploaded. The node runs with `DISABLE_INSTALL_DEMO_CONFIG=true`, Security **enabled**, REST/transport TLS configured and hostname verification required. The isolated Docker `--internal` bridge has no published host ports and no persistent data volumes. The script removes the container, network, and ephemeral secrets at exit.

The operator-side configuration generated in `ci/prepare_opensearch_security_probe.py` is **experiment-specific**. It deliberately does not modify `infra/maps/opensearch/security/roles.yml.template`, `roles_mapping.yml.template`, or any production inventory. A scope-limited synthetic importer can create the exact disposable `photon` index, index one fictional document and refresh it; a distinct query identity can exercise health, mapping, stats, search, count and **the observed startup refresh**. The probe tests that HTTPS certificate/hostname validation rejects untrusted identities, anonymous/wrong-password requests return 401, and serving/importer identities receive 403 for unauthorized deletion, writes, snapshots, security administration and cross-index operations. It intentionally grants **no index-deletion permission** to either test identity. If a candidate permission is insufficient on actual OpenSearch Security 3.8.0, the test fails closed; it does not auto-expand rights or fake a successful request.

After an explicit successful run, the only uploaded artifact is `opensearch-disposable-security-evidence`, containing `seed.json` and `verify.json`: fixed request route templates, role labels and status codes only. Failures must be investigated using sanitized evidence; do not enable demo certificates, weaken hostname validation, disable OpenSearch Security or bypass 403 assertions to obtain a green run. Actual Photon 1.2.0, its HTTP-to-HTTPS gateway, complete JSONL import behavior, rotation and multi-node networking are **not exercised in this particular authorization probe**. Those require the next separate isolated integration increment.

**Hard release boundary:** This probe does not approve any expanded production role, new credential, private gateway, production Maps server purchase or service startup. The existing `ci/validate_photon_compatibility.py --require-runtime-evidence`, `ci/validate_opensearch_plan.py --require-ready`, image-promotion branch-protection and production deployment gates remain unchanged until complete independently verified end-to-end evidence is reviewed.

#### Non-demo OpenSearch Security bootstrap diagnosis (fail-closed, no deployment)

The manual, disposable [OpenSearch Security-enabled CI run #42801955078](https://github.com/Janja-Programmers/aos/actions/runs/42801955078) **failed** during `securityadmin.sh` initialization, after its OpenSearch HTTPS endpoint became reachable. Its normal repository checks passed, but `infrastructure-validation` and `CI / Required Gate` failed. No query/import 200/401/403 assertions were executed and no `opensearch-disposable-security-evidence` artifact was produced. Because the prior script discarded the bootstrap tool's output, the exact OpenSearch failure remains **unknown**; do not infer an RBAC, certificate-DN or cluster-state root cause from that run.

To recover evidence safely, `ci/run-opensearch-security-probe.sh` now performs a local CA/hostname and administrator-client-certificate preflight, then captures the bootstrap tool output in a private, ephemeral `RUNNER_TEMP` file. `ci/classify_opensearch_bootstrap.py` reads at most 512 KiB from that file, emits **only a fixed failure category** (for example, admin-DN rejection, TLS verification, invalid configuration, private-key format, cluster-state readiness, connection failure or `undetermined_bootstrap_failure`) and never outputs the original certificate details, DNs, file contents, URLs or credentials. Raw bootstrap output is explicitly deleted after classification, and the entire temporary secrets directory is removed by the existing trap on all exits. The CI artifact upload still includes only the previously allowlisted sanitized role-test evidence, if generated successfully.

This is a diagnostic increment, **not a fix to the Security role policy** and not a reason to relax bootstrap TLS hostname validation, switch to demo configuration, add administrator credentials to the serving node, skip negative authorization assertions, or change production access controls. After reviewing/merging this PR, opt in on `main` using the existing `run_disposable_opensearch_security_probe` input. If it still fails, inspect the emitted `bootstrap_failure_category` in `infrastructure-validation` and address that specific cause in a separately reviewed PR. The experiment remains restricted to a GitHub-hosted disposable runner with no published ports, staging/prod host changes or production credentials. The production readiness gates remain false.

#### OpenSearch Security 3.8 bootstrap YAML completeness (disposable only)

The second manually enabled Security probe, [Actions run #42806935136](https://github.com/Janja-Programmers/aos/actions/runs/42806935136), **failed** at the `securityadmin.sh` bootstrap and reported the sanitized category `bootstrap_files_unavailable`. All 22 ordinary CI jobs passed; the infrastructure-validation job and Required Gate failed. The 200/401/403 authorization assertions were **not reached**. This category alone cannot identify an exact missing file or rule.

Independent source inspection of the upstream `opensearch-project/security` tag `3.8.0.0` (`src/main/java/org/opensearch/security/tools/SecurityAdmin.java`, `upload()`) established that directory-mode `securityadmin.sh -cd` requires `action_groups.yml` and `tenants.yml`, even when the roles do not use groups or Dashboard tenancy. The previous disposable generator did **not** create them, which is a concrete defect consistent with the diagnostic. `nodes_dn.yml` uses explicit empty-if-missing semantics in that source. The upstream `config/action_groups.yml` example contains only the versioned `_meta` block.

`ci/prepare_opensearch_security_probe.py` now creates both missing files as **empty version-2 configuration categories**, with no demo users, tenants, extra action groups or new privileges. Offline regression tests require every mandatory SecurityAdmin YAML file, validate its exact `_meta.type`, and assert that the two new files contain no resources. The ephemeral CI runner also checks that the Security bootstrap helper can read every required mounted configuration and certificate file *before* invoking `securityadmin.sh`; failure does not disclose raw file paths, secrets or certificate data.

This changes **only** the non-deploying disposable test configuration. Existing OpenSearch production RBAC templates, pinned images, query/import roles, authentication checks, TLS hostname validation, release gates, staging and production infrastructure stay unchanged. After PR review, full green CI and merge, repeat the existing `run_disposable_opensearch_security_probe` manual checkbox on `main`. Inspect the new sanitized result before concluding Security-enabled authorization or end-to-end Photon gateway compatibility has passed. Other bootstrap causes may still remain.

#### SecurityAdmin 3.8 additional required nodesdn file (disposable probe)

The next manually opted-in [OpenSearch Security run #42815708245](https://github.com/Janja-Programmers/aos/actions/runs/42815708245), using merged PR #44, **still failed** during `securityadmin.sh -cd` with `bootstrap_failure_category=bootstrap_files_unavailable`. The preflight added by PR #44 passed (six configuration YAML files and certificate files were readable), but no Security role verification occurred and no Security evidence artifact was produced.

A follow-up inspection of the exact upstream `opensearch-project/security` **3.8.0.0** sources found a remaining defect in the disposable config: `SecurityAdmin.upload()` calls `uploadFile(..., "nodesdn", ..., true)`, but `uploadFile()` **unconditionally calls `ConfigHelper.fromYamlFile()` before** the empty-if-missing fallback can run. `ConfigHelper.fromYamlFile()` opens a `FileReader`. Thus the absence of `nodes_dn.yml` can fail directory bootstrap even though the later reader has an empty-value fallback. The PR #44 generator still omitted this file; its preflight did not check it. The exact contents of the failed bootstrap transcript were intentionally not retained, so this remains a strong source-derived explanation rather than a proven unique runtime cause.

`ci/prepare_opensearch_security_probe.py` now generates an **empty version-2** `nodes_dn.yml` with only `_meta.type: nodesdn`, without any additional trust DNs, users, permissions or roles. The disposable OpenSearch server's node certificate DN stays explicitly constrained in its `opensearch.yml`; no production node or RBAC configuration changes. `ci/run-opensearch-security-probe.sh` preflights the seventh required YAML inside the bootstrap helper. Existing offline tests enforce the typed file, empty resource mapping, and isolation from the serving node. No raw bootstrap output or certificate material is logged or uploaded.

After independent code review, green PR CI and merge, manually repeat Actions → CI → `main` → select `run_disposable_opensearch_security_probe`. Only a successful Security-enabled test producing authenticated 200 and denied 401/403 outcomes can establish the next security milestone. Production readiness, the final Photon gateway and three-node OpenSearch cluster remain blocked.

#### Security-enabled probe: bootstrap recovered, synthetic importer status unresolved

The manually triggered [GitHub Actions Security run #42819064896](https://github.com/Janja-Programmers/aos/actions/runs/42819064896) used merged PR #45 and successfully completed non-demo `securityadmin.sh` initialization for the **first time**. The probe subsequently stopped during the restricted synthetic **import seed** phase with `OpenSearch Security probe BLOCKED (RuntimeError)`. No `seed.json` or `verify.json` artifact was uploaded, and the query identity's 200/401/403 tests were not reached. The failure proves **neither** an insufficient importer role **nor** a successful permission grant: the prior client suppressed the failing operation, response status and any bulk-item error classification.

`ci/opensearch_security_probe_client.py` now reports a **fixed, narrowly allowlisted diagnostic** on failed assertions, such as `security_probe_failure={"stage":"seed","check":"import_index_create","actor":"importer","method":"PUT","route":"/photon","expected_http":200,"actual_http":403}` (illustrative only, **not** a claimed result from run #42819064896). The report uses only the fixed operation names and method/path templates already embedded in the synthetic probe, not the service response, request body, arbitrary path/query, credentials, CA material or stack traces. Bulk's HTTP 200 with per-document errors and an invisible indexed record are reported as separate fixed failure classes. Unexpected exceptions remain type-only, and failed probe runs still delete incomplete JSON files rather than uploading potentially partial or unreviewed evidence.

The associated offline tests verify exact status diagnostics, independent index-create/bulk/refresh failures, redaction of hostile strings and request parameters, and that no accidental bulk response content or password enters logs. This change **does not** modify the synthetic query/import roles, scope, OpenSearch Security setup, TLS validation, protected release/deployment gates, production inventory, or any AOS staging/production host. After independent PR review/merge and green CI, rerun the same manually enabled Security probe on `main`; use the sanitized `check`, `method`, `route`, `actual_http` values to identify a missing permission or test-contract defect, then address that exact cause in a separate review. Do not grant broad cluster/index permissions or simulate successful responses to make the test green.

#### Disposable OpenSearch Security importer refresh shard-action probe

[Manual run #42826455534](https://github.com/Janja-Programmers/aos/actions/runs/42826455534), after merged PR #46, established that non-demo Security bootstrap, synthetic importer index creation and bulk indexing succeed. It failed closed during the synthetic importer's `POST /photon/_refresh` with a real **HTTP 403**. The sanitized diagnostic was `{"actor":"importer","check":"import_refresh","method":"POST","route":"/photon/_refresh","expected_http":200,"actual_http":403,"stage":"seed"}`. Normal CI completed 22 jobs successfully; infrastructure validation and Required Gate failed. No serving identity or prohibited-operation assertions were reached.

The disposable importer had the top-level `indices:admin/refresh` permission. Inspection of exact upstream **OpenSearch 3.8.0** `RefreshAction.NAME` and `TransportShardRefreshAction.NAME` confirms that the broadcast refresh invokes a distinct shard action `indices:admin/refresh[s]`. OpenSearch Security's upstream integration tests use a `indices:admin/refresh*` pattern for refresh-related authorization; this candidate instead grants only **the exact shard action** to the experimental importer on the single disposable `photon` index. No wildcard and no production-role changes are permitted. The query identity remains unchanged so its own startup refresh capability must still be independently established; the real Photon path through an authenticated gateway is also untested.

After PR review, successful full CI and merge, explicitly rerun GitHub Actions → CI → `main` → `run_disposable_opensearch_security_probe` (off by default). Review sanitized seed and verify evidence. A new 403, bulk-item error or TLS/authentication denial is a **hard failure** requiring separate source/runtime investigation; do not widen to `indices_all`, `cluster_all`, a wildcard refresh grant, or an admin identity to achieve a green test. Production readiness remains blocked.

#### Disposable reader shard-refresh authorization follow-up (Security-enabled)

[Manual Security run #42832016713](https://github.com/Janja-Programmers/aos/actions/runs/42832016713) used merged PR #47 and passed the non-demo OpenSearch Security bootstrap and the **synthetic import phase**, including index creation, bulk indexing and the previously denied importer `POST /photon/_refresh`. The importer used exact `indices:admin/refresh` and `indices:admin/refresh[s]` actions on the ephemeral `photon` index. The subsequent reader verification reached `POST /photon/_refresh` and returned **403**, so the overall experiment failed and later unauthorized-operation assertions did not execute. The sanitized failure was `{"actor":"reader","actual_http":403,"check":"serving_operation","expected_http":200,"method":"POST","route":"/photon/_refresh","stage":"verify"}`. No production authorization or gateway conclusions follow from this run.

The exact OpenSearch 3.8.0 `TransportShardRefreshAction.NAME` is `indices:admin/refresh[s]`, distinct from `RefreshAction.NAME` (`indices:admin/refresh`). The disposable reader role already had the top-level refresh permission, but not the shard action. The next test-only experiment adds **only** that exact shard action to the *disposable* reader's permissions on the single ephemeral `photon` index. Tests require the two exact refresh actions, reject a wildcard and reject all index-write permissions for the reader. The previously tested importer role is retained unchanged.

**Important security boundary:** An index refresh is a mutating index-administration operation, even when invoked by a serving-only Photon process at startup. This disposable permission is a candidate, not approval of production `aos_photon_query`: the production role remains search-only and its compatibility gate remains false. The intended production path must independently demonstrate authenticated OpenSearch 3.8.0 least privilege and an isolated gateway; consider alternative designs for startup refresh before authorizing any real query-side administrative action. Neither an untrusted HTTP proxy nor a synthetic 200 response can substitute for that proof.

After PR review, complete green CI and merge, manually rerun GitHub Actions → CI → `main` → enable only `run_disposable_opensearch_security_probe`. Require successful real reader operations and exact Security-plugin 401/403 denials for unauthorized writes, index deletion, snapshot administration and unrelated indexes. Keep production release, provisioning, RBAC expansion and service-start gates blocked.

#### Real Photon 1.2.0 → private authenticated gateway → OpenSearch 3.8.0 (manual CI-only)

The earlier [Security-enabled experiment #42835647917](https://github.com/Janja-Programmers/aos/actions/runs/42835647917) **passed** real OpenSearch 3.8.0 Security-plugin CA/hostname verification, separated synthetic importer and reader identities, six approved read/refresh operations, missing/invalid credential 401 responses and nine explicit 403 denials. Its [sanitized Security evidence](https://github.com/Janja-Programmers/aos/actions/runs/42835647917) did **not** run the real Photon binary or a gateway. The original [Photon wire experiment #42788281411](https://github.com/Janja-Programmers/aos/actions/runs/42788281411) ran Photon 1.2.0 through HTTP but had OpenSearch Security disabled. Combining those tests is the next boundary.

**Manual, isolated integration experiment:** `ci/run-photon-authenticated-gateway-probe.sh` and `ci/photon_authenticated_gateway_probe.py` combine the existing pinned, checksum-verified Photon image, existing immutable OpenSearch 3.8.0 and Python images, and the same **non-demo, generated test-only CA and scoped Security roles**. GitHub Actions → **CI** → Run workflow → branch `main` → enable only `run_disposable_photon_authenticated_gateway_probe` (defaults **false**) once the PR has passed CI, been reviewed and merged. The run is entirely on the disposable GitHub-hosted worker and **never** accesses `aos-staging`, `aos-maps-prod`, SSH, production credentials or persistent volumes. It uses two new Docker `--internal` networks with **no published host ports**: Photon and the client are on the front network; OpenSearch and the one-time administrator bootstrap helper are on the back network; **only the temporary gateway attaches to both**. Docker network and container cleanup runs even when the experiment fails. The gateway adds its own importer/reader Basic credential upstream over CA+hostname-verified HTTPS; Photon never holds credentials and cannot resolve the OpenSearch hostname from its front network.

**Real operations:** the importer gateway is started using only `aos-probe-importer`; actual Photon 1.2.0 imports two wholly fictional JSONL place records to the new disposable `photon` index. That gateway is **stopped and removed** before a new serving gateway starts with only `aos-probe-reader`. Real Photon startup, `/api`, `/reverse`, `/structured`, `/metrics` and the observed OpenSearch search, mapping, cluster health, stats, count and startup refresh paths are exercised. Serving-side write, bulk, delete and Security-administration attempts are blocked before forwarding. The prior Security-plugin test client independently re-verifies actual upstream HTTPS, positive reader actions, anonymous/invalid-credential 401 and wrong-identity/forbidden-operation 403 responses, including index deletion and unrelated index access.

**Limits and evidence:** the disposable gateway uses a fixed method/route allowlist, bounds request/response sizes, rejects client credentials and path confusion, injects no client headers, verifies its upstream certificate and suppresses all full URLs, queries, search terms, coordinates, raw response bodies, TLS details and passwords in its log. The only artifact is `photon-authenticated-gateway-evidence`, containing sanitized `import.jsonl`, `serve.jsonl`, `authorization.json` and `summary.json` when the run succeeds. Failed imports may produce incomplete sanitized gateway evidence only. If a real Photon request uses an unobserved query string, media type, route or OpenSearch Security action, the test fails **closed**; review the fixed route/method/status classes before changing allowlists or privileges. The experimental gateway is **not a production-hardened service**, reverse proxy, deployment image, mTLS setup or high-availability architecture.

**First integrated runtime outcome (10 November 2026):** manually opted-in [Actions run #42873877953](https://github.com/Janja-Programmers/aos/actions/runs/42873877953) failed closed. The real Photon importer exited zero, yet sanitized gateway traffic recorded only successful cluster health and one 4xx `HEAD /photon`; there was **no observed index creation, bulk indexing, or refresh**. The subsequent serving process reached cluster health and failed mapping retrieval with a 4xx, without becoming ready. These 4xx *classes* do not distinguish absent index, insufficient authorization, or another OpenSearch response. Ordinary CI checks passed; infrastructure validation and Required Gate correctly failed. No production role modification is justified by this evidence.

**Next diagnostic contract (disposable only):** the gateway records the exact integer HTTP status **only for source-approved, forwarded method/path pairs**. `ci/photon_authenticated_import_evidence.py` rejects any missing index-existence check, an initial `HEAD /photon` result other than 404, or missing successful index creation, bulk import, and refresh before serving. Once this trace passes, the already existing CA/hostname-verified OpenSearch Security reader verification runs *before* serving, including index mapping, a non-empty fixture document count, and established 401/403 denials. The pipeline never synthesizes a successful response or broadens Security roles. Tests cover transcript schema, fixed statuses, missing mutations, redaction, and gate ordering. Rerun only after independent review and merge, using the sole `run_disposable_photon_authenticated_gateway_probe` checkbox. A further failure remains fail-closed and must be diagnosed using only sanitized evidence.

**Importer index-existence denial isolated to the next experiment (10 November 2026):** after the PR #50 import-evidence gate was merged, manually enabled [Actions run #42885893942](https://github.com/Janja-Programmers/aos/actions/runs/42885893942) reported exact importer `HEAD /photon` **HTTP 403** through the gateway, while `GET /_cluster/health` returned 200. The importer returned process exit zero but performed no index creation or indexing. The new import trace gate rejected this as `unexpected_initial_index_status`; the Reader/serve phase was not attempted. **22 ordinary jobs passed; infrastructure-validation and CI / Required Gate failed closed.** The disposable importer role already includes `indices:admin/exists`, so this result alone does not establish a missing OpenSearch action or justify expanding roles.

**Direct-vs-gateway diagnostic (disposable only):** the next reviewed, manually opted-in CI experiment performs exactly one `HEAD /photon` request **directly against OpenSearch** from the isolated back network, using the same disposable `aos-probe-importer` identity and the existing Python client with required private-CA and hostname verification. It makes no writes. The client emits an allowlisted JSON document `direct-index-exists.json` with only fixed actor/method/route, exact HTTP status and TLS verification label; its password, upstream body, raw URI, certificate and logs are never published. Photon then runs the original gateway import path, and `ci/photon_authenticated_import_evidence.py` compares the **exact direct and gateway HEAD statuses** before enforcing the existing expected 404, required index creation, bulk and refresh. A direct 403 matching gateway 403 indicates the upstream Security/index-exists boundary is the next investigation target; a mismatch indicates gateway/transport behavior. Both outcomes **fail closed**, without any role addition or a synthesized 404. Independent review/merge and the existing single `run_disposable_photon_authenticated_gateway_probe` manual checkbox are required before runtime execution.

**Observed gateway-versus-direct denial (10 November 2026):** after PR #51 was merged, [manual run #42892585281](https://github.com/Janja-Programmers/aos/actions/runs/42892585281) proved that both the direct CA+hostname-verified importer identity and the gateway-forwarded importer identity receive **HTTP 403** on an absent `photon` index. The gateway still forwarded `GET /_cluster/health` successfully with HTTP 200. No real index import or serving was completed. Ordinary CI checks passed while infrastructure-validation and the required gate failed closed. The result rules out the temporary gateway as the unique cause of that 403, but does **not** prove which internal authorization decision is missing. In particular, `indices:admin/exists` is already listed for the disposable importer role; production RBAC must not be broadened from this evidence.

**Next isolated index-existence diagnostic (opt-in, no Photon):** extend the *existing* `run_disposable_opensearch_security_probe` experiment—not the real Photon gateway experiment. On a new, private, Security-enabled OpenSearch 3.8.0 Docker node, the existing importer identity first calls `GET /_plugins/_security/authinfo`. Its potentially sensitive body is limited to 16 KiB, inspected for only the expected importer principal and role membership, and reduced to fixed true/false results; all other identity/host/role data is discarded. If the expected role is not effective or an unrelated reader/admin role appears, the test aborts **before writing any index**. It then calls `HEAD /photon` on the nonexistent index, performs only the *already-existing synthetic seed's* scoped `PUT /photon`, and calls `HEAD /photon` once after creation. Existing synthetic bulk/refresh and comprehensive reader/TLS/401/403 negative tests still run. Sanitized `seed.json` includes only the fixed role-validation result and exact pre-/post-create HEAD status (plus its existing approved operation events). The validator fails closed after artifact creation if the initial result is not 404 or the created-index result is not 200; no 403 is converted into success.

**Invocation:** after independent PR review, full CI and merge, Actions → CI → Run workflow → branch `main` → enable **only** `run_disposable_opensearch_security_probe` (off by default). This independent test's `photon` index exists exclusively on its own throwaway OpenSearch node, never on the authenticated gateway experiment's node or an AOS server. Do not rerun the real Photon importer with a changed role or pre-created index. The current production import, serving, gateway and readiness gates remain blocked until a separately reviewed correction is supported by the new evidence.

**Actual pre-/post-creation Security outcome (11 November 2026):** after PR #52 merged, [manually opted-in standalone Security run #42973613538](https://github.com/Janja-Programmers/aos/actions/runs/42973613538) verified the expected importer principal/role, returned HTTP **403** for `HEAD /photon` on both the absent index and after an independently successful `PUT /photon` (200), and still completed synthetic bulk/refresh (200), TLS, reader and negative authorization checks. This proves the denial is not caused solely by index nonexistence, missing importer role mapping, or the temporary Photon gateway. The intentionally fail-closed `infrastructure-validation` job rejected the run. The role already includes `indices:admin/exists`, but the *actual* Security transport action denied by OpenSearch has not been observed; adding grants is not justified yet.

**Next scoped transport-action diagnostic (disposable only):** the *existing standalone* `run_disposable_opensearch_security_probe` opt-in now generates an isolated `audit.yml` (Security transport `MISSING_PRIVILEGES` events only, no REST audit, no request bodies, index resolution or compliance) and enables the OpenSearch Security `debug` audit sink **only** for this runner, never for the real Photon/gateway experiment. The importer runs its unchanged identity/role verification and two before/after `HEAD /photon` checks around the existing synthetic seed. The runner captures ephemeral node audit logs **privately** before the independent reader/401/403 tests and runs a strict local sanitizer over those logs and the six fixed seed events. No untrusted raw audit fields, hostnames, addresses, users, headers, request bodies, credentials or paths are copied into an artifact or printed. Only a source-reviewed transport privilege action (`indices:admin/exists`, `indices:admin/get` and their exact shard variants), bounded count, existing two HTTP statuses and mapping verification can enter `index-exists-audit.json`. Missing/unrecognized/incomplete audit events **fail closed** with fixed categories; they do not authorize broadening roles, downgrading TLS, or turning a 403 into a successful 404. Raw logs and generated credentials are destroyed by the existing cleanup trap.

**Manual checkpoint:** after review, all ordinary PR CI checks and merge, GitHub Actions → CI → Run workflow → `main` → enable **only** `run_disposable_opensearch_security_probe`, leaving the real Photon gateway and other opt-ins disabled. Inspect `opensearch-disposable-security-evidence` (`seed.json`, `verify.json`, and when classification succeeds `index-exists-audit.json`). An audit action discrepancy must be reviewed with independent isolation/negative tests before even a *disposable* RBAC change is proposed. No additional production-ready flags or credentials change in this increment.

**Startup prerequisite failure after PR #53 (11 November 2026):** [manually opted-in run #42977884384](https://github.com/Janja-Programmers/aos/actions/runs/42977884384) executed the correct standalone Security probe but failed `disposable TLS endpoint failed` **before** securityadmin bootstrap, identity/role checks, the two index-exists requests or private audit classification. Its 22 ordinary jobs passed; infrastructure-validation and Required Gate failed closed. The earlier Security import/index-exists 403 result from PR #52 remains valid, but the new audit action is still unknown. Neither audit settings nor resource exhaustion can be assigned as the cause without an isolated startup comparison; the prior runner suppressed TLS probe diagnostics and produced no Security evidence artifact.

**Startup A/B diagnostic, PR #54 (standalone only):** when the manually opted-in `run_disposable_opensearch_security_probe` executes, the generator retains the **exact** existing node configuration as `opensearch-baseline.yml` before appending the two source-reviewed audit sink/thread-pool settings to its separate audit-enabled `opensearch.yml`. Using the **same** private Docker network, immutable image, CA/hostname-verified TLS client, CPU and memory limits, and ephemeral generated node certificate, the runner first starts the baseline OpenSearch node without audit settings, records sanitized container/TLS evidence, **removes the entire baseline container and storage**, and only then starts the audit-enabled variant. Both must reach verified TLS readiness; otherwise bootstrap and all authorization/Photon tests remain blocked. Neither startup phase enables Security demo configuration, exposes ports, publishes images or contacts AOS hosts.

For each phase, `startup-baseline.json` / `startup-audit.json` are written **before** the failure gate, using a private bounded Docker State JSON and bounded tail of node logs. Only a fixed variant, verified-TLS boolean, running/exit-code/OOM state, and a source-reviewed error category can enter the uploaded Security artifact. Docker State.Error, raw node logs, private host details, exception text, passwords, certificates and paths stay under the disposable runner temp directory and are deleted on cleanup. An unrecognized/missing/oversized diagnostic fails closed without logging the raw value. A healthy A/B pair then continues the existing Security bootstrap, importer synthetic seed, missing-privilege audit classification and reader/TLS/401/403 checks **unchanged**, and still rejects both index-exists 403 statuses.

**Operator checkpoint:** review full PR CI and merge before running **only** `run_disposable_opensearch_security_probe` on `main`. Read the sanitized startup files to determine whether the base node or only the audit-enabled node failed. If both start, inspect the original `seed.json` and `index-exists-audit.json`; a failure remains diagnostic evidence, not a license to expand RBAC. Do not re-run the real Photon/gateway experiment or change production readiness gates.

**PR #54 runtime outcome (11 November 2026):** [manually invoked standalone Security run #42982415510](https://github.com/Janja-Programmers/aos/actions/runs/42982415510) completed its isolated pre-audit baseline OpenSearch startup with verified CA/hostname TLS, but the same node with **both** audit settings (`plugins.security.audit.type: debug` and `plugins.security.audit.threadpool.size: 0`) remained running with no verified TLS and a sanitized `audit_initialization_failure` category. Neither node was OOM killed. The failure occurred before Security bootstrap and importer authorization probes. All 22 ordinary CI jobs passed; infrastructure-validation and the Required Gate correctly failed closed. The two audit settings have **not** been individually isolated, and the raw exception remains deliberately private.

**PR #55 four-way isolated startup matrix (opt-in, no Photon):** within the existing manually opted-in `run_disposable_opensearch_security_probe` only, start four fresh, non-demo OpenSearch 3.8.0 containers **sequentially** using the same immutable image, generated CA/certificates, host-verified TLS client, private network, and CPU/memory limits: (1) `baseline` with neither added setting, (2) `debug-only` with only `plugins.security.audit.type: debug`, (3) `pool-only` with only `plugins.security.audit.threadpool.size: 0`, and (4) `audit` with both. Each control's complete disposable container and writable layer is removed **before** the next variant starts. No two nodes are concurrent. The final combined-audit node is retained only for the existing Security bootstrap if **every** variant reached verified TLS.

The four files `startup-baseline.json`, `startup-debug-only.json`, `startup-pool-only.json`, and `startup-audit.json` contain exclusively allowlisted startup status data: fixed variant, TLS readiness, container running/exit code/OOM, and a fixed failure category derived from private bounded Docker state/logs. All four comparisons are collected even if an earlier experimental variant fails. The matrix then **fails closed before bootstrap** if any variant lacks verified TLS. The same private runner cleanup destroys logs, generated secrets, temporary files, network, and containers; there is no user-facing raw startup exception. If all four pass, the original scoped synthetic importer checks and denied transport-action audit proceed unchanged and remain subject to their original 403 gates.

**Manual checkpoint:** independently review PR #55 and wait for all ordinary PR CI checks before merge. On reviewed `main`, invoke Actions → CI with **only** `run_disposable_opensearch_security_probe` enabled; keep the real authenticated Photon gateway and other opt-ins disabled. Inspect all four sanitized startup files to attribute the startup regression to one setting or their interaction. Do not change production permissions, transport TLS, published ports, or readiness flags based on this diagnostic alone.

**Hard production boundary:** this experiment **does not** change production `aos_photon_query` (still search-only) or importer roles, issue production certificates, configure a real gateway, enable remote access, buy more servers or mark `photon-compatibility.json` evidence flags true. In particular Photon startup really performs a mutating `POST /photon/_refresh`, and the required shard sub-action is only approved for disposable identities. Do not grant that action to the production serving identity until the trusted gateway design, startup refresh ownership, least-privilege policy and real HA deployment have separate reviewed proofs. All GitHub plan/branch-protection-dependent image promotion and production readiness checks remain blocked.

Nominatim is not a second primary geocoder. It may be enabled as an operator-controlled fallback and/or maintained as an import/update dependency. It is disabled as runtime fallback by default.

#### Routing

The existing authenticated route boundary is retained because it is already part of Maps. Valhalla is the preferred open-source engine and is required for a production-ready Maps deployment. The `maps-routing` Compose profile exists only to keep the private routing runtime operationally separable from unrelated services; production configuration validation requires `maps_routing_enabled=1` and a safe private `valhalla_base_url`. Routing storage is never queried directly by future Sellers/Ads/Search code. A temporary routing outage must fail only the route operation with the stable dependency error while basemap/geocoding continue to work.

Global routing is built from the same checksum-pinned single OSM planet snapshot used by the Maps data release. `build-valhalla.sh` writes an immutable `maps/valhalla/releases/<MAP_DATA_VERSION>` graph release and never builds inside the serving container. `verify-valhalla.sh` verifies the indexed tile extract, admin/timezone databases and release checksums. `activate-valhalla.sh` atomically changes `maps/valhalla/current`, so rollback is a pointer switch plus a serving-container recreate. The serving container mounts only `current` read-only with all build flags disabled. `smoke-valhalla-global.py` validates representative routes across Africa, Europe, Asia, North America, South America and Oceania and exercises `auto`, `pedestrian` and `bicycle` costing.

#### Dynamic AOS geospatial data

Current dynamic data is the explicit seller location already stored on `AOS Seller`: `latitude`, `longitude`, `has_location`, normalized display/locality/region/country metadata, location text, timestamp and optimistic `location_version`. Composite indexes used for viewport/nearby lookup are installed by the current idempotent `aos.services.sellers.schema` schema invariant. No Maps-owned PostGIS database is justified today.

`AOS Location`/Localization country reference data is not Maps-owned and is not duplicated.

The repository Maps origin intentionally serves only the immutable `basemap/*` prefix through unsigned GET/HEAD/range requests. Provision that read-only bucket policy explicitly with `publish-basemap.py --policy-only` using short-lived/operator policy credentials. For MinIO, provision or rotate the dedicated publisher identity separately with `provision-basemap-publisher.sh`; it grants bucket listing/location plus multipart/PutObject permissions only for `aos-maps/basemap/*`, with no delete or bucket-policy authority. Normal PMTiles publication then uses the restricted Maps publisher credentials and does not mutate bucket policy. For non-MinIO production object storage/CDNs, use the equivalent origin-access/read and scoped writer policies instead of granting the application runtime administrative storage permissions.

Photon provider adaptation reduces browser BCP-47 tags such as `en-GB` to the primary code (`en`) and only forwards languages listed in the private `photon_supported_languages` site setting. Unsupported preferences are omitted so Photon uses its configured default instead of rejecting a geocoding request. Keep `photon_supported_languages` aligned with the languages imported into the active Photon index. The safe default is `en`.

### Dependencies and ownership boundaries

Authentication supplies the canonical Frappe/AOS session boundary. Guest access is intentional only for global autocomplete/search/reverse geocoding; route endpoints require a session. Maps introduces no token/session system.

Localization owns countries/languages/marketplace locale data. Maps accepts language/country bias but never turns preferred country into map bounds.

Accounts owns public account identity (`ACC-*`) and profile data. Device GPS is never silently written to Accounts. Social owns relationship/block/visibility/capability state; Maps must consume those capabilities for future user-owned layers rather than rebuilding them. Catalog remains the owner of catalog/category data.

Sellers owns Seller-location persistence, owner/public location reads and Seller discovery. Maps owns reusable coordinate validation, geocoding/search, basemap rendering and routing primitives; Seller consumes those canonical Maps capabilities instead of duplicating them. Route destination resolution may read the Seller-owned public routing contract but does not take ownership of Seller lifecycle or persistence.

### Provider-neutral place result

A place result uses only normalized AOS fields. `place_id` is `osm:<node|way|relation>:<id>` when a durable OpenStreetMap identity is available; AOS does not expose a Photon document id or Nominatim `place_id` as a stable identity. Results can contain:

- `place_id`, `osm_type`, `osm_id`
- `name`, `display_address`
- `latitude`, `longitude`
- normalized `category`, `type`, `address_type`
- `locality`, `region`, `postcode`, `country`, `country_code`
- `bounding_box` and `importance` when supported
- reverse results may additionally contain normalized road/house-number fields

Clients must treat nullable address components as optional. AOS never stores raw provider payloads merely to preserve search results.

### Public API

All API endpoints use the standard AOS response envelope and stable Maps error mapping. Unknown fields are rejected. GET endpoints do not accept JSON request-body contracts; query arguments are used. Provider failures are converted to AOS dependency errors without raw exception bodies, infrastructure hostnames, file paths or credentials.

#### `GET /api/method/aos.api.v1.maps.autocomplete_places`

Guest allowed. Query: required `q` (2-160 normalized characters), optional `limit` (1-8), `country_code`, `language`, and paired `latitude`/`longitude` for ranking bias. The bias does not create a geographic boundary. IP limit: 180/minute. Successful normalized lists are cached for 60 seconds via privacy-safe hashed keys. Clients should debounce search-as-you-type and cancel stale requests; retries should be limited to transient 5xx/network failures with jitter.

#### `GET /api/method/aos.api.v1.maps.search_places`

Guest allowed. Query: required `q` (2-160), optional `limit` (1-20), `country_code`, `language`. IP limit: 90/minute. Successful normalized lists are cached for 180 seconds. Empty search is a successful empty result, not a provider leak/error.

#### `GET /api/method/aos.api.v1.maps.reverse_geocode`

Guest allowed. Query: required `latitude`, `longitude`, optional `language`. Coordinates are globally validated. IP limit: 120/minute. Successful normalized result is cached for 3600 seconds using a hashed key. A provider timeout/unavailability produces the stable Maps dependency response; the already-rendered map remains independently usable.

#### `POST /api/method/aos.api.v1.maps.calculate_route`

Session required. JSON/form arguments: `locations` (2-10 objects with canonical `latitude`/`longitude`) optional `costing` (`auto`, `pedestrian`, `bicycle`), `units`, `language`. User limit: 60/minute; IP limit: 240/minute. Route responses are cached for 120 seconds. Seller and Chat references must be resolved by their owning domains before routing.

Routing is coordinate-only. Consumers resolve private Seller/Chat references under their own authorization policy and send validated coordinates to `calculate_route`. Refreshing a route means another calculation with updated origin and/or destination points; no second routing endpoint exists.

Seller-facing API wrappers remain Seller-owned and are not redefined in this Maps pass.

### Validation, bounding and abuse resistance

Autocomplete/search limits are clamped to safe maxima; queries are length-bounded and control/script-scheme input is rejected. Coordinates must be finite and inside WGS84 ranges. Route bodies are limited to 64 KiB and at most 10 locations. Viewport queries are globally valid but bounded to at most 30 degrees per dimension (2 degrees at high zoom); antimeridian crossing is handled explicitly rather than interpreted as an invalid longitude range.

Guest geocoding uses per-IP shared rate limiting. Authenticated route operations use both per-user and per-IP shared limits. There is no Maps-specific rate-limit implementation. Clients cannot supply upstream URLs/hosts.

### Caching

Versioned PMTiles receive one-year immutable object/CDN caching. `current.json` receives short revalidation caching so a new version can be switched atomically. Application search/reverse/route caches have short bounded TTLs and SHA-256-derived keys. Precise coordinate values and search strings are not emitted in cache-key/log text. Private/owner-sensitive seller data is not placed in shared geocoder caches.

### Timeouts, retries and failure handling

Photon client connect/read timeouts are bounded (2s connect, 6s read by default) and only idempotent GETs get a small retry budget for connection failures/502/503/504 with backoff. Nominatim fallback and Valhalla have bounded timeouts. The design avoids a stateful per-process circuit breaker because application replicas are stateless; upstream health-based load balancing, strict local timeout/retry budgets, and service readiness isolate failures without creating retry storms.

Stable failure classes cover validation, authorization/not-found/conflict and dependency/unavailable failures. Raw Photon/OpenSearch/Valhalla/Nominatim errors are sanitized. A tile/CDN failure does not crash unrelated application pages; a geocoder failure does not invalidate an already-loaded map; routing failure does not disable search.

### Photon/OpenSearch production topology

Production should run multiple Photon replicas behind a private health-checked load balancer and an external OpenSearch 3.8.0 cluster with at least three data-capable nodes across failure domains. OpenSearch upgrades are deliberate reviewed changes rather than floating tags. OpenSearch is intentionally not embedded in each Photon container and is not exposed to clients/public networks.

OpenSearch capacity must be sized from the actual imported planet index plus recovery headroom. Photon upstream guidance indicates a planet database on the order of ~95 GB in 2026 and recommends substantial memory for heavy load; production planning should provision materially more disk than the live index for merges, watermarks, snapshots and blue/green recovery. JVM heap should normally remain at or below roughly half node memory (and within OpenSearch/JVM compressed-oops guidance), swap should be disabled/controlled, disk watermarks monitored, replica count >=1, snapshots tested, and shard count derived from measured index size/query load rather than a hard-coded repository value.

`PHOTON_OPENSEARCH_TRANSPORT_ADDRESSES` accepts multiple private OpenSearch endpoints. Do not expose OpenSearch 9200 publicly. Use TLS/auth whenever cluster traffic leaves an isolated trusted network. Health, JVM pressure, disk watermarks, shard health, indexing lag and snapshot failures are operational alerts.

### Photon data lifecycle

A planet import/rebuild is a background/operations job, never an API request and never part of `bench migrate`. `infra/maps/scripts/import-photon.sh` requires an explicit destructive-target confirmation and supports either a verified prepared Photon dump or a maintained Nominatim source database. The import job network is explicit via `PHOTON_IMPORT_DOCKER_NETWORK` (default `host` for externally managed OpenSearch); staging may point it at the private AOS Docker network. `PHOTON_IMPORT_COUNTRY_CODES` and `PHOTON_IMPORT_LANGUAGES` allow bounded sampled imports without changing the runtime API contract.

For production reindexing, build into an inactive OpenSearch cluster/index set, validate global queries/reverse geocoding and index health, then switch the private Photon/OpenSearch target/load-balancer/alias atomically. Keep the previous healthy generation through the rollback window. Routine updates should be automated from the chosen OSM/Nominatim update pipeline or periodic verified full rebuilds; operators must record OSM data timestamp/update lag. Multiple replicas must never independently initiate the same import; the import job is an externally serialized operations task.

Staging may deliberately use fewer OpenSearch nodes/resources, but that must never be described as highly available production topology.

### Basemap data lifecycle and capacity

1. Select a dated OSM planet PBF URL and SHA-256 in `infra/maps/manifest.env`.
2. Run `download-planet.sh`; a checksum mismatch aborts.
3. Run `build-world-pmtiles.sh` on a dedicated high-memory/high-disk worker, not an API host under request load.
4. Validate PMTiles and resulting SHA.
5. Run `publish-basemap.py`; it uploads `basemap/<MAP_DATA_VERSION>/<filename>` first and `basemap/current.json` last.
6. Run `verify-basemap-origin.py`; it validates HTTP range/CORS plus the PMTiles v3 header, non-empty MVT tile data, archive size, and global geographic bounds. Then verify representative global tiles before changing client style/config. Smoke/test PMTiles artifacts must never be left behind `current.json`.
7. Roll back by repointing `current.json`/client manifest to the prior version. Clean old versions only after the rollback retention policy expires.

World builds require dedicated capacity. Planetiler upstream examples place world PMTiles and temporary build working sets in the many-tens-of-GB range; provision significant additional SSD scratch/headroom instead of sizing only to final artifact size. Build CPU/RAM/disk are isolated from serving containers.

### Valhalla routing data lifecycle

1. Use the same dated, SHA-256-pinned single planet PBF identified by `MAP_DATA_VERSION`. Multiple regional PBF stitching is not the AOS production path.
2. Run `build-valhalla.sh` on a dedicated high-memory/high-disk build worker. The script rechecks the planet checksum before building admins, time zones and the indexed graph tar.
3. The build is staged under `maps/valhalla/releases/.<version>.building.*`; a failed build is deleted and cannot replace an active graph.
4. `verify-valhalla.sh` validates `valhalla.json`, its `/custom_files` artifact paths, the non-empty tile extract/admin/timezone files, the planet checksum/image pin recorded in `aos-valhalla-manifest.json`, and every artifact SHA-256.
5. A successful release is moved atomically to `maps/valhalla/releases/<MAP_DATA_VERSION>`. Existing releases are immutable and a build refuses to overwrite one.
6. `activate-valhalla.sh <version>` verifies the target again and atomically switches `maps/valhalla/current`. Recreate serving replicas after the switch; they mount the active release read-only and never rebuild.
7. Run `smoke-valhalla-global.py` against each candidate serving pool before it receives application traffic. `calculate_route` must then return real AOS `200` route results.
8. Keep at least the previous verified release through the rollback window. Roll back by activating the previous version and recreating Valhalla serving replicas.

Planet graph builds are intentionally not sized for the 15 GiB staging/API host. Staging may validate runtime behavior with a separately prepared representative graph, but production completion requires a true planet-derived release built on dedicated capacity and multiple private serving replicas behind health-checked load balancing.

### Docker and infrastructure

The Compose `photon` service uses a reproducibly built pinned Photon JAR, non-root user, `tini`, restart policy, healthcheck, loopback-bound host port, bounded memory/CPU/PIDs, `nofile` ulimit, log rotation inherited from shared policy, private Docker network and graceful stop. It does not carry a local planet index.

Valhalla runs under the operationally separate `--profile maps-routing`, is digest-pinned, loopback/private-bound, resource-bounded and health-checked. Its runtime mounts `${VALHALLA_GRAPH_CURRENT_PATH:-./maps/valhalla/current}` read-only and bypasses the scripted build entrypoint entirely by launching `valhalla_service /custom_files/valhalla.json <threads>` directly. This is deliberate: the scripted entrypoint updates hash/config files even when graph rebuilding is disabled, which is incompatible with an immutable read-only release. Expensive planet graph builds use the scripted image separately via `infra/maps/scripts/build-valhalla.sh`; serving runtime configuration never mutates the verified release.

MinIO remains the existing shared production-ready object-storage service; Maps receives a dedicated bucket/prefix and restricted credentials for publication. Because the repository's Maps Nginx origin performs unsigned read-only proxy requests, an explicit operator provisioning step (`publish-basemap.py --policy-only`) installs a bucket policy that grants anonymous `s3:GetObject` only for the dedicated `basemap/*` prefix. That step uses separate policy credentials with bucket-policy authority; the ordinary Maps publisher must not receive `PutBucketPolicy`. The MinIO API itself remains private/loopback and Nginx exposes only `/basemap/*`; no credentials or write operations are public. For a multi-region production deployment, use replicated/redundant S3-compatible storage (or equivalent object storage) behind the CDN rather than treating one local MinIO volume as global HA.

Secrets stay in environment/secret management and are never committed. Internal Photon/OpenSearch/Valhalla endpoints stay private.

### Security

All coordinates and structured inputs are server validated. Provider URLs come only from trusted server configuration, and the internal URL helper rejects credentials, query/fragment injection and public numeric addresses. AOS does not accept arbitrary upstream URL input. Search limits, payload bounds and rate limits reduce regex/query/bbox abuse. Provider response shapes are validated before normalization. Authorization for Seller-owned coordinates stays in the existing Seller boundary; public map primitives must not bypass Social/Account/Seller visibility checks as those layers are introduced.

No precise GPS coordinates are deliberately logged. Provider exceptions/bodies are sanitized and infrastructure topology/credentials are excluded from public envelopes.

### Observability

Maps structured logs record operation, provider/fallback outcome, cache state, count and failure class without query strings or coordinates. Existing application rate-limit/dependency metrics cover API traffic. Infrastructure monitoring must additionally alert on Photon latency/error/timeout rate, OpenSearch cluster/JVM/disk/shard health, Photon restarts, basemap origin/CDN 4xx/5xx/range failures, cache hit rates, import/build failures, snapshot health, OSM data update lag, and Valhalla health/latency/error rate. Routing is a required production Maps dependency.

### High availability

Ordinary Maps API traffic is stateless and requires no sticky sessions. Production supports multiple AOS API replicas, multiple Photon replicas, multiple Valhalla serving replicas, a replicated OpenSearch cluster, CDN-served immutable PMTiles, and redundant object storage. Health-based load balancing should remove individual failed Photon/Valhalla/AOS replicas. Valhalla graph generation is blue/green at the release level: build and validate an inactive immutable release, then switch serving replicas to it; never rebuild underneath live routing traffic. Heavy import/build/update jobs are separate, restartable, externally serialized and observable.

### Schema and data lifecycle

Fresh `bench migrate` synchronizes current DocTypes and `aos.migrate.after_migrate` reasserts the idempotent Seller location indexes through `aos.services.sellers.schema`. Planet/Photon/Valhalla imports are explicitly separate from Frappe schema migration. The shared `infra/maps/manifest.env` is also validated per concern: Photon import requires only Photon/import settings, planet download only the OSM source, basemap generation only OSM + Planetiler/basemap settings, and Valhalla only OSM + Valhalla settings. Unconfigured future components therefore do not block an unrelated Maps maintenance job.

### Deployment and rollback sequence

Backend deployment order is: provision/validate external OpenSearch; build/pull Photon; import/verify the Photon planet index; start Photon; configure AOS private Photon URL; build/publish a versioned PMTiles basemap; verify Maps origin/CDN; build and verify a versioned planet Valhalla release on dedicated capacity; activate the candidate graph; start/recreate private Valhalla serving replicas; run `smoke-valhalla-global.py`; set `maps_routing_enabled=1` and the private `valhalla_base_url`; run `bench migrate`; restart AOS workers/web; run production configuration/operational health validators and Maps/API tests.

Do not delete the previous Photon/OpenSearch generation, PMTiles version or Valhalla graph release until the rollback window closes. Application rollback can point AOS back to the previous Photon private endpoint, clients/CDN back to the prior immutable basemap generation, and Valhalla serving replicas back to the previous `maps/valhalla/releases/<version>` without a schema migration. Coordinate-to-coordinate `calculate_route` is part of the Maps completion gate.

### Open-source quality target and deliberate omissions

The stack supports a Google/Apple-quality interaction foundation using MapLibre, OSM vector data, Planetiler/PMTiles, CDN delivery, Photon/OpenSearch and Valhalla. The web phase can add polished current-location marker/accuracy circle/recenter, smooth camera, debounced biased search, localized labels, light/dark styles, clustering, lazy viewport loads, touch/keyboard accessibility, pitch/bearing and justified 3D/terrain/globe features.

This does not claim proprietary Google/Apple datasets: real-time traffic intelligence, Street View, proprietary satellite imagery or proprietary POI ranking/coverage require separate lawful data sources.
