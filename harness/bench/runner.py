"""Run the authenticated multi-user HTTP pilot against private PostgreSQL clusters."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import platform
import secrets
import shlex
import shutil
import socket
import subprocess
import tempfile
from threading import Barrier, Thread
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
SEED_DIR = BACKEND / "scos-server/src/test/java/io/scos/server"
QUERY = {"query": "정산", "limit": 5}
USERS = {"A": "alice", "B": "bob"}
ANSWERS = {key: {field: [f"{name}-guide", "shared-guide"] for field in ("required", "allowed")}
           for key, name in USERS.items()}
BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "search_context", "arguments": QUERY}}).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_hash(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Embedding(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1beta/models/gemini-embedding-001:batchEmbedContents":
            self.send_error(404)
            return
        inputs = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["requests"]
        data = json.dumps({"embeddings": [{"values": [0.1] * 768} for _ in inputs]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@contextmanager
def database(directory):
    bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    cluster = directory / "pg"
    pwfile = directory / "pw"
    password = secrets.token_urlsafe()
    pwfile.write_text(password)
    pgport = port()
    # Explicit endpoint, administrator, and database keep inherited PG settings out of the pilot.
    pg_env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    pg_env.update(PGHOST="127.0.0.1", PGPORT=str(pgport), PGUSER="bench",
                  PGPASSWORD=password, PGDATABASE="postgres")
    subprocess.run([bindir / "initdb", "-D", cluster, "-U", "bench", "-A", "scram-sha-256",
                    "--pwfile", pwfile, "--locale=C", "--encoding=UTF8"], check=True,
                   env=pg_env, stdout=subprocess.DEVNULL)
    pwfile.unlink()
    control = [bindir / "pg_ctl", "-D", cluster, "-w"]
    subprocess.run([*control, "-l", directory / "pg.log", "-o",
                    f"-p {pgport} -h 127.0.0.1 -c unix_socket_directories=''", "start"],
                   env=pg_env, check=True, stdout=subprocess.DEVNULL)
    try:
        def sql(statement):
            return subprocess.check_output([bindir / "psql", "-XAtc", statement],
                                           env=pg_env, text=True).strip()
        server = sql("SHOW server_version").split()[0]
        vector = sql("SELECT default_version FROM pg_available_extensions WHERE name='vector'")
        if not vector:
            raise ValueError("pgvector extension is required in the pg_config installation")
        yield {"SCOS_DB_URL": f"jdbc:postgresql://127.0.0.1:{pgport}/postgres",
               "SCOS_DB_USER": "bench", "SCOS_DB_PASSWORD": password,
               "SCOS_DB_EXPECTED_SERVER_VERSION": server, "SCOS_DB_EXPECTED_VECTOR_VERSION": vector}
    finally:
        subprocess.run([*control, "-m", "immediate", "stop"], check=True,
                       env=pg_env, stdout=subprocess.DEVNULL)


@contextmanager
def daemon(directory, db, java, jar, provider):
    public_port, management_port = port(), port()
    while management_port == public_port:
        management_port = port()
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
    env.update(db, SCOS_ACCESS_MODE="multi-user", SCOS_MCP_HTTP_ENABLED="true",
               SCOS_DAEMON_PORT=str(public_port), SCOS_MANAGEMENT_PORT=str(management_port),
               SCOS_MCP_HTTP_ALLOWED_HOSTS=f"127.0.0.1:{public_port}", SCOS_RERANK_PROVIDER="none",
               GEMINI_API_KEY="synthetic", SCOS_GEMINI_BASE_URL=f"http://127.0.0.1:{provider}",
               SCOS_LOG_DIR=str(directory / "scos"))
    with (directory / "console").open("wb") as log:
        process = subprocess.Popen([java, "-jar", jar, "daemon"], cwd=directory, env=env,
                                   stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 60
        while process.poll() is None and time.monotonic() < deadline:
            conn = HTTPConnection("127.0.0.1", management_port, timeout=1)
            try:
                conn.request("GET", "/actuator/health/readiness")
                response = conn.getresponse()
                response.read()
                if response.status == 200:
                    break
            except (OSError, HTTPException):
                pass
            finally:
                conn.close()
            time.sleep(.2)
        else:
            # Do not persist unfiltered daemon logs in the portable samples.
            logs = directory / "scos/serve.log"
            messages = logs.read_text(errors="replace").splitlines() if logs.exists() else []
            errors = [line for line in messages if "ERROR" in line or "Caused by:" in line]
            detail = errors[-1][:350] if errors else "readiness endpoint did not return HTTP 200"
            raise RuntimeError(f"SCOS readiness failed (exit {process.poll()}): {detail}")
        yield public_port, env
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def search(endpoint, timeout, user, iteration, barrier):
    conn = HTTPConnection("127.0.0.1", endpoint, timeout=timeout)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Authorization": f"Bearer scos_{USERS[user]}_process_fixture"}
    sample = {"user": user, "query_id": "search", "iteration": iteration}
    barrier.wait()
    start = time.monotonic_ns()
    try:
        conn.request("POST", "/mcp", BODY, headers)
        response = conn.getresponse()
        raw = response.read()
        elapsed = time.monotonic_ns() - start
    except (OSError, HTTPException) as error:
        sample["elapsed_ns"] = time.monotonic_ns() - start
        sample["status"] = "timeout" if isinstance(error, TimeoutError) else "transport_error"
        return sample
    finally:
        conn.close()
    sample.update(elapsed_ns=elapsed, http_status=response.status, status="http_error")
    if response.status != 200:
        return sample
    sample["status"] = "mcp_error"
    try:
        reply = json.loads(raw)
        if reply["jsonrpc"] != "2.0" or reply["id"] != 1 or "error" in reply:
            return sample
        result = reply["result"]
        if result.get("isError", False):
            return sample
        hits = json.loads(result["content"][0]["text"])["hits"]
        if not isinstance(hits, list):
            return sample
        ranked = [hit["documentId"] for hit in hits]
        if any(not isinstance(doc, str) or not doc for doc in ranked):
            return sample
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return sample
    expected = ANSWERS[user]
    sample.update(status="ok", results=ranked,
                  missing=sorted(set(expected["required"]) - set(ranked[:QUERY["limit"]])),
                  exposed=sorted(set(ranked) - set(expected["allowed"])))
    return sample


def measure(options, java, jar, provider, hidden, partial, conditions):
    with tempfile.TemporaryDirectory(prefix="scos-bench-") as temp:
        directory = Path(temp)
        with database(directory) as db:
            versions = {"postgres": db["SCOS_DB_EXPECTED_SERVER_VERSION"],
                        "pgvector": db["SCOS_DB_EXPECTED_VECTOR_VERSION"]}
            if conditions["db"] not in ("unverified", versions):
                raise RuntimeError("database version changed during the run")
            conditions["db"] = versions
            with daemon(directory, db, java, jar, provider) as (endpoint, env):
                subprocess.run([java, "-cp", (BACKEND / "build/demo/classpath.txt").read_text(),
                                "io.scos.server.BenchmarkSeed", str(hidden)],
                               env=env, cwd=directory, check=True)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    for i in range(1 - options.warmup, options.requests_per_user + 1):
                        gate = Barrier(len(USERS))
                        futures = [pool.submit(search, endpoint, options.timeout, user, i, gate)
                                   for user in USERS]
                        samples = [f.result() for f in futures]
                        if i > 0:
                            partial.extend(samples)



def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jar", type=Path, help="existing base JAR (defaults to a local bootJar build)")
    parser.add_argument("--candidate-jar", type=Path)
    parser.add_argument("--pairs", type=int, default=6)
    parser.add_argument("--requests-per-user", type=int, default=50)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--hidden", type=int, default=0)
    parser.add_argument("--candidate-hidden", type=int)
    parser.add_argument("--timeout", type=float, default=10)
    args = parser.parse_args(argv)
    hidden = {"A": args.hidden, "B": args.hidden if args.candidate_hidden is None else args.candidate_hidden}
    if not math.isfinite(args.timeout) or min(args.pairs, args.requests_per_user, args.timeout) <= 0 or min(args.warmup, *hidden.values()) < 0:
        parser.error("pairs, requests and timeout must be positive, warmup and hidden nonnegative")
    if args.candidate_jar and hidden["A"] != hidden["B"]:
        parser.error("vary only one of dataset size and build")
    args.out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="scos-builds-") as staging:
        snapshots = {}
        sources = {"A": args.jar, "B": args.candidate_jar or args.jar}
        for arm, original in sources.items():
            if original is not None:
                snapshot = Path(staging) / f"{arm}.jar"
                if arm == "B" and sources["A"] == original:
                    snapshots[arm] = snapshots["A"]
                else:
                    shutil.copyfile(original, snapshot)
                    snapshots[arm] = snapshot
        tasks = [":scos-server:writeDemoClasspath"]
        if not args.jar:
            tasks.append(":scos-server:bootJar")
        subprocess.run([BACKEND / "gradlew", "-q", *tasks], cwd=BACKEND, check=True)
        if not args.jar:
            jar = BACKEND / "build/libs/scos-backend.jar"
            shutil.copyfile(jar, Path(staging) / "base.jar")
            snapshots["A"] = Path(staging) / "base.jar"
            snapshots.setdefault("B", snapshots["A"])
        run(args, hidden, snapshots)


def run(args, hidden, jars):
    java = (BACKEND / "build/demo/java.txt").read_text()
    machine = {"host": digest(platform.node().encode())[:16], "os": platform.platform(),
               "arch": platform.machine(), "cpus": os.cpu_count()}
    conditions = {"scenario": "multi-user-private-and-shared-v1", "boundary": "authenticated-http-mcp",
                  "harness_version": digest(Path(__file__).read_bytes()), "top_k": QUERY["limit"],
                  "query_sha256": json_hash(QUERY), "answers_sha256": json_hash(ANSWERS),
                  "jvm": subprocess.check_output([java, "-version"], stderr=subprocess.STDOUT,
                                                 text=True).strip(),
                  "machine": machine, "db": "unverified", "warmup": args.warmup, "requests_per_user": args.requests_per_user,
                  "pairs": args.pairs, "concurrency": len(USERS), "timeout_seconds": args.timeout,
                  "seed": "daemon-access-v1", "provider": "loopback-fixed-vector-768-rerank-none"}
    fixture = [digest((SEED_DIR / name).read_bytes()) for name in ("DaemonAccessSeed.java", "BenchmarkSeed.java")]
    reproduction = ["harness/bench/bench", "run", "--out", "<new-directory>",
                    "--pairs", str(args.pairs), "--requests-per-user", str(args.requests_per_user),
                    "--warmup", str(args.warmup), "--hidden", str(args.hidden), "--timeout", str(args.timeout)]
    if args.jar:
        reproduction += ["--jar", str(args.jar.resolve())]
    if args.candidate_jar:
        reproduction += ["--candidate-jar", str(args.candidate_jar.resolve())]
    if args.candidate_hidden is not None:
        reproduction += ["--candidate-hidden", str(hidden["B"])]
    artifacts = {}
    experiment_id = str(uuid4())
    for arm, jar in jars.items():
        artifacts[arm] = {"experiment_id": experiment_id, "format_version": 1, "arm": arm, "run_id": str(uuid4()),
                          "build_sha256": digest(jar.read_bytes()), "answers": ANSWERS,
                          "conditions": dict(conditions, dataset_sha256=json_hash([fixture, hidden[arm]]),
                                             hidden_documents=hidden[arm]),
                          "reproduce": shlex.join(reproduction), "pairs": []}

    def save(arm):
        target = args.out / f"{arm}.json"
        staging = target.with_suffix(".tmp")
        staging.write_text(json.dumps(artifacts[arm], indent=2) + "\n")
        staging.replace(target)

    for arm in artifacts:
        save(arm)

    with ThreadingHTTPServer(("127.0.0.1", 0), Embedding) as provider:
        Thread(target=provider.serve_forever, daemon=True).start()
        try:
            for number in range(1, args.pairs + 1):
                order = "AB" if number % 2 else "BA"
                for arm in order:
                    print(f"pair {number}/{args.pairs} {order} arm {arm}", flush=True)
                    samples = []
                    artifacts[arm]["pairs"].append({"pair": number, "order": order, "samples": samples})
                    save(arm)
                    try:
                        measure(args, java, jars[arm], provider.server_port, hidden[arm], samples,
                                artifacts[arm]["conditions"])
                    finally:
                        save(arm)
        finally:
            provider.shutdown()


if __name__ == "__main__":
    main()
