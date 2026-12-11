"""Reproducible latency benchmark for the LineageLens backend hot paths.

Drives the real FastAPI app in-process over httpx ASGITransport against a
file-backed SQLite database seeded with N provenance records (default 10 000),
in ``team`` mode so the hash chain, risk, confidence, encryption and insights
cache invalidation are all on the path. No network, no Neo4j, hash embeddings.

    cd lineagelens-backend
    python bench/bench_backend.py --label baseline
    python bench/bench_backend.py --label after --compare bench/results/baseline.json

Each scenario is run ``--runs`` times (default 7). Within a run we send
``--iters`` requests sequentially and take that run's median; the reported
figure is the median of the per-run medians (plus p95 over all samples).

The seeded database is cached under bench/.cache keyed by record count and
the seed-format tag, so repeated runs against unchanged storage format are
quick; pass --reseed to rebuild it with the current code.
"""
from __future__ import annotations

import warnings
warnings.filterwarnings("ignore")
import argparse
import asyncio
import json
import os
import random
import re
import statistics
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("APP_ENV", "test")
os.environ["BACKEND_MODE"] = "team"
os.environ["NEO4J_ENABLED"] = "false"
os.environ["VECTOR_SEARCH_ENABLED"] = "false"
os.environ["LINEAGE_STRICT_MODE"] = "false"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["BACKEND_CORS_ORIGINS"] = "http://localhost:3000"
os.environ["JWT_SECRET_KEY"] = "bench-jwt-secret-key-abcdefghijklmnopqrstuvwxyz0123456789"
os.environ["JWT_REFRESH_SECRET_KEY"] = "bench-refresh-secret-key-0123456789abcdefghijklmnopqrstuvwxyz"
os.environ["HTTP_MAX_BODY_BYTES"] = "2097152"

WORKSPACE = "bench-ws"
MODELS = [
    "gpt-4o", "gpt-4o-mini", "claude-3-5-sonnet-20241022", "claude-sonnet-4",
    "gemini-1.5-pro", "llama-3.1-70b", "deepseek-coder", "mistral-large",
    "o1-preview", "qwen2.5-coder",
]
TOPICS = ["auth", "billing", "parser", "cache", "queue", "upload", "export", "search", "config", "metrics"]
RISKY = [
    "import subprocess\nsubprocess.run(cmd, shell=True)\n",
    "result = eval(user_input)\n",
    "API_KEY = 'sk-live-0123456789abcdef0123456789'\n",
    "cursor.execute(f\"SELECT * FROM users WHERE id = {uid}\")\n",
    "requests.get(url, verify=False)\n",
]
SAFE = [
    "def {fn}(items):\n    return [i for i in items if i]\n",
    "class {cls}:\n    def __init__(self, value):\n        self.value = value\n",
    "async def {fn}(session, key):\n    row = await session.get(Model, key)\n    return row\n",
    "const {fn} = (a, b) => a + b;\nexport default {fn};\n",
]
EXTS = [".py", ".ts", ".tsx", ".js", ".go", ".rs"]


def _payload(rng: random.Random, i: int, ts: datetime) -> dict:
    topic = rng.choice(TOPICS)
    ext = rng.choice(EXTS)
    code = rng.choice(RISKY) if rng.random() < 0.18 else rng.choice(SAFE).format(
        fn=f"{topic}_{i % 97}", cls=f"{topic.title()}Handler{i % 31}"
    )
    code = code * rng.randint(1, 6)
    rid = str(uuid.UUID(int=rng.getrandbits(128), version=4))
    p = {
        "id": rid,
        "workspaceId": WORKSPACE,
        "timestampIso": ts.isoformat(),
        "filePath": f"/srv/app/{topic}/module_{i % 400}{ext}",
        "insertedText": code,
        "model": rng.choice(MODELS),
        "prompt": {
            "messages": [
                {"role": "system", "content": "You are a careful senior engineer."},
                {"role": "user", "content": f"Write the {topic} helper number {i} with tests"},
            ]
        },
        "surroundingContext": {"before": f"# {topic} module\n", "after": "\n# end\n"},
        "contextSnapshot": {"agentTool": rng.choice(["copilot", "cursor", "claude-code", "cline"])},
    }
    if rng.random() < 0.08:
        p.pop("prompt")
    return p


