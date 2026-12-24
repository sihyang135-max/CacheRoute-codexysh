"""Single-host, single-engine IWS calibration. Run only in isolated test stack.
Default stage measures local KDN/Instance and B=1, seeds unique Redis prefixes.
--cold DIR replays those prefixes after a separate controlled L1 reset.
Never flushes Redis, edits Proxy settings, or stops services.
"""
import argparse
import json
import random
import statistics
import tempfile
import time
from pathlib import Path

import numpy as np
import kvbackfill_calibrate as cal

ROOT = Path(__file__).resolve().parents[1]
MODEL = "deepseek-7b"
BLOCK = 256
SIZES = (1, 2, 4, 6, 8)
SHORT = (16, 32, 54, 96, 128, 192, 256, 320, 345)
LOAD = "lmcache_mp_l2_prefetch_load_completed_chunks_total"
FAIL = "lmcache_mp_l2_prefetch_failure_chunks_total"
median = statistics.median


def call(port, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = cal.request.Request(f"http://127.0.0.1:{port}{path}", data,
                              {"Content-Type": "application/json"})
    start = time.perf_counter()
    with cal.HTTP.open(req, timeout=90) as r:
        result = r.read().decode()
    return result, (time.perf_counter()-start)*1000


def record(folder, name, row):
    with (folder/name).open("a") as f:
        print(json.dumps(row, allow_nan=False), file=f)


def linear(xs, ys):
    if len(set(xs)) < 2:
        raise ValueError("need at least two distinct sizes")
    slope, intercept = np.polyfit(xs, ys, 1)
    return dict(slope=float(slope), intercept=float(intercept))


def l2():
    text, _ = call(8080, "/metrics")
    result = {}
    for name in (LOAD, FAIL):
        values = [float(line.split()[-1]) for line in text.splitlines()
                  if line.startswith((name+"{", name+" "))]
        result[name] = sum(values) if values else None
    return result


def measure(seed, length, count=1):
    rng = random.Random(seed)
    ids = [rng.randrange(1000, 18000) for _ in range(length)]
    before = cal.metrics()
    result = json.loads(cal.fetch("/v1/completions", dict(
        model=MODEL, prompt=[ids], temperature=0, max_tokens=count,
        ignore_eos=True, stream=False, add_special_tokens=False)))
    usage = result["usage"]
    if usage["prompt_tokens"] != length or usage["completion_tokens"] != count:
        raise ValueError(usage)
    for _ in range(20):
        time.sleep(.1)
        after = cal.metrics()
        d = {k:after[k]-v for k,v in before.items()}
        if d["n"] >= 1 and d["steps"] >= count:
            break
    if d["n"] != 1 or d["seconds"] <= 0:
        raise RuntimeError(f"Unisolated or missing TTFT: {d}")
    return dict(seed=seed, length=length, output=count, delta=d, ms=d["seconds"]*1000)


def local(folder, doc, rng):
    import validate_v1_kdn_roundtrip as rt
    _, kid, kv_dir, records = rt.resolve_artifact(doc, ROOT/"kdn_server/KV_database")
    meta = json.loads((kv_dir/"run_meta.json").read_text())
    if meta["model"] != MODEL or not records:
        raise ValueError("Unexpected artifact; check model and manifest")
    sizes = [r.size for r in records]
    if len(set(sizes)) != 1 or any(r.file.stat().st_size != r.size for r in records):
        raise ValueError("Check block sizes before using a per-token estimate")
    size = sum(sizes)
    client = rt.redis.Redis(host="127.0.0.1", port=6379, db=0, socket_timeout=10)
    client.ping()
    info = client.info("memory")
    print("Redis used / max bytes", info["used_memory"], info["maxmemory"])
    times = []
    for i in range(6):
        text, fetch_ms = call(9101, "/knowledge/search/text", {"knowledge_ids":[kid],
                                    "need_fields":["content","length","kv_ready"]})
        items = json.loads(text)["items"]
        if not items or items[0]["id"] != kid or not items[0]["kv_ready"]:
            raise RuntimeError("KDN document is not ready")
        raw, ack_ms = call(9002, "/v1/kv/inject_ready", dict(request_id=8000000+i,
                           kdn_addr="http://127.0.0.1:9101", model=MODEL, knowledge_ids=[kid]))
        ack = json.loads(raw)
        if (not ack.get("ok") or kid not in ack.get("injected_kids", [])
                or ack.get("keys_injected") != len(records) or ack.get("payload_bytes") != size):
            raise RuntimeError(f"Unexpected injection ACK: {ack}")
        record(folder,"local.jsonl",dict(ack=ack,fetch_ms=fetch_ms,ack_ms=ack_ms))
        if i:
            times.append((fetch_ms, ack_ms))
    # Redis diagnostic only: Python GET wall time is not LMCache L2 load latency.
    reads = {}
    for n in range(1,len(records)+1):
        samples = []
        for _ in range(5):
            start = time.perf_counter()
            for r in records[:n]:
                value = client.get(r.key)
                if value is None or len(value) != r.size:
                    raise RuntimeError("Redis value missing or wrong size")
            samples.append((time.perf_counter()-start)*1000)
        reads[n] = median(samples)
    result = dict(kid=kid, blocks=len(records), payload_bytes=size,
                  bytes_per_token=sizes[0]/BLOCK, assumed_chunk_tokens=BLOCK,
                  text_fetch_ms=median(x[0] for x in times), ack_ms=median(x[1] for x in times),
                  simulated=ack.get("network_sim_enabled"), python_get_ms_by_blocks=reads)
    print("LOCAL",result)
    cal.save(folder/"local.json",result)
    # Check whether the KDN prefix can be consumed; record L1/L2 separately.
    try:
        src = rt.document_identity(doc)[0]
        pre = cal.metrics()
        lpre = l2()
        cal.fetch("/v1/chat/completions",dict(model=MODEL,messages=[dict(role="system",content=src)],
                                              max_tokens=1,temperature=0,stream=False))
        time.sleep(.6)
        post = cal.metrics()
        lpost = l2()
        check = dict(external_hits=post["hits"]-pre["hits"], expected=len(records)*BLOCK,
                     l2_before=lpre, l2_after=lpost)
        print("KDN PREFIX",check)
        cal.save(folder/"prefix.json",check)
    except Exception as exc:
        print("KDN prefix unverified:", repr(exc))
    return result


def decode(folder, rng):
    names = ("inter_token_latency_seconds","time_per_output_token_seconds")
    def counters():
        values = {}
        for line in cal.fetch("/metrics").splitlines():
            if line.startswith(tuple("vllm:"+n+"_" for n in names)):
                k = line.split("{")[0].split()[0]
                if k.endswith(("_sum","_count")):
                    values[k] = float(line.split()[-1])
        return values
    points = {}
    for length in (128,512,1024,2048,3072):
        data = []
        for _ in range(3):
            before = counters()
            row = measure(rng.getrandbits(64),length,16)
            after = counters()
            for name in names:
                key = "vllm:"+name
                count = after.get(key+"_count",0)-before.get(key+"_count",0)
                expected = 15 if name==names[0] else 1
                if count==expected and row["delta"]["hits"]==row["delta"]["cached"]==0:
                    ms = 1000*(after[key+"_sum"]-before.get(key+"_sum",0))/count
                    if ms>0:
                        data.append(ms)
                        row.update(metric=name,tpot_ms=ms)
                        break
            record(folder,"decode.jsonl",row)
        if len(data)==3:
            points[length]=median(data)
    result = dict(tpot_ms=points)
    if len(points)==5:
        result["seconds_per_token_fit"]=linear(list(points),[v/1000 for v in points.values()])
    cal.save(folder/"decode.json",result)
    print("DECODE",result)


def prepare(folder, doc, seed):
    rng = random.Random(seed)
    local(folder,doc,rng)
    measure(rng.getrandbits(64),128)
    lengths = sorted(set(SHORT+tuple(cal.TRAIN+cal.VALID)))
    todo = lengths*5
    rng.shuffle(todo)
    values = {x:[] for x in lengths}
    for length in todo:
        row = measure(rng.getrandbits(64),length)
        record(folder,"text.jsonl",row)
        if cal.verified(row["delta"],1,length):
            values[length].append(row["ms"])
    ms = {l:median(v) for l,v in values.items() if len(v)==5}
    if len(ms)!=len(lengths):
        raise RuntimeError("Incomplete cold text samples; review text.jsonl")
    long = linear(cal.TRAIN,[ms[l]/1000 for l in cal.TRAIN])
    # 54 and 192 are independent short checks. No production anchor overrides.
    anchors = [x for x in SHORT if x not in (54,192)]
    checks = {x:dict(actual=ms[x],predicted=float(np.interp(x,anchors,[ms[i] for i in anchors]))
                     if x<=345 else 1000*(long["slope"]*x+long["intercept"]))
              for x in [54,192]+cal.VALID}
    result = dict(long_seconds=long,short_ms={x:ms[x] for x in anchors},checks_ms=checks,
                  median_ms=ms,scope="B=1, vLLM server TTFT, no external hits")
    cal.save(folder/"text.json",result)
    print("TEXT",result)
    decode(folder,rng)
    # Prepare distinct cached prefixes for the separate cold L2 pass. No new KDN entries.
    sets = list(SIZES*5)
    rng.shuffle(sets)
    for n in sets:
        row = measure(rng.getrandbits(64),BLOCK*n+54)
        if not cal.verified(row["delta"],1,row["length"]):
            raise RuntimeError("Unexpected hit or split during L2 seed")
        row["blocks"]=n
        record(folder,"seeds.jsonl",row)
    print("READY for cold replay after clearing volatile caches by a controlled restart; keep Redis.")


def cold(folder):
    if (folder/"cold.jsonl").exists():
        raise RuntimeError("Replay already attempted. Do not mix warmed and cold measurements.")
    local_info = json.loads((folder/"local.json").read_text())
    rows = [json.loads(x) for x in (folder/"seeds.jsonl").read_text().splitlines()]
    if len(rows)!=25:
        raise ValueError("Incomplete seed pass")
    grouped = {n:[] for n in SIZES}
    # Remeasure the no-hit residual on this process, after warming the engine.
    rng = random.SystemRandom()
    measure(rng.getrandbits(64),54)
    residual = [measure(rng.getrandbits(64),54) for _ in range(5)]
    if not all(cal.verified(r["delta"],1,54) for r in residual):
        raise RuntimeError("Invalid residual baseline")
    baseline = median(r["ms"] for r in residual)
    cal.save(folder/"residual.json",residual)
    for seed in rows:
        n = seed["blocks"]
        pre = l2()
        hit = measure(seed["seed"],seed["length"])
        time.sleep(.5)
        post = l2()
        loaded = (post[LOAD] or 0)-(pre[LOAD] or 0)
        failed = (post[FAIL] or 0)-(pre[FAIL] or 0)
        d = hit["delta"]
        ok = loaded==n and failed==0 and d["hits"]==d["cached"]==BLOCK*n
        hit.update(loaded=loaded,failed=failed,ok=ok)
        record(folder,"cold.jsonl",hit)
        if ok:
            grouped[n].append(hit["ms"])
    # Effective added TTFT above a matched 54-token baseline. Not a raw Redis GET time.
    extra = {n:median(v)-baseline for n,v in grouped.items() if len(v)>=3}
    result = dict(residual_ms=baseline,valid={n:len(v) for n,v in grouped.items()},extra_ms=extra)
    if len(extra)==len(SIZES):
        gb = BLOCK*local_info["bytes_per_token"]/1e9
        fit = linear([n*gb for n in SIZES if n!=4],[extra[n] for n in SIZES if n!=4])
        result.update(effective_ms_per_decimal_GB=fit,
                      held_out_error_ms=abs(fit["slope"]*gb*4+fit["intercept"]-extra[4]))
    print("COLD L2",result)
    cal.save(folder/"cold.json",result)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cold", type=Path)
    parser.add_argument("--document", type=Path)
    args=parser.parse_args()
    models=json.loads(cal.fetch("/v1/models"))["data"]
    if len(models)!=1 or models[0]["id"]!=MODEL:
        raise RuntimeError("Expected one deepseek-7b engine")
    if args.cold:
        cold(args.cold)
    else:
        doc=args.document or Path(Path("/tmp/kvbackfill-doc-path").read_text().strip())
        folder=Path(tempfile.mkdtemp(prefix="iws-audit-",dir="/tmp"))
        print("OUTPUT",folder,flush=True)
        seed=random.SystemRandom().getrandbits(64)
        cal.save(folder/"run.json",dict(seed=seed,model=models,document=str(doc)))
        prepare(folder,doc,seed)
