# Isolated MonoFS Terminal Sandbox

The interactive web terminal (`xterm.js` over `/ws/chat`) is **disabled by default** (`AGENT_TERMINAL_ENABLED=false`) and **sandbox-required** (`AGENT_TERMINAL_REQUIRE_SANDBOX=true`). When enabled, `lagent-backend` never spawns local shells or leaks backend environment secrets into user sessions. Instead, PTY and one-shot `exec` sessions are proxied to a hardened `lagent-sandbox` deployment.

## Architecture

```
Browser (xterm.js)
  │ WS /ws/chat (OIDC session or API token)
  ▼
lagent-backend
  ├── queries Doctor /v1/ui/config (single source of truth)
  ├── selects sandbox-ro (:8098) or sandbox-rw (:8099)
  └── mints short-lived HMAC proxy creds when network != "none"
  │
  ▼  WS /ws/pty/{session_id}  or  POST /exec  (Bearer SANDBOX_AUTH_TOKEN)
lagent-sandbox Pod (automountServiceAccountToken: false)
  ├── sandbox-ro  (UID 10001, cap_drop ALL, readOnlyRootFilesystem, /workspace :ro)
  ├── sandbox-rw  (UID 10001, cap_drop ALL, readOnlyRootFilesystem, /workspace :rw)
  └── MonoFS /workspace (via overlay: fuse-sidecar, restricted-csi, or restricted-headless)
```

### Security Boundaries

- **Zero backend secrets in shell**: `sandbox/app.py` constructs each child shell's environment from scratch (`PATH`, `HOME`, `SHELL`, `TERM`, `COLORTERM`, `LANG`, `PS1`) and only forwards allowlisted display/proxy keys. `SANDBOX_AUTH_TOKEN`, `AGENT_OIDC_CLIENT_SECRET`, LLM keys, and `/data/lagent.db` are never visible inside the shell.
- **Kernel-enforced RO vs RW**: Read-only sessions connect to `sandbox-ro` (`:8098`), whose `/workspace` mount is `readOnly: true` at the container mount level. Read-write sessions connect to `sandbox-rw` (`:8099`).
- **Private MonoFS overlay**: `session.sock` stays in `monofs-overlay` inside the mounter container and is not mounted into `sandbox-ro` or `sandbox-rw`, keeping commit/push operations gated by `lagent-backend` approval flows.
- **Network isolation**:
  - `deploy/k8s/sandbox/base/networkpolicy.yaml` restricts `lagent-sandbox` ingress to `lagent-backend` on ports `8098`/`8099` and restricts egress to kube-dns, `monofs-router`, and an optional `lagent-egress-proxy` (`:3128`), blocking cloud IMDS (`169.254.169.254`), Guardian, Doctor, and LLM pods.
  - `deploy/k8s/sandbox/base/backend-networkpolicy.yaml` ensures `lagent-backend` retains TCP `443` outbound egress to external LLM providers (needed when `LLM_MODE=hybrid` or `LLM_MODE=external` or Steve uses external APIs) while blocking `169.254.169.254/32` and `169.254.0.0/16` metadata ranges.
  - In `docker-compose.yml`, `backend` attaches to both `lagent-net` (external LLM + cluster access) and `sandbox-net` (`internal: true`), while `sandbox-ro` and `sandbox-rw` attach only to `sandbox-net`.

## Doctor Access Policy Contract (Single Source of Truth)

For OIDC-authenticated users, `backend/app/terminal/policy.py` queries `GET {DOCTOR_QUERY_URL}/v1/ui/config` with the user's OIDC Bearer token (the same endpoint Nightwatch uses for `accessible_partitions`) and fails closed on errors or timeouts.

Supported `/v1/ui/config` shapes:

1. **Explicit `terminal` object (recommended)**:
   ```json
   {
     "accessible_partitions": ["agent", "monofs"],
     "terminal": {
       "enabled": true,
       "workspace": "ro",
       "network": "none",
       "idle_timeout_minutes": 30,
       "max_sessions": 2
     }
   }
   ```
   - `workspace`: `"ro"` | `"rw"` | `"none"`
   - `network`: `"none"` | `"packages"` | `"egress"`
2. **Capabilities / permissions tokens**: `"terminal:rw"` or `"terminal:ro"` in `permissions` or `capabilities` (or `capabilities.terminal`).
3. **Admin fallback** (when `AGENT_TERMINAL_DOCTOR_ADMIN_FALLBACK=true`): `is_admin: true` or `role: "admin"` grants `"rw"` access with `AGENT_TERMINAL_DEFAULT_NETWORK`.

### Egress Proxy Token Format

When `network` is `"packages"` or `"egress"` and `AGENT_TERMINAL_EGRESS_PROXY_URL` is configured, `lagent-backend` injects `HTTP_PROXY`/`HTTPS_PROXY` with username `sess` and password `<payload_b64>.<hmac_sha256_hex>`.

- `payload_b64` is URL-safe base64 JSON `{"exp":<unix_ts>,"net":"packages|egress","sid":"<session_id>","sub":"<subject>"}`.
- `hmac_sha256_hex` is computed over the ASCII `payload_b64` string using `AGENT_TERMINAL_EGRESS_PROXY_SECRET` (falling back to `AGENT_SESSION_SECRET` / `AGENT_TERMINAL_SANDBOX_TOKEN`).

## Kubernetes Overlays (`deploy/k8s/sandbox/`)

Choose the overlay matching your cluster's Pod Security policy:

| Overlay | Privileged Containers | How `/workspace` MonoFS is Mounted | Target Clusters |
| --- | --- | --- | --- |
| `overlays/fuse-sidecar` | `monofs-mounter` only (`Bidirectional` FUSE) | Live FUSE mount shared via `HostToContainer` | Local K8s (kind/k3s/minikube) & standard EKS/GKE/AKS nodes |
| `overlays/restricted-csi` | None (PSS `restricted` compliant) | Pre-provisioned `monofs-workspace` PVC (MonoFS CSI driver) | GKE Autopilot, strict `restricted` PSS clusters with CSI |
| `overlays/restricted-headless` | None (PSS `restricted` compliant) | Unprivileged `monofs-client --headless` sync sidecar | Restricted clusters without CSI |

Apply an overlay with Kustomize:

```bash
kubectl apply -k deploy/k8s/sandbox/overlays/fuse-sidecar
```

## Local Docker Compose Testing

```bash
AGENT_TERMINAL_ENABLED=true \
AGENT_TERMINAL_SANDBOX_RO_URL=http://sandbox-ro:8098 \
AGENT_TERMINAL_SANDBOX_RW_URL=http://sandbox-rw:8099 \
AGENT_TERMINAL_SANDBOX_TOKEN=dev-sandbox-token \
docker compose --profile sandbox up -d
```
