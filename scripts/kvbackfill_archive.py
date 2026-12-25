"""Offline, private KVBackfill snapshot. No project imports or inference calls."""
import csv
import hashlib
import importlib.metadata as md
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import tempfile
from collections import defaultdict
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "experiment_artifacts"
BASE = "e991aeb7d9b8e42c47490095d7946d864c030f94"
RUNS = dict(enumerate("""formal-uhtkt130 formal-9pq2ny_v formal-v8w_mlxc
supp-e1fv25tp supp-jm6stfgd supp-gckq72bn
nq-yypr_u4a nq-sfptf1os nq-45u2pspp
verify-2n4o1doj verify-bsdpylg5 verify-2u_l_jgo""".split(),51))
EXTRA = "iws-audit-3ppgc5sy post-uqi14vkw lengths-iwbr65vd mixed-2_f_6o3x hol-cjow72a9 sweep-ey5qhtd_ pilot-1f6l0yhn".split()


def digest(stream):
    h = hashlib.sha256()
    for block in iter(lambda:stream.read(1024*1024),b""):
        h.update(block)
    return h.hexdigest()


def sha(path):
    with path.open("rb") as f:
        return digest(f)


def require(ok, msg):
    if not ok:
        raise ValueError(str(msg))


def latency(t):
    if (t.get("error") or t.get("timeout") or "prepare_error_ms" in t
            or "ready_failed_before_forward_ms" in t or t.get("ttft_observable")==0
            or t.get("first_content_ms") is None):
        return None
    v = t["first_content_ms"]-t["proxy_enqueue_ms"]
    require(v>=0,"negative latency")
    return v


def summarize(folder, seed, writer, groups):
    cfg = json.loads((folder/"config.json").read_text())
    phase = folder.name.split("-")[0]
    nq = phase=="nq"
    require(cfg["seed"]==seed and not cfg.get("smoke"),folder)
    require(bool(cfg.get("preclient"))==(seed>=57),folder)
    arms = set(cfg["arms"])
    require(len(arms)==(4 if nq else 8 if phase=="formal" else 6),folder)
    plan = [(block,arm) for block in cfg["plan"] for arm in block[-1]]
    seen = set()
    count = defaultdict(int)
    with (folder/"trials.jsonl").open() as f:
        for line,(block,arm) in zip(f,plan,strict=True):
            r = json.loads(line)
            rep,cell = block[:2]
            require(arm in arms and r["arm"]==arm and r["rep"]==rep and not r.get("error"),(folder,rep,arm))
            if nq:
                require([r["mode"],r["docs"],r["offsets"]]==block[1:4],folder)
                lengths = [cfg["lengths"][k] for k in r["docs"]]
                deadline = 500
                label = cell
            else:
                require(r["cell"]==cell,folder)
                deadline,n,kind = cell
                label = f"{deadline}_{n}_{kind}"
                lengths = block[2]
            ts = r["traces"]
            require(r["lengths"]==lengths and len(ts)==1+len(lengths) and r["deadline_ms"]==deadline,folder)
            if not rep:
                continue
            key = (rep,label,arm)
            require(key not in seen,key)
            seen.add(key)
            values = [latency(t) for t in ts]
            ok = [int(v is not None and v<=deadline) for v in values]
            require((ok[0],sum(ok))==(r["a_ok"],r["total_ok"]),(folder,key))
            count[arm] += len(ts)
            for i,(v,t) in enumerate(zip(values,ts)):
                role = "B" if i else "A"
                length = lengths[i-1] if i else ""
                doc = r["docs"][i-1] if nq and i else ""
                writer.writerow([phase,seed,label,rep,arm,deadline,role,i,length,doc,
                                 t["proxy_enqueue_ms"]-ts[0]["proxy_enqueue_ms"],v,ok[i]])
                for s,c in [(seed,label),(seed,"all"),("all",label),("all","all")]:
                    groups[phase,s,c,arm].append((role,v,ok[i],length))
    require(set(count)==arms and set(count.values())=={248 if nq else 1008},folder)
    require(len(seen)==len(arms)*(50 if nq else 192),folder)
    print("CHECK",seed,phase,sum(count.values()),flush=True)


