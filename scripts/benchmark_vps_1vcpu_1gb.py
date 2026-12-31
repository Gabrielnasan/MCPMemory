"""Reproducible benchmark for the remote Compose stack under 1 vCPU / 1 GB RAM limits (F14)."""

import argparse
import concurrent.futures
import json
import math
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx

from mcpmemory.retrieval.embeddings import create_local_embedder

_MEM_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KMG]?i?B)\s*$", re.IGNORECASE)
_MEM_FACTORS_MIB: dict[str, float] = {
    "b": 1.0 / (1024.0 * 1024.0),
    "kb": 1000.0 / (1024.0 * 1024.0),
    "kib": 1.0 / 1024.0,
    "mb": 1000.0 * 1000.0 / (1024.0 * 1024.0),
    "mib": 1.0,
    "gb": 1000.0 * 1000.0 * 1000.0 / (1024.0 * 1024.0),
    "gib": 1024.0,
}


def compute_percentile(values: Sequence[float], percentile: float) -> float:
    """Return a nearest-rank percentile (0..100) rounded to 2 decimal places."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((percentile / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def parse_docker_mem_mib(raw: str) -> float:
    """Parse a Docker stats memory field like '42.5MiB' or '1.2GiB' into MiB."""
    match = _MEM_RE.fullmatch(raw)
    if match is None:
        msg = f"Unrecognized Docker memory value: {raw!r}"
        raise ValueError(msg)
    amount = float(match.group(1))
    unit = match.group(2).lower()
    return round(amount * _MEM_FACTORS_MIB[unit], 2)


@dataclass(frozen=True)
class BudgetEvaluation:
    """Pass/fail verdict for the 1 vCPU / 1 GB RAM VPS target."""

    total_mem_mib: float
    budget_mib: float
    any_oom_killed: bool
    error_count: int
    passed: bool


def evaluate_budget(
    container_stats: Sequence[dict[str, Any]],
    *,
    budget_mib: float = 1024.0,
    error_count: int = 0,
) -> BudgetEvaluation:
    """Evaluate aggregate container RAM, OOMKilled flags and HTTP errors against budget."""
    total_mem = round(sum(float(item["mem_mib"]) for item in container_stats), 2)
    any_oom = any(bool(item.get("oom_killed", False)) for item in container_stats)
    passed = (total_mem < budget_mib) and (not any_oom) and (error_count == 0)
    return BudgetEvaluation(
        total_mem_mib=total_mem,
        budget_mib=budget_mib,
        any_oom_killed=any_oom,
        error_count=error_count,
        passed=passed,
    )


def _summarize_latencies(samples: Sequence[float]) -> dict[str, float]:
    return {
        "count": float(len(samples)),
        "p50_ms": compute_percentile(samples, 50.0),
        "p95_ms": compute_percentile(samples, 95.0),
        "max_ms": round(max(samples), 2) if samples else 0.0,
    }


def _docker_bin() -> str:
    docker = shutil.which("docker")
    if docker is None:
        msg = "Docker CLI not found in PATH."
        raise RuntimeError(msg)
    return docker


def _read_owner_password(env_file: Path) -> str:
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        if key.strip() == "MEM_OWNER_DB_PASSWORD":
            return val.strip()
    msg = f"MEM_OWNER_DB_PASSWORD not found in {env_file}"
    raise ValueError(msg)


def _bootstrap_user(
    compose_project: str,
    *,
    env_file: str,
    owner_password: str,
    username: str,
    workspace: str,
    role: str,
) -> dict[str, str]:
    db_url = f"postgresql+psycopg://mem_owner:{owner_password}@db:5432/mem"
    cmd = [
        _docker_bin(),
        "compose",
        "-p",
        compose_project,
        "--env-file",
        env_file,
        "exec",
        "-T",
        "-e",
        f"MEM_MIGRATION_DATABASE_URL={db_url}",
        "api",
        "mem-server-admin",
        "bootstrap-user",
        "--username",
        username,
        "--display-name",
        username.title(),
        "--workspace",
        workspace,
        "--workspace-role",
        role,
        "--json",
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)  # noqa: S603
    return dict(json.loads(res.stdout.strip().splitlines()[-1]))


def _collect_docker_metrics(compose_project: str) -> list[dict[str, Any]]:
    docker = _docker_bin()
    ps_cmd = [
        docker,
        "compose",
        "-p",
        compose_project,
        "--env-file",
        ".env.example",
        "ps",
        "--format",
        "json",
    ]
    ps_out = subprocess.run(ps_cmd, check=True, capture_output=True, text=True)  # noqa: S603
    metrics: list[dict[str, Any]] = []
    for line in ps_out.stdout.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        service = str(row.get("Service", ""))
        if service not in {"db", "api", "caddy"}:
            continue
        cid = str(row["ID"])
        stat_out = subprocess.run(  # noqa: S603
            [
                docker,
                "stats",
                "--no-stream",
                "--format",
                "{{.MemUsage}}|{{.CPUPerc}}",
                cid,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        mem_part, cpu_part = stat_out.split("|", 1)
        used_raw, limit_raw = mem_part.split("/", 1)
        oom_raw = subprocess.run(  # noqa: S603
            [docker, "inspect", "--format", "{{.State.OOMKilled}}", cid],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        metrics.append(
            {
                "service": service,
                "mem_mib": parse_docker_mem_mib(used_raw),
                "limit_mib": parse_docker_mem_mib(limit_raw),
                "cpu_percent": cpu_part.strip(),
                "oom_killed": oom_raw.lower() == "true",
            }
        )
    metrics.sort(key=lambda item: str(item["service"]))
    return metrics


def _publish_burst_worker(
    base_url: str,
    host_header: str,
    token: str,
    project_id: UUID,
    *,
    worker_label: str,
    count: int,
    verify_tls: bool,
) -> tuple[list[float], list[UUID], int]:
    latencies: list[float] = []
    created_ids: list[UUID] = []
    errors = 0
    headers = {"Authorization": f"Bearer {token}", "Host": host_header}
    with httpx.Client(base_url=base_url, verify=verify_tls, timeout=15.0) as client:
        for idx in range(count):
            mem_id = uuid4()
            t0 = time.perf_counter()
            resp = client.post(
                f"/v1/projects/{project_id}/operations",
                headers=headers,
                json={
                    "operation_id": str(uuid4()),
                    "generation": 1,
                    "base_rev": 0,
                    "kind": "create",
                    "memory_id": str(mem_id),
                    "payload": {
                        "type": "component",
                        "title": f"{worker_label} item {idx}",
                        "body": (
                            f"validateEdge benchmark pilastras arestas carga {worker_label} {idx}"
                        ),
                        "components": ["arestas", "pilastras"],
                    },
                },
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)
            if resp.status_code == 201:
                created_ids.append(mem_id)
            else:
                errors += 1
    return latencies, created_ids, errors


def run_benchmark(
    *,
    base_url: str,
    host_header: str,
    compose_project: str,
    env_file: str = ".env.example",
    verify_tls: bool,
    ops_per_worker: int = 20,
) -> dict[str, Any]:
    """Execute end-to-end concurrent workload against the live Compose HTTPS stack."""
    owner_password = _read_owner_password(Path(env_file))
    owner = _bootstrap_user(
        compose_project,
        env_file=env_file,
        owner_password=owner_password,
        username="bench_owner",
        workspace="bench",
        role="owner",
    )
    partner = _bootstrap_user(
        compose_project,
        env_file=env_file,
        owner_password=owner_password,
        username="bench_partner",
        workspace="bench",
        role="collaborator",
    )
    owner_headers = {"Authorization": f"Bearer {owner['token']}", "Host": host_header}
    partner_headers = {"Authorization": f"Bearer {partner['token']}", "Host": host_header}

    errors = 0
    with httpx.Client(base_url=base_url, verify=verify_tls, timeout=15.0) as client:
        for probe in ("/healthz", "/readyz"):
            r = client.get(probe, headers={"Host": host_header})
            if r.status_code != 200:
                errors += 1

        p_resp = client.post(
            "/v1/projects",
            headers=owner_headers,
            json={"slug": f"bench-{uuid4().hex[:6]}", "name": "Benchmark v1"},
        )
        p_resp.raise_for_status()
        project_id = UUID(p_resp.json()["id"])

        m_resp = client.put(
            f"/v1/projects/{project_id}/members/{partner['username']}",
            headers=owner_headers,
            json={"role": "collaborator"},
        )
        m_resp.raise_for_status()

    # Concurrent publish burst (2 parallel writers)
    t_burst = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            _publish_burst_worker,
            base_url,
            host_header,
            owner["token"],
            project_id,
            worker_label="owner",
            count=ops_per_worker,
            verify_tls=verify_tls,
        )
        f2 = pool.submit(
            _publish_burst_worker,
            base_url,
            host_header,
            partner["token"],
            project_id,
            worker_label="partner",
            count=ops_per_worker,
            verify_tls=verify_tls,
        )
        lat_1, ids_1, err_1 = f1.result()
        lat_2, ids_2, err_2 = f2.result()
    burst_elapsed_s = max(time.perf_counter() - t_burst, 1e-6)
    errors += err_1 + err_2
    write_latencies = lat_1 + lat_2
    created_ids = ids_1 + ids_2

    sync_latencies: list[float] = []
    search_latencies: list[float] = []
    hybrid_latencies: list[float] = []
    graph_latencies: list[float] = []
    snapshot_latencies: list[float] = []
    sse_latencies: list[float] = []

    embedder = create_local_embedder(dimensions=64, start_timer=False)
    try:
        with httpx.Client(base_url=base_url, verify=verify_tls, timeout=15.0) as client:
            # Add one explicit relation for graph/impact probing
            if len(created_ids) >= 2:
                rel_resp = client.post(
                    f"/v1/projects/{project_id}/operations",
                    headers=owner_headers,
                    json={
                        "operation_id": str(uuid4()),
                        "generation": 1,
                        "base_rev": len(created_ids),
                        "kind": "create",
                        "memory_id": str(uuid4()),
                        "payload": {
                            "type": "relation",
                            "title": "Bench link",
                            "body": "evidencia",
                            "relation": {
                                "source_id": str(created_ids[1]),
                                "source_version": 1,
                                "relation_type": "DEPENDE_DE",
                                "target_id": str(created_ids[0]),
                                "target_version": 1,
                                "evidence": "benchmark dependency",
                            },
                        },
                    },
                )
                if rel_resp.status_code != 201:
                    errors += 1

            # Incremental paginated sync
            after = 0
            while True:
                t0 = time.perf_counter()
                ev_r = client.get(
                    f"/v1/projects/{project_id}/events",
                    headers=partner_headers,
                    params={"generation": 1, "after": after, "limit": 15},
                )
                sync_latencies.append((time.perf_counter() - t0) * 1000.0)
                if ev_r.status_code != 200:
                    errors += 1
                    break
                page = ev_r.json()
                after = int(page["next_after"])
                if not page["has_more"]:
                    break

            # SSE lightweight event check
            t0 = time.perf_counter()
            with client.stream(
                "GET",
                f"/v1/projects/{project_id}/stream",
                headers=partner_headers,
                params={"generation": 1, "after": 0, "max_events": 1, "max_seconds": 3.0},
            ) as sse_r:
                sse_body = sse_r.read().decode("utf-8")
                sse_latencies.append((time.perf_counter() - t0) * 1000.0)
                if sse_r.status_code != 200 or "event: revision" not in sse_body:
                    errors += 1

            # Text search
            for query in ("validateEdge", "pilastras", "arestas", "partner", "owner"):
                t0 = time.perf_counter()
                sr = client.get(
                    f"/v1/projects/{project_id}/search",
                    headers=partner_headers,
                    params={"q": query, "limit": 10},
                )
                search_latencies.append((time.perf_counter() - t0) * 1000.0)
                if sr.status_code != 200:
                    errors += 1

            # Hybrid search (instant fallback when server index is empty)
            q_vec = list(embedder.embed_texts(["pilastras arestas"])[0])
            for _ in range(3):
                t0 = time.perf_counter()
                hr = client.post(
                    f"/v1/projects/{project_id}/search/hybrid",
                    headers=partner_headers,
                    json={
                        "query": "pilastras",
                        "query_vector": q_vec,
                        "model_name": embedder.spec.model_name,
                        "model_revision": embedder.spec.model_revision,
                        "dimensions": embedder.spec.dimensions,
                    },
                )
                hybrid_latencies.append((time.perf_counter() - t0) * 1000.0)
                if hr.status_code != 200:
                    errors += 1

            # Graph & impact traversal
            if created_ids:
                for path in (
                    f"/v1/projects/{project_id}/memories/{created_ids[0]}/relations",
                    f"/v1/projects/{project_id}/memories/{created_ids[0]}/impact",
                ):
                    t0 = time.perf_counter()
                    gr = client.get(path, headers=partner_headers)
                    graph_latencies.append((time.perf_counter() - t0) * 1000.0)
                    if gr.status_code != 200:
                        errors += 1

            # Consistent snapshot
            t0 = time.perf_counter()
            snap_r = client.get(f"/v1/projects/{project_id}/snapshot", headers=partner_headers)
            snapshot_latencies.append((time.perf_counter() - t0) * 1000.0)
            if snap_r.status_code != 200:
                errors += 1
    finally:
        embedder.unload()

    container_stats = _collect_docker_metrics(compose_project)
    verdict = evaluate_budget(container_stats, budget_mib=1024.0, error_count=errors)
    return {
        "compose_project": compose_project,
        "ops_per_worker": ops_per_worker,
        "concurrent_write_throughput_ops_s": round(len(write_latencies) / burst_elapsed_s, 2),
        "latencies_ms": {
            "write_concurrent": _summarize_latencies(write_latencies),
            "sync_events_page": _summarize_latencies(sync_latencies),
            "sse_stream": _summarize_latencies(sse_latencies),
            "search_textual": _summarize_latencies(search_latencies),
            "search_hybrid_fallback": _summarize_latencies(hybrid_latencies),
            "graph_and_impact": _summarize_latencies(graph_latencies),
            "snapshot": _summarize_latencies(snapshot_latencies),
        },
        "containers": container_stats,
        "budget": {
            "total_mem_mib": verdict.total_mem_mib,
            "budget_mib": verdict.budget_mib,
            "any_oom_killed": verdict.any_oom_killed,
            "error_count": verdict.error_count,
            "passed": verdict.passed,
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark MCPMemory 1 vCPU / 1 GB RAM stack.")
    parser.add_argument("--base-url", default="https://localhost:8443")
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--compose-project", required=True)
    parser.add_argument("--env-file", default=".env.example")
    parser.add_argument("--ops-per-worker", type=int, default=20)
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    result = run_benchmark(
        base_url=args.base_url,
        host_header=args.host,
        compose_project=args.compose_project,
        env_file=args.env_file,
        verify_tls=not bool(args.insecure),
        ops_per_worker=args.ops_per_worker,
    )
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        b = result["budget"]
        print(
            f"Benchmark 1 vCPU / 1 GB RAM: {'PASS' if b['passed'] else 'FAIL'} "
            f"| RAM={b['total_mem_mib']}/{b['budget_mib']} MiB "
            f"| OOM={b['any_oom_killed']} | errors={b['error_count']}"
        )
    return 0 if result["budget"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
