"""Offline unit tests for k3s-dev core modules (no cluster, Keychain, or network required)."""

from __future__ import annotations

import base64
import plistlib
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from k3s_dev import checks, launch_agent, namespace, postgres, project, sealed_secrets, state


def test_state_load_and_save_roundtrip(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / ".k3s-dev"
    state_file = state_dir / "state.json"
    monkeypatch.setattr(state, "STATE_DIR", state_dir)
    monkeypatch.setattr(state, "STATE_FILE", state_file)

    empty = state.State.load()
    assert empty.initialized is False
    assert empty.namespaces == []
    assert empty.postgres_instances == {}

    inst = state.PostgresInstance(
        namespace="demo",
        node_port=30432,
        user="demo",
        db="demo_db",
        secret_name="demo-postgres-secret",
        backup=True,
        created_at="2026-06-25T00:00:00+00:00",
    )
    s = state.State(
        initialized=True,
        sealed_secrets_version="v0.27.3",
        namespaces=["demo"],
        postgres_instances={"demo": inst},
    )
    s.save()

    loaded = state.State.load()
    assert loaded.initialized is True
    assert loaded.sealed_secrets_version == "v0.27.3"
    assert loaded.namespaces == ["demo"]
    assert loaded.postgres_instances["demo"] == inst


def test_namespace_manifest_and_operations(monkeypatch):
    applied: list[str] = []
    ran: list[list[str]] = []

    monkeypatch.setattr(namespace.kubectl, "apply", lambda m: applied.append(m))
    monkeypatch.setattr(
        namespace.kubectl,
        "run",
        lambda args, **kwargs: ran.append(args),
    )

    yaml_text = namespace.manifest("payments")
    assert "kind: Namespace" in yaml_text
    assert "name: payments" in yaml_text

    namespace.create("payments")
    assert len(applied) == 1
    assert "name: payments" in applied[0]

    namespace.remove("payments")
    assert ran == [["delete", "namespace", "payments", "--ignore-not-found"]]


def test_postgres_next_port_and_manifests():
    s = state.State(
        postgres_instances={
            "a": state.PostgresInstance("ns1", 30432, "u", "d", "sec", False, "now"),
            "b": state.PostgresInstance("ns2", 30433, "u", "d", "sec", False, "now"),
        }
    )
    assert postgres._next_port(s) == 30434

    secret_yaml = postgres._secret_manifest(
        name="app",
        ns="app-ns",
        secret_name="app-secret",
        user="appuser",
        db="appdb",
        pw="s3cr3t",
        node_port=30434,
    )
    assert f"password: {base64.b64encode(b's3cr3t').decode()}" in secret_yaml
    expected_cluster = base64.b64encode(
        b"postgresql+psycopg2://appuser:s3cr3t@app:5432/appdb"
    ).decode()
    expected_local = base64.b64encode(
        b"postgresql+psycopg2://appuser:s3cr3t@localhost:30434/appdb"
    ).decode()
    assert f"db_url: {expected_cluster}" in secret_yaml
    assert f"local_url: {expected_local}" in secret_yaml

    deploy_yaml = postgres._deployment_manifest("app", "app-ns", "app-secret", "appuser", "appdb")
    assert "image: postgres:16-alpine" in deploy_yaml
    assert "name: app-secret" in deploy_yaml

    cron_yaml = postgres._backup_cronjob_manifest(
        "app", "app-ns", "app-secret", "appuser", "appdb", "0 5 * * *"
    )
    assert "kind: CronJob" in cron_yaml
    assert 'schedule: "0 5 * * *"' in cron_yaml


def test_postgres_add_remove_and_urls(monkeypatch):
    applied: list[str] = []
    ran: list[list[str]] = []
    keychain_store: dict[tuple[str, str], str] = {}

    monkeypatch.setattr(postgres.namespace, "create", lambda ns: None)
    monkeypatch.setattr(postgres.kubectl, "apply", lambda m: applied.append(m))
    monkeypatch.setattr(
        postgres.kubectl,
        "run",
        lambda args, **kwargs: ran.append(args),
    )
    monkeypatch.setattr(
        postgres.keyring,
        "set_password",
        lambda svc, key, pw: keychain_store.__setitem__((svc, key), pw),
    )
    monkeypatch.setattr(
        postgres.keyring,
        "get_password",
        lambda svc, key: keychain_store.get((svc, key)),
    )
    monkeypatch.setattr(
        postgres.keyring,
        "delete_password",
        lambda svc, key: keychain_store.pop((svc, key), None),
    )

    s = state.State()
    inst, pw = postgres.add("orders", "orders-ns", s, backup=True)

    assert inst.namespace == "orders-ns"
    assert inst.node_port == 30432
    assert inst.backup is True
    assert len(pw) == 32
    # PVC + Secret + Deployment + Service + backup PVC + backup CronJob
    assert len(applied) == 6
    assert keychain_store[("k3s-dev", "postgres/orders")] == pw

    assert (
        postgres.local_url("orders", inst)
        == f"postgresql+psycopg2://orders:{pw}@localhost:30432/orders"
    )
    assert (
        postgres.cluster_url("orders", inst)
        == f"postgresql+psycopg2://orders:{pw}@orders:5432/orders"
    )

    postgres.remove("orders", inst)
    assert ("k3s-dev", "postgres/orders") not in keychain_store
    assert any(cmd[:3] == ["delete", "cronjob", "orders-backup"] for cmd in ran)


def test_preflight_checks(monkeypatch):
    monkeypatch.setattr(checks.shutil, "which", lambda bin_name: f"/usr/local/bin/{bin_name}")
    monkeypatch.setattr(
        checks.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
    )
    assert checks.preflight() is True

    monkeypatch.setattr(checks.shutil, "which", lambda bin_name: None)
    assert checks.preflight() is False


def test_sealed_secrets_install_and_ready_replicas(monkeypatch):
    applied: list[str] = []
    mock_resp = MagicMock()
    mock_resp.text = "apiVersion: apps/v1\nkind: Deployment\n"
    mock_resp.raise_for_status = MagicMock()

    monkeypatch.setattr(sealed_secrets.httpx, "get", lambda *args, **kwargs: mock_resp)
    monkeypatch.setattr(sealed_secrets.kubectl, "apply", lambda text: applied.append(text))

    sealed_secrets.install("v0.27.3")
    assert applied == [mock_resp.text]

    monkeypatch.setattr(
        sealed_secrets.kubectl,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout="1\n"),
    )
    assert sealed_secrets.ready_replicas() == 1