async def seed(db_path: Path, n: int) -> None:
    from sqlalchemy import insert
    from app.core.config import get_settings
    from app.core.security import AuthContext, hash_password
    from app.db.models import ReviewQueue, UserAccount, Workspace
    from app.db.session import create_engine_from_settings, create_session_factory, initialize_database
    from app.services.ingest_normalizer import normalize_ingest_payload
    from app.services.provenance_service import ingest_provenance_event

    settings = get_settings()
    engine = create_engine_from_settings(settings)
    factory = create_session_factory(engine)
    await initialize_database(engine)
    admin_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    async with factory() as s:
        s.add(Workspace(id=WORKSPACE, name=WORKSPACE))
        s.add(UserAccount(id=admin_id, username="bench-admin", password_hash=hash_password("x" * 12),
                          workspace_id=WORKSPACE, role="admin", is_active=True, token_version=0))
        # a few non-admin users so member stats / visibility paths have data
        for k in range(5):
            s.add(UserAccount(id=uuid.uuid4(), username=f"bench-user-{k}", password_hash="x",
                              workspace_id=WORKSPACE, role="member", is_active=True, token_version=0))
        await s.commit()

    rng = random.Random(1234)
    auth = AuthContext(subject=str(admin_id), workspace_id=WORKSPACE, scopes=set(), token_type="access", token_payload={})
    start = datetime.now(UTC) - timedelta(days=60)
    uuids: list[str] = []
    t0 = time.perf_counter()
    for i in range(n):
        ts = start + timedelta(seconds=i * (60 * 86400 / n))
        normalized = normalize_ingest_payload(_payload(rng, i, ts), workspace_id=WORKSPACE)
        async with factory() as s:
            out = await ingest_provenance_event(session=s, payload=normalized, auth=auth, settings=settings,
                                                neo4j_service=None, app_state=None)
            uuids.append(str(out.record.uuid))
        if (i + 1) % 1000 == 0:
            print(f"  seeded {i + 1}/{n} ({(time.perf_counter() - t0):.0f}s)", flush=True)

    async with factory() as s:
        reviewed = rng.sample(uuids, k=max(1, n // 5))
        rows = []
        for j, u in enumerate(reviewed):
            rows.append({"id": uuid.uuid4(), "workspace_id": WORKSPACE, "record_uuid": u,
                         "status": ["pending", "approved", "rejected"][j % 3]})
        await s.execute(insert(ReviewQueue), rows)
        await s.commit()
    await engine.dispose()
    print(f"seed done in {time.perf_counter() - t0:.0f}s", flush=True)


def _dump_partial(args, results) -> None:
    out_dir = RESULTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{args.label}.partial.json").write_text(json.dumps({"records": args.records, "results": results}, indent=2))


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


async def run_scenarios(args) -> dict:
    import httpx
    from app.core.config import get_settings
    from app.core.security import create_access_token
    from app.main import app
    from app.services.insights_service import invalidate_insights_cache

    settings = get_settings()
    token, _ = create_access_token(
        subject="11111111-1111-4111-8111-111111111111", workspace_id=WORKSPACE,
        scopes=sorted(settings.required_scopes_set), settings=settings,
        extra_claims={"token_version": 0, "role": "admin"},
    )
    headers = {"Authorization": f"Bearer {token}"}
    results: dict[str, dict] = {}
    rng = random.Random(99)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers, timeout=120) as c:
            counter = [0]

            async def ingest_one():
                counter[0] += 1
                p = _payload(rng, 100000 + counter[0], datetime.now(UTC))
                return await c.post("/ingest", json=p)

            async def ingest_dup():
                p = _payload(random.Random(7), 5, datetime.now(UTC))
                return await c.post("/ingest", json=p, headers={"X-Idempotency-Key": p["id"]})

            def search(body):
                async def _f():
                    return await c.post("/search", json=body)
                return _f

            def dash(extra=None):
                async def _f():
                    invalidate_insights_cache(WORKSPACE)  # measure the cold path
                    return await c.post("/insights/dashboard", json=extra or {})
                return _f

            async def facets():
                return await c.get("/search/facets")

            async def dash_cached():
                return await c.post("/insights/dashboard", json={"model": "gpt-4o"})

            scenarios = {
                "POST /ingest (new record, hash chain on)": (ingest_one, args.ingest_iters),
                "POST /ingest (idempotent replay)": (ingest_dup, args.iters),
                "POST /search keyword (1 token)": (search({"query": "subprocess", "topK": 20}), args.iters),
                "POST /search keyword (2 tokens)": (search({"query": "auth handler", "topK": 20}), args.iters),
                "POST /search list, no filters": (search({"topK": 50}), args.iters),
                "POST /search list, model+risk filter": (search({"topK": 50, "modelName": "gpt-4o", "riskMin": 40}), args.iters),
                "POST /search list, reviewStatus=unreviewed": (search({"topK": 50, "reviewStatus": "unreviewed"}), args.iters),
                "POST /search list, category tag": (search({"topK": 50, "category": "command-injection"}), args.iters),
                "POST /search list, offset 5000": (search({"topK": 50, "offset": 5000}), args.iters),
                "GET /search/facets": (facets, args.iters),
                "POST /insights/dashboard (cold)": (dash(), max(3, args.iters // 4)),
                "POST /insights/dashboard (cached)": (dash_cached, args.iters),
            }
            only = [s.strip() for s in args.only.split(",")] if args.only else None
            for name, (fn, iters) in scenarios.items():
                if only and not any(o in name for o in only):
                    continue
                # warm-up (also verifies the request works); slow scenarios get
                # fewer iterations per run so a full 7-run sweep stays tractable.
                t_w = time.perf_counter()
                r = await fn()
                warm_s = time.perf_counter() - t_w
                iters = max(3, min(iters, int(args.budget_s / max(warm_s, 1e-3))))
                if r.status_code >= 400:
                    print(f"!! {name}: HTTP {r.status_code} {r.text[:200]}", flush=True)
                    results[name] = {"error": f"HTTP {r.status_code}"}
                    continue
                if name.startswith("POST /insights/dashboard (cached)"):
                    pass
                run_medians: list[float] = []
                all_samples: list[float] = []
                runs_eff = args.runs_slow if (args.runs_slow and warm_s > args.budget_s) else args.runs
                for _ in range(runs_eff):
                    samples = []
                    for _ in range(iters):
                        t = time.perf_counter()
                        r = await fn()
                        samples.append((time.perf_counter() - t) * 1000)
                        assert r.status_code < 400, (name, r.status_code, r.text[:200])
                    run_medians.append(statistics.median(samples))
                    all_samples.extend(samples)
                results[name] = {
                    "median_ms": round(statistics.median(run_medians), 2),
                    "run_medians_ms": [round(x, 2) for x in run_medians],
                    "p95_ms": round(_pct(all_samples, 0.95), 2),
                    "runs": runs_eff, "iters": iters,
                }
                print(f"{name:55s} median {results[name]['median_ms']:9.2f} ms   p95 {results[name]['p95_ms']:9.2f} ms", flush=True)
                _dump_partial(args, results)
    return results


def ws_bench(args) -> dict:
    """Round-trip latency of /ws/capture ingest, via Starlette's TestClient."""
    from starlette.testclient import TestClient
    from app.core.config import get_settings
    from app.core.security import create_access_token
    from app.main import app

    settings = get_settings()
    token, _ = create_access_token(
        subject="11111111-1111-4111-8111-111111111111", workspace_id=WORKSPACE,
        scopes=sorted(settings.required_scopes_set), settings=settings,
        extra_claims={"token_version": 0, "role": "admin"},
    )
    rng = random.Random(555)
    run_medians, all_samples = [], []
    with TestClient(app) as tc:
        with tc.websocket_connect("/ws/capture", headers={"Authorization": f"Bearer {token}"}) as ws:
            ws.receive_json()
            n = 0
            for _ in range(args.runs + 1):
                samples = []
                for _ in range(args.ingest_iters):
                    n += 1
                    msg = {"type": "ingest", "payload": _payload(rng, 300000 + n, datetime.now(UTC))}
                    t = time.perf_counter()
                    ws.send_json(msg)
                    reply = ws.receive_json()
                    samples.append((time.perf_counter() - t) * 1000)
                    assert reply.get("type") == "capture.confirmed", reply
                if _ == 0:
                    continue  # warm-up run
                run_medians.append(statistics.median(samples))
                all_samples.extend(samples)
    name = "WS /ws/capture ingest round-trip"
    res = {"median_ms": round(statistics.median(run_medians), 2), "run_medians_ms": [round(x, 2) for x in run_medians],
           "p95_ms": round(_pct(all_samples, 0.95), 2), "runs": args.runs, "iters": args.ingest_iters}
    print(f"{name:55s} median {res['median_ms']:9.2f} ms   p95 {res['p95_ms']:9.2f} ms", flush=True)
    return {name: res}


RESULTS_DIR = ROOT / "bench" / "results"


def _label(value: str) -> str:
    """argparse type: a bare run label, so results can't be written elsewhere."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value) or ".." in value:
        raise argparse.ArgumentTypeError("use letters, digits, '.', '_' or '-' (max 64)")
    return value


def _results_file(value: str) -> Path:
    """argparse type: a previous run in bench/results, given as a label or a path to it."""
    candidate = (Path(value) if value.endswith(".json") else RESULTS_DIR / f"{_label(value)}.json").resolve()
    if candidate.parent != RESULTS_DIR.resolve():
        raise argparse.ArgumentTypeError(f"must be a file in {RESULTS_DIR}")
    return candidate


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--records", type=int, default=10000)
    ap.add_argument("--runs", type=int, default=7)
    ap.add_argument("--iters", type=int, default=25, help="requests per run for read scenarios")
    ap.add_argument("--ingest-iters", type=int, default=40, help="requests per run for ingest scenarios")
    ap.add_argument("--budget-s", type=float, default=4.0, help="max seconds of requests per run per scenario")
    ap.add_argument("--label", type=_label, default="run")
    ap.add_argument("--compare", type=_results_file, default=None,
                    help="previous run in bench/results to diff against (label or path)")
    ap.add_argument("--reseed", action="store_true")
    ap.add_argument("--only", default="", help="comma-separated substrings of scenario names to run")
    ap.add_argument("--runs-slow", type=int, default=0, help="override --runs for scenarios whose warm-up exceeds --budget-s (0 = same)")
    ap.add_argument("--no-ws", action="store_true")
    args = ap.parse_args()

    cache_dir = ROOT / "bench" / ".cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    seed_db = cache_dir / f"seed_{args.records}.db"
    if args.reseed and seed_db.exists():
        seed_db.unlink()
    if not seed_db.exists():
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{seed_db.as_posix()}"
        from app.core.config import get_settings
        get_settings.cache_clear()
        print(f"seeding {args.records} records into {seed_db} ...", flush=True)
        try:
            asyncio.run(seed(seed_db, args.records))
        except BaseException:
            seed_db.unlink(missing_ok=True)
            raise
    # Work on a throw-away copy so benchmark ingests never pollute the cached seed.
    import shutil
    work = Path(tempfile.mkdtemp(prefix="llbench_")) / "bench.db"
    shutil.copyfile(seed_db, work)
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{work.as_posix()}"
    from app.core.config import get_settings
    get_settings.cache_clear()

    results = asyncio.run(run_scenarios(args))
    if not args.no_ws and not args.only:
        results.update(ws_bench(args))

    out_dir = RESULTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{args.label}.json"
    out.write_text(json.dumps({"records": args.records, "runs": args.runs, "results": results}, indent=2))
    print(f"\nwrote {out}")

    if args.compare:
        base = json.loads(args.compare.read_text())["results"]
        print("\n| scenario | before (ms) | after (ms) | speed-up |\n|---|---:|---:|---:|")
        for name, r in results.items():
            b = base.get(name, {}).get("median_ms")
            a = r.get("median_ms")
            if b and a:
                print(f"| {name} | {b} | {a} | {b / a:.1f}x |")
    shutil.rmtree(work.parent, ignore_errors=True)


if __name__ == "__main__":
    main()
