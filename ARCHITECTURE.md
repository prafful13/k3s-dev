# k3s-dev Architecture

`k3s-dev` is a local-first Kubernetes infrastructure CLI for macOS (Rancher Desktop / k3s). It replaces repetitive per-project cluster boilerplate with a single idempotent, state-tracked workflow covering namespaces, Bitnami Sealed Secrets, Postgres instances with optional automated backups, macOS LaunchAgents, and project convention linting.

---

## 1. System Overview

```mermaid
flowchart TB
    User["Developer / CI / Automation"] --> CLI

    subgraph CLI["k3s-dev CLI (Typer + Rich)"]
        TOP["Top-Level Lifecycle<br/>init · status · teardown · demo"]
        NS_CMD["namespace<br/>add · list · remove"]
        PG_CMD["postgres<br/>add · list · remove · connect · backup"]
        SS_CMD["sealed-secrets<br/>install · upgrade · status"]
        LA_CMD["launch-agent<br/>add · list · remove"]
        PRJ_CMD["project<br/>check"]
    end

    subgraph Core["Internal Modules (k3s_dev/)"]
        CHECKS["checks.py<br/>Preflight: kubectl, cluster-info, kubeseal"]
        KUBECTL["kubectl.py<br/>subprocess wrapper (apply / run / exists)"]
        STATE["state.py<br/>~/.k3s-dev/state.json persistence"]
        NS_MOD["namespace.py<br/>Namespace YAML generation"]
        PG_MOD["postgres.py<br/>PVC · Secret · Deployment · NodePort · CronJob"]
        SS_MOD["sealed_secrets.py<br/>Controller manifest fetch + apply"]
        LA_MOD["launch_agent.py<br/>plist generation + launchctl"]
        PRJ_MOD["project.py<br/>Repo convention linter"]
    end

    subgraph Runtime["Local macOS & k3s Runtime"]
        K3S["k3s Cluster (Rancher Desktop)<br/>kube-system: sealed-secrets-controller<br/>app namespaces: Postgres + PVCs + CronJobs"]
        KEYCHAIN["macOS Keychain<br/>service: k3s-dev<br/>key: postgres/<name>"]
        LAUNCHD["macOS launchd<br/>~/Library/LaunchAgents/dev.k3s.<name>.plist<br/>Logs: ~/.k3s-dev/logs/"]
        STATEFILE["Local State File<br/>~/.k3s-dev/state.json"]
    end

    TOP --> CHECKS
    TOP --> NS_CMD & PG_CMD & SS_CMD
    NS_CMD --> NS_MOD --> KUBECTL
    PG_CMD --> PG_MOD --> KUBECTL
    PG_MOD -->|"keyring.set_password"| KEYCHAIN
    SS_CMD --> SS_MOD --> KUBECTL
    LA_CMD --> LA_MOD -->|"plistlib + launchctl"| LAUNCHD
    PRJ_CMD --> PRJ_MOD
    KUBECTL -->|"kubectl apply -f - / get / delete"| K3S
    TOP & NS_CMD & PG_CMD & SS_CMD --> STATE --> STATEFILE
```

### Design Principles

- **Zero-boilerplate infrastructure ownership:** Application repositories consume a Kubernetes `Secret` (e.g., `secretKeyRef: { name: postgres-credentials, key: db_url }`) without carrying Postgres manifests or database passwords in their own Git trees.
- **Deterministic port allocation:** Postgres `NodePort` services allocate monotonically starting at `30432` (`_BASE_NODE_PORT`), avoiding collisions across concurrently running local services.
- **Idempotent reconciliation & visibility:** `state.json` records managed namespaces, Sealed Secrets controller version, and Postgres metadata; `k3s-dev status` surfaces live cluster status alongside local state.
- **Thin, dependency-light execution:** Uses `kubectl` via `subprocess` stdin piping (`kubectl apply -f -`) rather than heavy Kubernetes client SDKs, keeping startup latency low and behavior identical to manual `kubectl` operations.

---

## 2. Security & Secrets Model

`k3s-dev` enforces a **zero plaintext secrets in Git** boundary across both host-managed Postgres credentials and application-level secrets sealed with `kubeseal`.

```mermaid
flowchart LR
    subgraph Host["Developer Workstation (macOS)"]
        KC["macOS Keychain<br/>(encrypted at rest)"]
        PG_CLI["k3s-dev postgres add"]
        KUBESEAL["kubeseal CLI"]
        GIT["Git Repository<br/>k8s/sealed-secret.yaml<br/>(ciphertext only)"]
    end

    subgraph Cluster["k3s Cluster (Rancher Desktop)"]
        SS_CTRL["sealed-secrets-controller<br/>(kube-system)<br/>holds asymmetric private key"]
        K8S_SEC["Kubernetes Secret<br/>(in-cluster only, never committed)"]
        APP["Application Pod /<br/>Postgres Deployment"]
    end

    PG_CLI -->|"1. Generate 32-char CSPRNG password"| KC
    PG_CLI -->|"2. kubectl apply Secret<br/>(password, db_url, local_url)"| K8S_SEC

    KC -->|"3. Fetch app secret at seal time"| KUBESEAL
    SS_CTRL -.->|"Public sealing cert"| KUBESEAL
    KUBESEAL -->|"4. Encrypt into SealedSecret"| GIT
    GIT -->|"5. kubectl apply SealedSecret"| SS_CTRL
    SS_CTRL -->|"6. Decrypt with private key"| K8S_SEC
    K8S_SEC -->|"7. Env secretKeyRef"| APP
```

