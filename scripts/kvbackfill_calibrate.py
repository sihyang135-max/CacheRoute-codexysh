"""Single-engine cold-prefix TTFT diagnostic. No updates to Proxy or Redis config.
Run in an idle vLLM instance. Unique prompts may evict cached test data.
Default: smoke only. --single: fit only the B=1 slice used by IWS. --full: repeat and fit verified cells, with held-out lengths.
"""
import argparse
import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path
from urllib import request, error

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy/metrics"))
from ttft_four_term_regressor import TTFTFourTermRegressor
from queue_predictor import queue_predictor

BASE = "http://127.0.0.1:8000"
HTTP = request.build_opener(request.ProxyHandler({}))
METRICS = dict(steps="iteration_tokens_total_count", tokens="iteration_tokens_total_sum",
               hits="external_prefix_cache_hits_total", cached="prompt_tokens_cached_total",
               n="time_to_first_token_seconds_count", seconds="time_to_first_token_seconds_sum")
TRAIN = [128, 256, 512, 1024, 1536, 2048, 3072]
VALID = [1078, 1792]
BATCHES = [1, 2, 4, 8]


def fetch(path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = request.Request(BASE + path, data, {"Content-Type": "application/json"})
    try:
        with HTTP.open(req, timeout=120) as response:
            return response.read().decode()
    except error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read(800)!r}") from e


def metrics():
    fields = {"vllm:" + v: k for k, v in METRICS.items()}
    values = {}
    for line in fetch("/metrics").splitlines():
        if not line or line.startswith("#"):
            continue
        key = fields.get(line.split("{")[0].split()[0])
        if key:
            if key in values:
                raise RuntimeError("Multiple metric series for " + key)
            values[key] = float(line.split()[-1])
    missing = set(METRICS) - values.keys()
    if missing:
        raise RuntimeError("Missing metrics: " + str([METRICS[k] for k in sorted(missing)]))
    return values


def verified(d, b, length):
    # This stack counts prompt + one generated token per sequence in iteration_tokens_total.
    # sample() independently checks both usage counts before verifying the step.
    return (d["steps"] == 1 and d["tokens"] == b * (length + 1) and d["n"] == b
            and d["hits"] == d["cached"] == 0 and d["seconds"] > 0)


def sample(b, length, rng, model):
    prompts = [[rng.randrange(1000, 18000) for _ in range(length)] for _ in range(b)]
    before = metrics()
    result = json.loads(fetch("/v1/completions", dict(
        model=model, prompt=prompts, temperature=0, max_tokens=1, stream=False,
        add_special_tokens=False)))
    if (len(result.get("choices", [])) != b or
            result["usage"]["prompt_tokens"] != b * length or
            result["usage"]["completion_tokens"] != b):
        raise RuntimeError(f"Unexpected token counts: {result.get('usage')}")
    for _ in range(10):
        time.sleep(.1)
        after = metrics()
        d = {k: after[k]-v for k, v in before.items()}
        if d["n"] >= b and d["steps"] >= 1:
            break
    return dict(b=b, length=length, delta=d, ok=verified(d, b, length),
                ms=1000*d["seconds"]/b if d["n"] == b else None)


def save(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False)+"\n")


def fit(out, cells, single=False):
    # Only include cells with at least five verified repetitions.
    med = {k: statistics.median(v) for k, v in cells.items() if len(v) >= 5}
    table = dict(ttft_unit="ms", lengths=TRAIN, rows=[
        dict(batch_size=b, ttft=[med.get((b,l)) for l in TRAIN]) for b in BATCHES])
    file = out/"ttft_benchmark_table.json"
    save(file, table)
    x = [[b*l, l, b, 1] for b,l in med if l in TRAIN]
    if any((1,l) not in med for l in TRAIN+VALID):
        raise RuntimeError("Incomplete B=1 coverage; inspect raw.jsonl. No fit saved.")
    if not single and (len(x)<4 or np.linalg.matrix_rank(x)<4):
        raise RuntimeError("Insufficient verified data; no four-term fit. Keep raw.jsonl.")
    if single:
        # Only a+b and c+d are identifiable at B=1. Do not export as a 4-term model.
        slope, offset = np.linalg.lstsq(
            [[l, 1] for l in TRAIN], [med[1,l]/1000 for l in TRAIN], rcond=None)[0]
        coeff = dict(a=0., b=float(slope), c=0., d=float(offset))
    else:
        reg = TTFTFourTermRegressor()
        reg.load_from_json(file)
        reg.fit()
        coeff = reg.get_coefficients()
    checks = []
    for (b,l), value in sorted(med.items()):
        raw = 1000*(max(0., slope*l+offset) if single else reg.predict(b,l))
        pred = 1000*queue_predictor(length=l, bs=b, coeffs=coeff)
        checks.append(dict(b=b, length=l, held_out=l in VALID, measured_ms=value,
                           fit_ms=raw, proxy_ms=pred, absolute_error_ms=abs(pred-value)))
    save(out/"validation.json", checks)
    if single:
        result = dict(batch_size=1, slope_s_per_token=float(slope), intercept_s=float(offset))
        save(out/"single_candidate.json", result)
        print("B=1 only:", result)
    else:
        reg.save_coefficients_json(out/"candidate.json")
        print("candidate only, seconds:", coeff)
    for row in checks:
        if row["b"] == 1:
            print(row)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true")
    mode.add_argument("--single", action="store_true", help="B=1 smoke, sampling and held-out validation")
    parser.add_argument("--model", default="deepseek-7b")
    args = parser.parse_args()
    out = Path(tempfile.mkdtemp(prefix="kvcal-", dir="/tmp"))
    print("OUTPUT", out, flush=True)
    models = json.loads(fetch("/v1/models"))["data"]
    if len(models)!=1 or models[0]["id"] != args.model:
        raise RuntimeError("Expected a single engine serving " + args.model)
    seed = random.SystemRandom().getrandbits(64)
    rng = random.Random(seed)
    save(out/"run.json", dict(args=vars(args), seed=seed, models=models))
    smoke = [(1, 128), (1, 1078), (2, 512), (4, 512), (8, 512)]
    # One prefill step cannot exceed the launcher's 16384-token budget.
    grid = [(b,l) for b in BATCHES for l in TRAIN+VALID if b*l<=16384]
    if args.single:
        smoke = [p for p in smoke if p[0]==1]
        grid = [p for p in grid if p[0]==1]
    cells = {}
    with (out/"raw.jsonl").open("w") as log:
        for stage in ("warmup","smoke","full"):
            if stage=="full" and not (args.full or args.single):
                break
            todo = {"warmup":[(1,512)], "smoke":smoke, "full":grid*5}[stage]
            if stage=="full":
                rng.shuffle(todo)
            for b,l in todo:
                row = sample(b,l,rng,args.model)
                row["stage"] = stage
                print(json.dumps(row), file=log, flush=True)
                print(row, flush=True)
                if stage=="full" and row["ok"]:
                    cells.setdefault((b,l),[]).append(row["ms"])
                if stage=="smoke" and row["ok"]:
                    cells[b,l] = []
            if stage=="smoke":
                passed = len(cells)
                cells.clear()
                print("SMOKE verified", passed, "/", len(smoke))
                if passed != len(smoke):
                    raise SystemExit("Check delta fields before full sampling; no config changed.")
    if args.full or args.single:
        fit(out, cells, single=args.single)


if __name__ == "__main__":
    main()
