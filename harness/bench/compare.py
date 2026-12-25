"""Replay paired, authenticated search observations without a running daemon."""
import argparse
from collections import Counter
import hashlib
import json
import math
import shlex
from pathlib import Path
from statistics import median


STATUSES = ("ok", "http_error", "mcp_error", "timeout", "transport_error")
CONDITIONS = (
    "scenario", "boundary", "harness_version", "dataset_sha256", "query_sha256",
    "answers_sha256", "db", "jvm", "machine", "top_k", "concurrency", "warmup",
    "requests_per_user", "pairs",
)


def require(test, message):
    if not test:
        raise ValueError(message)


def integer(value, minimum):
    return type(value) is int and value >= minimum


def read_json(path):
    with Path(path).open(encoding="utf-8") as source:
        return json.load(source)


def policy_from(path):
    if path is None:
        return None
    policy = read_json(path)
    require(policy["version"] and integer(policy["min_success_per_run"], 1),
            "policy needs version and positive min_success_per_run")
    for name in ("meaningful_ms", "noise_ms"):
        value = policy[name]
        require(type(value) in (int, float) and math.isfinite(value) and value >= 0,
                f"invalid policy {name}")
    return policy


def document_ids(value):
    return isinstance(value, list) and all(isinstance(i, str) and i for i in value)


def validate(run):
    require(all(isinstance(run[k], str) and run[k]
                for k in ("experiment_id", "run_id", "build_sha256")), "missing run identity")
    conditions = run["conditions"]
    require(all(k in conditions and conditions[k] not in ("", None) for k in CONDITIONS),
            "incomplete measurement conditions")
    for name in ("top_k", "concurrency", "requests_per_user", "pairs"):
        require(integer(conditions[name], 1), f"invalid {name}")
    require(integer(conditions["warmup"], 0), "invalid warmup")
    answers = run["answers"]
    require(set(answers) == {"A", "B"}, "scenario requires both synthetic users")
    for answer in answers.values():
        required, allowed = answer["required"], answer["allowed"]
        require(document_ids(required) and document_ids(allowed), "invalid answer IDs")
        require(0 < len(set(required)) == len(required) <= conditions["top_k"]
                and set(required) <= set(allowed), "invalid required documents")


def summarize(samples, scheduled, answers, conditions):
    counts = Counter(dict.fromkeys(STATUSES, 0))
    success_times = []
    recalls = []
    violations = []
    for pair, sample in samples:
        user, iteration, status = sample["user"], sample["iteration"], sample["status"]
        require(status in STATUSES, "unknown request status")
        require(integer(sample["elapsed_ns"], 0), "invalid elapsed_ns")
        counts[status] += 1
        if status != "ok":
            continue
        success_times.append(sample["elapsed_ns"])
        ranked = sample["results"]
        require(document_ids(ranked), "invalid ranked result IDs")
        required = set(answers[user]["required"])
        hits = required.intersection(ranked[:conditions["top_k"]])
        missing = sorted(required - hits)
        exposed = sorted(set(ranked) - set(answers[user]["allowed"]))
        recalls.append(len(hits) / len(required))
        if missing or exposed:
            violations.append(dict(pair=pair, user=user, iteration=iteration,
                                   query_id=sample["query_id"], missing=missing, exposed=exposed))
    success_times.sort()
    success = len(success_times)
    p95 = success_times[math.ceil(0.95 * success) - 1] / 1e6 if success else None
    return dict(scheduled=scheduled, attempted=sum(counts.values()), success=success,
                counts=dict(counts), p95_ms=p95, recall_at_k=sum(recalls)/success if success else None,
                correctness="fail" if violations else "pass" if success == scheduled else "unverified",
                violations=violations)


def arm_report(run):
    conditions = run["conditions"]
    pair_count = conditions["pairs"]
    per_user = conditions["requests_per_user"]
    per_pair = len(run["answers"]) * per_user
    records = {}
    all_samples = []
    for pair in run["pairs"]:
        number = pair["pair"]
        require(integer(number, 1) and number <= pair_count and number not in records,
                "unexpected or duplicate pair number")
        require(pair["order"] in ("AB", "BA"), "invalid pair order")
        seen = set()
        samples = []
        for sample in pair["samples"]:
            user, iteration = sample["user"], sample["iteration"]
            key = (user, iteration)
            require(user in run["answers"] and sample["query_id"] == "search"
                    and integer(iteration, 1) and iteration <= per_user and key not in seen,
                    f"unexpected or duplicate request in pair {number}")
            seen.add(key)
            samples.append((number, sample))
        records[number] = (pair["order"], samples)
        all_samples.extend(samples)
    pairs = {}
    for number in range(1, pair_count + 1):
        order, samples = records.get(number, (None, []))
        pairs[number] = dict(order=order, **summarize(samples, per_pair, run["answers"], conditions))
    return summarize(all_samples, per_pair * pair_count, run["answers"], conditions), pairs


def bounds(values):
    if not values:
        return None
    return dict(min=min(values), median=median(values), max=max(values))