def table(path,groups):
    with path.open("x",newline="") as f:
        w = csv.writer(f)
        w.writerow("phase seed cell arm n valid A_ok A_n B_ok B_n all_ok pct mean_ms p95_ms p99_ms A_p95_ms long_ok long_n".split())
        for key,rows in groups.items():
            vals = sorted(v for _,v,_,_ in rows if v is not None)
            a = [ok for role,_,ok,_ in rows if role=="A"]
            av = sorted(v for role,v,_,_ in rows if role=="A" and v is not None)
            b = [ok for role,_,ok,_ in rows if role=="B"]
            lg = [ok for role,_,ok,n in rows if role=="B" and
                  (n>2048 if key[0]=="nq" else n==2048)]
            def q(v,p):
                return v[math.ceil(len(v)*p)-1] if v else None
            total = sum(a)+sum(b)
            w.writerow([*key,len(rows),len(vals),sum(a),len(a),sum(b),len(b),total,
                        round(100*total/len(rows),4),round(mean(vals),3) if vals else None,
                        q(vals,.95),q(vals,.99),q(av,.95),sum(lg),len(lg)])
            if key[0] in ("verify","nq") and key[1:3]==("all","all"):
                print("TOTAL",key[0],key[3],total,"/",len(rows))


def command(*args):
    try:
        return subprocess.check_output(args,cwd=ROOT,text=True,timeout=10,stderr=subprocess.DEVNULL).strip()
    except (OSError,subprocess.SubprocessError):
        return "unavailable"


def pack(out,files):
    checks = {name:sha(path) for name,path in sorted(files.items())}
    manifest = out/"manifest.json"
    manifest.write_text(json.dumps(checks,indent=2))
    files["manifest.json"] = manifest
    checks["manifest.json"] = sha(manifest)
    temp = out/"snapshot.partial"
    print("PACK",len(files),"files",flush=True)
    with tarfile.open(temp,"x:gz",compresslevel=3) as tar:
        for name,path in sorted(files.items()):
            tar.add(path,arcname=name,recursive=False)
    with tarfile.open(temp,"r|gz") as tar:
        for entry in tar:
            require(entry.isfile() and digest(tar.extractfile(entry))==checks.pop(entry.name),entry.name)
    require(not checks,"Incomplete archive")
    final = out/"snapshot.tar.gz"
    temp.rename(final)
    (out/"SHA256SUMS").write_text(sha(final)+"  "+final.name+"\n")
    print("VERIFIED",final,final.stat().st_size,"bytes")