### Security Controls

1. **CSPRNG credential generation:** Postgres passwords are generated via Python's `secrets.choice` (32 alphanumeric characters) and never printed to Git-tracked files.
2. **macOS Keychain backing store:** Every Postgres password is stored via `keyring` under service `k3s-dev` and key `postgres/<name>`, enabling `k3s-dev postgres connect <name>` to reconstruct `local_url` and `db_url` on demand without storing secrets in `state.json`.
3. **Asymmetric encryption for GitOps manifests:** `k3s-dev sealed-secrets install` deploys `bitnami-labs/sealed-secrets` into `kube-system`. Downstream projects encrypt Kubernetes `Secret` manifests with `kubeseal` into `SealedSecret` CRDs that are safe to commit publicly.
4. **No secret material in state:** `~/.k3s-dev/state.json` stores only non-sensitive topology metadata (`namespace`, `node_port`, `user`, `db`, `secret_name`, `backup`, `created_at`).

---

## 3. Component Layout

| Module | Responsibility | External Boundary |
|---|---|---|
| `k3s_dev/cli.py` | Typer CLI entry point, Rich tables/panels, command orchestration | User terminal |
| `k3s_dev/checks.py` | Pre-flight verification (`kubectl`, `kubectl cluster-info`, `kubeseal`) | `PATH`, k3s API server |
| `k3s_dev/kubectl.py` | Thin `subprocess.run` wrapper for `kubectl apply -f -`, `get`, `delete` | `kubectl` binary |
| `k3s_dev/namespace.py` | Kubernetes `Namespace` manifest generation and CRUD | `kubectl` |
| `k3s_dev/sealed_secrets.py` | Fetches versioned Bitnami `controller.yaml` via `httpx` and checks ready replicas | GitHub Releases, `kubectl` |
| `k3s_dev/postgres.py` | Generates PVC, Secret, Deployment (`postgres:16-alpine`), NodePort Service, and optional backup PVC + `pg_dump` CronJob | `kubectl`, `keyring` |
| `k3s_dev/launch_agent.py` | Generates `dev.k3s.<name>.plist` (`KeepAlive.Crashed`) and manages `launchctl load/unload/list` | `~/Library/LaunchAgents`, `launchctl` |
| `k3s_dev/project.py` | Static convention linter (`CLAUDE.md`, `pyproject.toml`, `tasks.py`, `MODULE.bazel`, `from __future__ import annotations`, pinned image tags) | Local filesystem |
| `k3s_dev/state.py` | Dataclass-backed JSON serialization (`State`, `PostgresInstance`) | `~/.k3s-dev/state.json` |

---

## 4. Lifecycle Commands

```mermaid
sequenceDiagram
    actor Dev as Developer
    participant CLI as k3s-dev CLI
    participant K3S as k3s Cluster
    participant KC as macOS Keychain
    participant ST as ~/.k3s-dev/state.json

    Dev->>CLI: k3s-dev init
    CLI->>K3S: kubectl cluster-info (preflight)
    CLI->>K3S: Apply Sealed Secrets controller (kube-system)
    CLI->>K3S: Apply Namespace (dev)
    CLI->>K3S: Apply PVC + Secret + Postgres Deployment + NodePort Service
    CLI->>KC: Store postgres/<name> password
    CLI->>ST: Persist initialized state

    Dev->>CLI: k3s-dev status
    CLI->>ST: Load tracked resources
    CLI->>K3S: Query live Sealed Secrets & Postgres readiness
    CLI-->>Dev: Render Rich status summary

    Dev->>CLI: k3s-dev teardown
    CLI->>K3S: Delete managed Postgres Services, Deployments, PVCs, Secrets, CronJobs
    CLI->>KC: Delete postgres/<name> credentials
    CLI->>ST: Clear managed Postgres entries
```

### Command Reference

- **Bootstrap & Observability:** `k3s-dev init`, `k3s-dev status`, `k3s-dev teardown`, `k3s-dev demo`
- **Namespaces:** `k3s-dev namespace add|list|remove`
- **Postgres:** `k3s-dev postgres add|list|remove|connect|backup`
- **Sealed Secrets:** `k3s-dev sealed-secrets install|upgrade|status`
- **Host Daemons (macOS):** `k3s-dev launch-agent add|list|remove`
- **Convention Linter:** `k3s-dev project check [path]`