def compare(base, candidate, policy, axis):
    report = dict(format_version=1, base_run_id=base.get("run_id"),
                  candidate_run_id=candidate.get("run_id"), comparable=False, reasons=[],
                  correctness="unverified", latency_verdict="held", axis=axis)
    reasons = report["reasons"]
    if any(type(run.get("format_version")) is not int or run["format_version"] != 1
           for run in (base, candidate)):
        reasons.append("unsupported_format_version")
        return report
    for run in (base, candidate):
        validate(run)
    same_build = base["build_sha256"] == candidate["build_sha256"]
    if axis == "auto":
        axis = "aa" if same_build else "build"
    report["axis"] = axis
    if (axis in ("scale", "aa")) != same_build:
        reasons.append("wrong_build_for_axis")
    if (base["arm"], candidate["arm"]) != ("A", "B") or base["run_id"] == candidate["run_id"]:
        reasons.append("wrong_arm_identity")
    if base["experiment_id"] != candidate["experiment_id"]:
        reasons.append("experiment_id_mismatch")
    left, right = base["conditions"], candidate["conditions"]
    differing = sorted(k for k in left.keys() | right.keys() if left.get(k) != right.get(k)
                       or (k in left) != (k in right))
    if axis == "scale":
        if ("dataset_sha256" not in differing or not integer(left.get("hidden_documents"), 0)
                or not integer(right.get("hidden_documents"), 1)
                or right["hidden_documents"] <= left["hidden_documents"]):
            reasons.append("missing_scale_change")
        differing = [k for k in differing if k not in ("dataset_sha256", "hidden_documents")]
    reasons.extend(f"condition_mismatch:{k}" for k in differing)
    if base["answers"] != candidate["answers"]:
        reasons.append("answer_set_mismatch")
    a, ar = arm_report(base)
    b, br = arm_report(candidate)
    for run, summary, pairs in ((base, a, ar), (candidate, b, br)):
        canonical = json.dumps(run["answers"], sort_keys=True, separators=(",", ":")).encode()
        if hashlib.sha256(canonical).hexdigest() != run["conditions"]["answers_sha256"]:
            reasons.append(f"answer_digest_mismatch:{run['arm']}")
            for row in (summary, *pairs.values()):
                if row["correctness"] == "pass":
                    row["correctness"] = "unverified"
        if run["conditions"]["db"] == "unverified":
            reasons.append(f"unknown_db_version:{run['arm']}")
    report.update(base=a, candidate=b, policy=policy, pairs=[])
    statuses = (a["correctness"], b["correctness"])
    report["correctness"] = "fail" if "fail" in statuses else (
        "unverified" if "unverified" in statuses else "pass")
    orders = []
    for number in sorted(ar.keys() & br.keys()):
        x, y = ar[number], br[number]
        if x["order"] != y["order"] and None not in (x["order"], y["order"]):
            reasons.append(f"pair_order_mismatch:{number}")
        orders.append(x["order"] or y["order"])
        diff = percent = None
        if x["p95_ms"] is not None and y["p95_ms"] is not None:
            diff = y["p95_ms"] - x["p95_ms"]
            if x["p95_ms"] > 0:
                percent = 100 * diff / x["p95_ms"]
        report["pairs"].append(dict(pair=number, base=x, candidate=y,
                                    delta_ms=diff, delta_percent=percent))
    if None not in orders and abs(orders.count("AB") - orders.count("BA")) > 1:
        reasons.append("unbalanced_pair_order")
    report["comparable"] = not reasons
    if report["correctness"] != "pass":
        reasons.insert(0, "correctness_" + report["correctness"])
    if any(r["attempted"] != r["scheduled"] for r in (a, b)):
        reasons.append("missing_requests")
    if any(r["success"] != r["attempted"] for r in (a, b)):
        reasons.append("request_errors")
    if len(orders) < 5:
        reasons.append("insufficient_pairs")
    if policy is None:
        reasons.append("uncalibrated_policy")
    elif any(pair["success"] < policy["min_success_per_run"]
             for pair in (*ar.values(), *br.values())):
        reasons.append("insufficient_success_samples")
    for key in ("delta_ms", "delta_percent"):
        report[key] = bounds([pair[key] for pair in report["pairs"] if pair[key] is not None])
    if not reasons:
        threshold = max(policy["noise_ms"], policy["meaningful_ms"])
        changes = report["delta_ms"]
        if changes["min"] > threshold:
            report["latency_verdict"] = "degraded"
        elif changes["max"] < -threshold:
            report["latency_verdict"] = "improved"
        else:
            report["latency_verdict"] = "no_difference_detected"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("candidate")
    parser.add_argument("--policy", help="versioned pilot calibration JSON")
    parser.add_argument("--axis", choices=("auto", "aa", "build", "scale"), default="auto")
    args = parser.parse_args()
    try:
        result = compare(read_json(args.base), read_json(args.candidate),
                         policy_from(args.policy), args.axis)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError) as error:
        parser.error(str(error))
    command = ["harness/bench/bench", "compare", args.base, args.candidate, "--axis", args.axis]
    if args.policy:
        command += ["--policy", args.policy]
    result.update(artifacts=dict(base=args.base, candidate=args.candidate, policy=args.policy),
                  replay_command=shlex.join(command))
    print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
