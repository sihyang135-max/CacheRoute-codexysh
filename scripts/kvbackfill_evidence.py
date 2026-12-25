"""Six terminal pages for a private lab record. No model generation."""
import argparse
import io
import json
import sys
import tempfile
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime
import kvbackfill_archive as a


def environment():
    print("Current container |",a.platform.platform())
    print("Python",sys.version.split()[0])
    for pkg in ["torch","vllm","lmcache","httpx"]:
        try:
            print(f"{pkg:12}",a.md.version(pkg))
        except a.md.PackageNotFoundError:
            print(pkg,"unavailable")
    print("\nVisible GPU | driver | used MiB | total MiB")
    print(a.command("nvidia-smi","--query-gpu=name,driver_version,memory.used,memory.total","--format=csv,noheader,nounits"))
    print("\nCurrent checkout:",a.command("git","rev-parse","--short","HEAD"))
    print("Verification reference:",a.BASE)


def services():
    ports=set()
    for name in ["tcp","tcp6"]:
        f=a.Path("/proc/net")/name
        if f.exists():
            for line in f.read_text().splitlines()[1:]:
                parts=line.split()
                if parts[3]=="0A":
                    ports.add(int(parts[1].split(":")[1],16))
    for label,nums in dict(Scheduler=[7001,7002],Proxy=[8001,8002],Instance=[9001,9002],
                           KDN=[9101],vLLM=[8000],LMCache=[5555,8080],Redis=[6379]).items():
        print(f"{label:12}", "   ".join(f"{p} {'LISTEN' if p in ports else 'not seen'}" for p in nums))
    print("\nExpected port mapping only. Listening does not establish health.")
    try:
        http=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with http.open("http://127.0.0.1:8000/v1/models",timeout=3) as resp:
            for model in json.load(resp)["data"]:
                print("GET /v1/models",resp.status,model["id"],"max_len",model.get("max_model_len"))
    except Exception as exc:
        print("Model API unavailable:",type(exc).__name__)


def pair():
    folder=a.DATA/a.RUNS[60]
    print("Source:",folder.name,"| seed 60 | 500 ms | mixed | rep 1")
    selected={}
    with (folder/"trials.jsonl").open() as f:
        for line in f:
            r=json.loads(line)
            if r["rep"]==1 and r["cell"]==[500,4,"mixed"] and r["arm"] in ("ordered","timer_guard2"):
                a.require(not r.get("error") and r["arm"] not in selected,r["arm"])
                selected[r["arm"]]=r
    a.require(selected["ordered"]["lengths"]==selected["timer_guard2"]["lengths"],"different inputs")
    return selected


def cache():
    r=pair()["timer_guard2"]
    ack=r["ack"]
    t=r["traces"][0]
    print("timer_guard2 | A request ID",r["rid"])
    print("KV path             ",t.get("kvcache_actual_path"))
    print("Injection ACK       ",ack.get("ok"))
    print("Knowledge ID in ACK ",r["kid"] in ack.get("injected_kids",[]))
    print("Keys injected       ",ack.get("keys_injected"))
    print("Payload (MiB)       ",ack["payload_bytes"]/2**20)
    print("ACK duration (ms)   ",t["kv_ack_end_ms"]-t["kv_ack_start_ms"])
    print("\nGroup external-hit tokens",r["stats"]["group_external"])
    print("Group cached tokens      ",r["stats"]["group_cached"])
    print("A cached tokens          ",r["stats"].get("A_cached"),"(None = unknown)")
    print("Group counters do not identify individual cache hits.")


def timeline():
    rows=pair()
    print("ms from A enqueue per run | TTFC measured from each enqueue")
    for arm in ["ordered","timer_guard2"]:
        r=rows[arm]
        start=r["traces"][0]["proxy_enqueue_ms"]
        print("\n",arm,"| A ACK end",r["traces"][0]["kv_ack_end_ms"]-start,"ms")
        print(" ID   B_tok   arrive  prepared  released  forward   TTFC  passed_A")
        for i,t in enumerate(r["traces"]):
            times=[t[k]-start for k in ("proxy_enqueue_ms","prepare_self_done_ms","ready_enqueue_ms","forward_start_ms")]
            print(f" {('B'+str(i) if i else 'A'):3} {r['lengths'][i-1] if i else '-':>6}",
                  *(f"{v:8}" for v in times),f"{str(a.latency(t)):>7}", "    yes" if i+1 in r["passed_seq"] else "     -")


def results(nq):
    groups=a.defaultdict(list)
    buf=io.StringIO()
    class Sink:
        def writerow(self,row):
            pass
    seeds=range(57,60) if nq else range(60,63)
    with redirect_stdout(buf):
        for seed in seeds:
            a.summarize(a.DATA/a.RUNS[seed],seed,Sink(),groups)
    print("Seeds",*seeds,"| warmups excluded | enqueue to first content")
    print("Controlled NQ texts | 500 ms | long >2048" if nq else "Eight controlled cells | 400-800 ms | long =2048")
    print("Policy             Seed SLO rates (%)       KV ok     Text ok     All %   Long ok")
    for arm in ["ordered","text_bypass","timer_sjf2","timer_sjf3","timer_guard2","timer_dynamic"]:
        phase="nq" if nq else "verify"
        rows=groups.get((phase,"all","all",arm))
        if not rows:
            continue
        def rate(data):
            return 100*sum(r[2] for r in data)/len(data)
        def count(data):
            return f"{sum(r[2] for r in data)}/{len(data)}"
        rates=[rate(groups[phase,s,"all",arm]) for s in seeds]
        aa,bb=([r for r in rows if r[0]==role] for role in "AB")
        long=[r for r in bb if r[3]>2048] if nq else [r for r in bb if r[3]==2048]
        print(f"{arm:16}",*(f"{v:6.2f}" for v in rates),f"{count(aa):>10} {count(bb):>11} {rate(rows):8.2f} {count(long):>9}")
    print("\nKV = A | Text = B | Long is a subset of B")
    if nq:
        print("Policy             Burst %   Stagger %")
        for arm in ("ordered","timer_sjf2","timer_guard2","timer_dynamic"):
            print(f"{arm:16}",*(f"{rate(groups['nq','all',m,arm]):10.2f}" for m in ("burst","stagger")))


PAGES=[("Hardware and packages",environment),("Service ports and model",services),
       ("KV injection and group counters",cache),("Paired timeline",timeline),
       ("Core verification",lambda:results(False)),("NQ generalization",lambda:results(True))]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page",type=int,choices=range(1,7))
    args=parser.parse_args()
    out=a.Path(tempfile.mkdtemp(prefix="evidence-",dir=a.DATA))
    for i,(title,render) in enumerate(PAGES,1):
        if args.page and args.page!=i:
            continue
        page=io.StringIO()
        with redirect_stdout(page):
            print(f"CacheRoute / KVBackfill    {i}/6    {title}")
            print("Captured",datetime.now().astimezone().isoformat(timespec="seconds"),
                  "| LIVE" if i<=2 else "| HISTORICAL RECORDS")
            print("-"*82)
            render()
        (out/f"page-{i}.txt").write_text(page.getvalue())
        if sys.stdout.isatty():
            print(chr(27)+"[2J"+chr(27)+"[H",end="")
        print(page.getvalue())
        if not args.page and i<6 and sys.stdin.isatty():
            input("Screenshot, then Enter for next page ... ")
    print("TEXT COPIES",out)


if __name__=="__main__":
    main()