def main():
    os.umask(0o077)
    out = Path(tempfile.mkdtemp(prefix="archive-",dir=DATA))
    print("OUTPUT",out,flush=True)
    groups = defaultdict(list)
    warnings = []
    files = {}
    with (out/"requests.csv").open("x",newline="") as f:
        w = csv.writer(f)
        w.writerow("phase seed cell rep arm slo_ms role index B_tokens B_doc enqueue_offset_ms first_content_latency_ms on_time".split())
        for seed,name in RUNS.items():
            if not all((DATA/name/k).is_file() for k in ("config.json","trials.jsonl")):
                warnings.append(f"Incomplete run {name} omitted from CSV")
                continue
            summarize(DATA/name,seed,w,groups)
    table(out/"summary.csv",groups)
    for name in [*RUNS.values(),*EXTRA]:
        folder = DATA/name
        if folder.is_symlink() or not folder.is_dir():
            warnings.append("Missing or linked directory "+name)
            continue
        for p in folder.rglob("*"):
            if p.is_file() and not p.is_symlink() and folder.resolve() in p.resolve().parents:
                files[str(p.relative_to(ROOT))] = p
    tmp = Path("/tmp")
    for p in [*tmp.glob("kvbackfill-*.log"),tmp/"kvbackfill-doc-path",*(tmp/"kvbackfill-dataset").glob("*.txt")]:
        if p.is_file() and not p.is_symlink():
            files["tmp/"+str(p.relative_to(tmp))] = p
    for p in [*(ROOT/"scripts").glob("kvbackfill*.py"),*(ROOT/"proxy/queue").glob("*.py")]:
        if not p.is_symlink():
            files["source/"+str(p.relative_to(ROOT))] = p
    for seed,name in RUNS.items():
        if not (DATA/name/"config.json").is_file():
            continue
        cfg = json.loads((DATA/name/"config.json").read_text())
        if seed>=57:
            hashes = cfg.get("sha256",{"kvbackfill_nq.py":cfg.get("script_sha256")})
            for fname,h in hashes.items():
                path = ROOT/("proxy/queue" if fname=="manager.py" else "scripts")/fname
                if not path.is_file() or sha(path)!=h:
                    warnings.append(f"Seed {seed} source differs: {fname}")
        if seed==57:
            for doc,h in cfg.get("hashes",{}).items():
                p = files.get("tmp/kvbackfill-dataset/"+doc+".txt")
                if not p or hashlib.sha256(p.read_text().strip().encode()).hexdigest()!=h:
                    warnings.append("Missing or changed NQ file "+doc)
    packages = {}
    for name in ("torch","vllm","lmcache","httpx","aiohttp","transformers"):
        try:
            packages[name] = md.version(name)
        except md.PackageNotFoundError:
            packages[name] = "unavailable"
    logs = sum(k.endswith(".log") and k.startswith("tmp/") for k in files)
    for seed in RUNS:
        if not any(k.startswith("tmp/") and k.endswith(".log") and f"-{seed}-" in k for k in files):
            warnings.append(f"No log named with seed {seed}; check combined logs")
    env = dict(expected_verify_commit=BASE,archive_checkout=command("git","rev-parse","HEAD"),
               platform=platform.platform(),python=sys.version,packages=packages,
               gpu=command("nvidia-smi","--query-gpu=name,memory.total,driver_version","--format=csv"),
               env_now={k:os.getenv(k) for k in "CUDA_VISIBLE_DEVICES TENSOR_PARALLEL_SIZE SERVED_MODEL_NAME MAX_MODEL_LEN MAX_NUM_SEQS GPU_MEMORY_UTILIZATION LMCACHE_L1_SIZE_GB".split()},
               runs=RUNS,logs=logs,warnings=warnings)
    (out/"environment.json").write_text(json.dumps(env,indent=2))
    (out/"README.txt").write_text("""Private archive. Do not publish raw logs or prompts.
verify (60-62) and nq (57-59) use prebuilt HTTP clients. Keep these phases separate.
formal (51-53) and supp (54-56) are earlier timing conditions. Extra directories are supporting data.
CSV excludes warmups. SLO uses proxy enqueue to first content. Missing times count as misses.
Latency quantiles use nearest rank on valid samples. Long B means >2048 for nq and ==2048 otherwise.
Select one aggregation level in summary.csv. seed=all and cell=all pool requests within phase and arm.
Pair groups by phase, seed, cell, rep. Environment and source reflect archive time.
Historical code hashes are in per-run configs. Logs are best effort. See environment.json for warnings.
""")
    for p in out.iterdir():
        files[p.name] = p
    print("LOGS",logs,"WARNINGS",len(warnings),*warnings[:5],sep=" | ")
    pack(out,files)
    missing = [w for w in warnings if w.startswith("Incomplete run")]
    if missing:
        print("PARTIAL",*missing,sep=" | ")
        sys.exit(2)
    print("COMPLETE 12/12 measured runs")


if __name__=="__main__":
    main()
