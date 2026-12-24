"""Guarded cold replay for the isolated single-engine KVBackfill container.
Default is read-only. --restart restarts only the explicitly supplied processes.
Keep the workload idle. Never use this on a shared service.
"""
import argparse
import collections
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import kvbackfill_iws_audit as audit


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def inspect_pid(pid, name, action, expected):
    p = Path("/proc") / str(pid)
    args = (p/"cmdline").read_bytes().rstrip(b"\0").decode().split("\0")
    require(pid > 1 and p.stat().st_uid == os.getuid(), "Unexpected owner or PID")
    require(args[1:3] == ["/opt/venv/bin/"+name, action], f"PID {pid} is not {name} {action}")
    for key, value in expected.items():
        require(key in args and args[args.index(key)+1] == value, f"Unexpected {name} {key}")
    return args


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")",1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def wait_for(check, timeout, label, proc=None):
    end = time.monotonic()+timeout
    while time.monotonic()<end:
        if proc and proc.poll() is not None:
            raise RuntimeError(f"{label} exited, see log")
        if check():
            return
        time.sleep(1)
    raise RuntimeError("Timeout: "+label)


def ready(port, path):
    try:
        req = audit.cal.request.Request(f"http://127.0.0.1:{port}{path}")
        with audit.cal.HTTP.open(req, timeout=3) as r:
            body = r.read()
        return port!=8000 or [m["id"] for m in json.loads(body)["data"]]==[audit.MODEL]
    except (OSError, ValueError, KeyError):
        return False


def validate(folder):
    require(not (folder/"cold.jsonl").exists(), "Already replayed this set")
    info = json.loads((folder/"local.json").read_text())
    require(info["assumed_chunk_tokens"]==256 and info["bytes_per_token"]==57344, "Unexpected layout")
    rows=[json.loads(x) for x in (folder/"seeds.jsonl").read_text().splitlines()]
    require(collections.Counter(r["blocks"] for r in rows)==collections.Counter(audit.SIZES*5),
            "Expected five records per size")
    require(len({r["seed"] for r in rows})==25 and
            all(r["length"]==256*r["blocks"]+54 for r in rows), "Bad lengths or repeated seeds")


def main():

    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--lm",type=int,required=True)
    parser.add_argument("--llm",type=int,required=True)
    parser.add_argument("--restart",action="store_true")
    args=parser.parse_args()
    import redis
    folder=args.folder.resolve()
    validate(folder)
    require(Path("/.dockerenv").exists() and os.environ.get("CACHEROUTE_RUNTIME_PROFILE")=="v1",
            "Run inside the isolated v1 Docker container after sourcing activate_v1.sh")
    lm=inspect_pid(args.lm,"lmcache","server",{"--port":"5555","--chunk-size":"256","--l1-size-gb":"8"})
    llm=inspect_pid(args.llm,"vllm","serve",{"--port":"8000","--served-model-name":audit.MODEL,
                                            "--tensor-parallel-size":"1"})
    require("DeepSeek-R1-Distill-Qwen-7B" in llm[3] and "LMCacheMPConnector" in " ".join(llm),
            "Unexpected model or connector")
    adapter=json.loads(lm[lm.index("--l2-adapter")+1])
    require(adapter.get("host")=="127.0.0.1" and adapter.get("port")==6379,"Unexpected L2")
    client=redis.Redis(host="127.0.0.1",port=6379,socket_timeout=5)
    def state():
        return dict(run=client.info("server")["run_id"],keys=client.dbsize(),
                    evicted=client.info("stats")["evicted_keys"])
    before=state()
    print("Redis before",before)
    require(before["keys"]>0 and ready(8000,"/v1/models") and ready(8080,"/metrics"),"Services not ready")
    for _ in range(2):
        lines=audit.cal.fetch("/metrics").splitlines()
        for name in ("vllm:num_requests_running","vllm:num_requests_waiting"):
            values=[float(l.split()[-1]) for l in lines if l.startswith((name+"{",name+" "))]
            require(values and not any(values),"Busy engine or missing gauge: "+name)
        time.sleep(1)
    print("Preflight OK")
    if not args.restart:
        return
    logdir=folder/("restart-"+str(time.time_ns()))
    logdir.mkdir()
    print("Logs",logdir)
    def stop(pid,argv):
        require(Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").decode().split("\0")==argv,
                "Command changed before stop")
        os.kill(pid,signal.SIGTERM)
        wait_for(lambda: not alive(pid),120,f"shutdown PID {pid}")
    def start(argv,name,port,url,timeout):
        path=logdir/(name+".log")
        with path.open("w") as log:
            p=subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                               env=dict(os.environ,CUDA_VISIBLE_DEVICES="0"),start_new_session=True)
        print(name,"PID",p.pid)
        try:
            wait_for(lambda: ready(port,url),timeout,name,p)
        except Exception:
            print(path.read_text(errors="replace")[-2000:])
            raise
    stop(args.llm,llm)
    stop(args.lm,lm)
    start(lm,"lmcache",8080,"/metrics",120)
    start(llm,"vllm",8000,"/v1/models",600)
    now=state()
    require(now==before,"Redis state changed during restart; examine before replay")
    print("Both services ready; Redis retained. Replaying 25 prefixes.")
    try:
        audit.cold(folder)
    finally:
        after=state()
        print("Redis after",after)
        text,_=audit.call(8080,"/metrics")
        (logdir/"l2.txt").write_text("\n".join(l for l in text.splitlines()
            if l.startswith("lmcache_mp_l2_") and "_bucket" not in l))
        if before["evicted"]!=after["evicted"]:
            print("Evictions during replay; check rejected samples before interpreting results.")


if __name__=="__main__":
    main()