def test_launch_agent_lifecycle(tmp_path: Path, monkeypatch):
    agents_dir = tmp_path / "LaunchAgents"
    agents_dir.mkdir()
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(launch_agent, "_LAUNCH_AGENTS_DIR", agents_dir)
    monkeypatch.setattr(launch_agent, "_LOG_DIR", log_dir)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["launchctl", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="12345\t0\tdev.k3s.worker\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(launch_agent.subprocess, "run", fake_run)

    launch_agent.add("worker", "/usr/bin/env", ["python3"])
    plist_file = agents_dir / "dev.k3s.worker.plist"
    assert plist_file.exists()

    data = plistlib.loads(plist_file.read_bytes())
    assert data["Label"] == "dev.k3s.worker"
    assert data["ProgramArguments"] == ["/usr/bin/env", "python3"]
    assert data["KeepAlive"] == {"Crashed": True}

    assert launch_agent.list_agents() == ["worker"]
    assert launch_agent.agent_status("worker") == "running (PID 12345)"

    launch_agent.remove("worker")
    assert not plist_file.exists()


def test_project_convention_checker(tmp_path: Path):
    # Empty directory fails on missing CLAUDE.md
    violations = project.check(tmp_path)
    assert len(violations) == 1
    assert violations[0].category == "CLAUDE.md"

    # Populate a valid project
    (tmp_path / "CLAUDE.md").write_text(
        "\n".join(
            [
                "# Sample",
                "## Status",
                "## Architecture",
                "## Entry Points",
                "## Key Files",
                "## Gotchas",
                "## Next Tasks",
            ]
        )
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nrequires-python = ">=3.13"\n'
        '[build-system]\nrequires = ["hatchling"]\n'
    )
    (tmp_path / "tasks.py").write_text(
        "from __future__ import annotations\n"
        "def install(c): pass\n"
        "def run(c): pass\n"
        'def lock_update(c): pass\n# name="lock-update"\n'
    )
    (tmp_path / "MODULE.bazel").write_text('module(name = "sample")\n')

    assert project.check(tmp_path) == []

    # Unpinned :latest tag in Dockerfile triggers Docker violation
    (tmp_path / "Dockerfile").write_text("FROM python:latest\n")
    docker_violations = project.check(tmp_path)
    assert any(v.category == "Docker" for v in docker_violations)
