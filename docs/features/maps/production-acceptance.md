# AOS Maps — initial production acceptance and recovery checklist

**Status: BLOCKED — planning/evidence ledger, not a deployment permit.** Reviewed against the approved initial topology on **12 November 2026**. This document is owned by the Maps feature; [README.md](README.md) records the architectural exception and experiment history. The machine-readable source of truth for sign-off remains [`infra/maps/opensearch/production-inventory.json`](../../../infra/maps/opensearch/production-inventory.json), evaluated by [`ci/validate_opensearch_plan.py`](../../../ci/validate_opensearch_plan.py). This checklist must not be interpreted as proof that a gate is satisfied.

## 1. Verified disposable boundary — completed, not production

- [x] **Source-reviewed disposable Security permission:** [run #43172009993](https://github.com/Janja-Programmers/aos/actions/runs/43172009993) proved synthetic importer `HEAD /photon` **404** before and **200** after creation with exact experimental `indices:admin/get` scoped to `photon`; reader/importer isolation, TLS and negative cases remained intact.
- [x] **Real-binary disposable integration:** [run #43188692351](https://github.com/Janja-Programmers/aos/actions/runs/43188692351) on reviewed `main` `8a59a6296748913bcef0aa3996c37a65bd68137d` passed **24/24 CI jobs**. The separately opted-in `run_disposable_photon_authenticated_gateway_probe` reported `import_trace=verified` and full real Photon **import and authenticated serving** success. Its `photon-authenticated-gateway-evidence` artifact ID is `13929623338`. Strict Photon `/api`, `/reverse`, `/structured`, `/metrics` and reader 401/403 negative tests passed. These are two-network **ephemeral GitHub Actions tests** with synthetic data and temporary PKI/credentials.
- [ ] **Production inference explicitly prohibited:** Nothing above establishes an operator-owned gateway, production identities, live TLS/PKI, real data retention, Cloud-to-AX102 networking, backup/restore, host-loss tolerance or release readiness.

## 2. Approved scope and availability exception

- [x] **Compute allocation decision:** use the already-prepared **AX102-1** `aos-maps-prod` at `10.77.40.10/24` on VLAN 4000 (MTU 1400) for initial Maps, in the original **eight-compute-host plan**. The seven Cloud instances and associated LB/storage/CDN remain separate procurement/authorization work; **purchase and provisioning are not verified here**.
- [x] **Downtime risk accepted:** the AX102 is one physical failure domain. Host failure can make geocoding/search, routing, Qdrant and data builds unavailable. RAID1 is **not** server failover or a backup; no service continuity from three independently hosted OpenSearch nodes is implied. Cached immutable PMTiles could remain available if separately published.
- [ ] **Recovery risk accepted with measurable targets:** owner must approve non-null RTO (positive minutes), non-null RPO (zero or positive minutes), Maps SLO/alerts, exact degraded-mode response and escalation/contact workflow, tied to a measured restore/rebuild rehearsal.
- [ ] **Scale-out review trigger:** record capacity/availability thresholds and a decision point for independent data-capable OpenSearch peers, inter-node mTLS, replicas, routing/geocoding redundancy and separately approved costs. `scale_out_target: three_independent_hosts` is an intention, not current HA.

## 3. Exact production inventory gates — 0 of 11 verified

Each row is **OPEN** in `production-inventory.json`. Mark `true` only after completing its evidence, recording the reviewer/approval and linking a dated, non-sensitive artifact or change. No inference from the disposable experiment is allowed.

| Inventory gate (exact key) | Current | Required production evidence |
| --- | --- | --- |
| `node_inventory_verified` | `false` | Operator records AX102 hardware/RAID1, storage mounts/capacity, OS hardening and patch levels, firewall rules, Docker/Compose absence or installed state, service ownership and reproducible machine checks following reboot. |
| `private_network_connectivity_verified` | `false` | Verify reboot-persistent vSwitch VLAN 4000 / MTU 1400, bidirectional **actual** Cloud peer ↔ `10.77.40.10` traffic, route/firewall isolation, Docker subnet non-overlap and no unauthorized public access. Cloud peer order/provisioning first required. |
| `tls_material_verified` | `false` | Provision and securely rotate **operator-owned**, non-demo CA, node/server, transport and client identity material. Verify SAN/hostname checks, expiration/renewal, secure key storage and no plaintext secrets in repo/CI artifacts. |
| `security_roles_verified` | `false` | Production securityadmin/bootstrap and segregated admin, importer and query roles. Validate real production index existence/import/read/denial operations over verified HTTPS with least-privilege `photon` index permissions, no admin/public access. Disposable role evidence is design input only. |
| `gateway_isolation_verified` | `false` | Review/deploy a **production-hardened private** Photon gateway and prove network-only access to OpenSearch, phase/identity separation, exact route/query allowlist, no client credential forwarding, rate/size limits, TLS and denial behavior with real workloads. The CI-only Python gateway is not a production service. |
| `index_import_rehearsed` | `false` | Pin and inventory a real lawful/versioned dataset, run controlled production/staging Photon index import and integrity/rollback checks, verify read-only serving and build logs without sensitive data. Prove Valhalla, Qdrant, PMTiles/OSM outputs separately before claiming the broader Maps feature ready. |
| `snapshot_restore_tested` | `false` | Configure encrypted independently stored OpenSearch snapshots with tested retention, access separation, integrity and a **fresh isolated restore**. Record also Qdrant snapshots, Valhalla graphs, datasets, PMTiles and the full rebuild path as applicable; RAID1/local copies do not qualify. |
| `host_loss_recovery_rehearsed` | `false` | Rehearse total AX102 loss to a clean replacement/rebuild target using off-host artifacts, rotated/reissued secrets, deterministic runbooks, checksum validation and end-to-end geocoding/routing/search; measure downtime and potential data loss against approved RTO/RPO. |
| `recovery_objectives_approved` | `false` | Owner signs numeric RTO/RPO, severity/escalation plan, service-degraded behavior, operational SLO, on-call handoff and rollback/restore acceptance criteria. Populate `availability.rto_minutes`, `rpo_minutes`, `degraded_mode_documented` **only after approval**. |
| `deployment_template_verified` | `false` | Independently review actual production image digest/Compose, private binds, data paths, resource limits, Security plugin/TLS, cert mounts, log retention, health checks, safe startup order and reproducible rollback. Initial single-host template is explicitly **non-deployable** until validated. |
| `production_approval_recorded` | `false` | Final human go/no-go after all prior gates are true, effective protected release controls, signed reviewed image/commit, explicit operator execution/rollback plan and security acceptance. Approval must be recorded separately from ordinary CI. |

### Release-security and procurement blockers (outside the 11 inventory flags)

- [ ] **Effective protected release:** at the 12 November checkpoint GitHub reported `main.protected=false`. Resolve enforceable branch protection / rulesets, protected production environment approvals and credential segregation (or separately approved non-GitHub manual release control), then **verify the enforcement**. Do not bypass image-promotion fail-closed checks or store production credentials in unprotected repository secrets.
- [ ] **Seven Cloud hosts and ancillary resources:** no purchase/provisioning evidence was available at this checkpoint. Reconfirm supplier quotes, cost/FX/traffic, explicit budget/purchase approval, orders, LB11, storage/backups, BX21/B2/CDN and deployment ownership. Do not treat PR/CI activity as procurement.
- [ ] **Full Maps feature dependencies:** separately validate Valhalla routing, Qdrant, PMTiles/object/CDN distribution, staging applications, service-to-service auth, monitoring/alerting, and privacy/security before the product rollout.

## 4. Evidence and sign-off sequence (no live changes in this checklist)

1. **Collect without leaking secrets.** For each gate, link a dated change request, sanitized CI artifact, host-check transcript, encrypted backup/restore report or signed operator acceptance. Record verifier, timestamp, tested revision/image digest, test environment and any exception/rollback decision in the relevant PR/issue. Never paste private keys, credentials, sensitive datasets, full requests, customer locations or raw audit logs.
2. **Perform environment-specific tests.** Use staging/private production network with approved operator access and real TLS material. Do not reuse GitHub Actions' temporary credentials or claim the disposable gateway is production-ready.
3. **Rehearse recovery before release.** Measure actual RTO/RPO with a lost-host restore and independent off-host backup source; verify fail-closed negative auth and service degradation and document which functions become unavailable.
4. **Request explicit review.** Only after verifiable evidence may a reviewed PR update relevant `gates` from `false` to `true` or change `nodes[0].status` to `verified`. Do not set all flags en masse or by user assertion without records.
5. **Run the canonical readiness gate:** `python3 ci/validate_opensearch_plan.py --require-ready` on the approved inventory. **Expected currently: BLOCKED.** It may pass only after the exact single-host requirements and recovery objectives are satisfied.
6. **Separate human authorization and deployment:** ordinary CI/required gate passing means the source code is reviewed, **not that production is authorized**. Owner must approve procurement, guarded release, private deployment, rollback and cutover distinctly. A single AX102 never supplies node/region HA by implication.

## 5. References and ownership

- [Maps feature README](README.md) — architecture and chronological diagnostic history, including the owner-approved initial SPOF exception.
- [Canonical Maps inventory](../../../infra/maps/opensearch/production-inventory.json) and [offline validator](../../../ci/validate_opensearch_plan.py) — machine-readable requirements and fail-closed gate.
- [Passing integrated disposable Photon/AuthZ run #43188692351](https://github.com/Janja-Programmers/aos/actions/runs/43188692351) — **test evidence only**.
- [Architecture/procurement #29](https://github.com/Janja-Programmers/aos/issues/29), [provisioning/recovery #30](https://github.com/Janja-Programmers/aos/issues/30), [11–13 November acceptance #57](https://github.com/Janja-Programmers/aos/issues/57) — decisions, responsible operators and dated progress.
- **Approval ownership:** repository owner reviews/merges; infrastructure operator supplies host/network/restore proof; security reviewer signs RBAC/PKI/release controls; product owner approves degradation and recovery objectives. Roles are responsibilities, not confirmed assigned personnel.

**Rule:** Do not deploy production Maps, expand RBAC, order resources or flip readiness flags on the strength of this document or the disposable probe alone.
