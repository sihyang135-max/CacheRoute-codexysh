"""Offline IWS score replay. No server changes. Requires openpyxl.
Use --model-dir for local DeepSeek tokenizer lengths; otherwise Excel estimates.
"""
import argparse
import collections
import csv
import hashlib
import itertools
import sys
import zipfile
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"proxy/metrics"))
from kvbackfill_profile import AuditProfile


def dataset(folder, model):
    if model:
        from transformers import AutoTokenizer
        tok = AutoTokenizer.from_pretrained(model, local_files_only=True)
    with zipfile.ZipFile(folder/"knowledge_document/CacheRoute_test_nq.zip") as archive:
        docs = {}
        for filename in archive.namelist():
            if not filename.endswith(".txt"):
                continue
            text = archive.read(filename).decode().replace("\r\n","\n").replace("\r","\n").strip()
            kid = hashlib.sha256(text.encode()).hexdigest()
            if kid != Path(filename).stem or kid in docs:
                raise ValueError(filename)
            docs[kid] = text
    book = load_workbook(folder/"CacheRoute_test_dataset.xlsx", read_only=True, data_only=True)
    it = iter(book["Sheet1"].values)
    headers = next(it)
    rows = []
    unmatched = 0
    for i, values in enumerate(it, 2):
        item = dict(zip(headers, values))
        kid = item["kdn_reference_document_id"]
        if kid not in docs:
            unmatched += 1
            continue
        q, k = int(item["question_len"]), int(item["actual_doc_len"])
        if model:
            q, k = [len(tok.encode(x, add_special_tokens=False))
                    for x in (item["user_question"], docs[kid])]
        rows.append((i,kid,q,k))
    book.close()
    print("lengths:", "retokenized" if model else "Excel estimates",
          "pairs:", len(rows), "unique documents:", len({r[1] for r in rows}),
          "unmatched rows:", unmatched)
    return rows


def service(profile, total, blocks):
    effective = blocks*256
    size = effective*profile.bytes_per_token
    text = int(1000*profile.prefill(total))
    load = int(profile.extra_ms(kvcache_size_gb=size/1e9))
    residual = int(1000*profile.prefill(total-effective))
    return text, load, residual, size


def replay(profile, q, k, bw, wait):
    # Fixed local fetch=3 ms, no active KDN link or queue, one instance.
    text, load, residual, size = service(profile, q+k+36, k//256)
    transfer = int(size/1e6/(bw/8*.825)*1000)
    return max(wait,3)+text, max(wait,transfer)+load+residual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit")
    parser.add_argument("--data", type=Path, default=ROOT/"data/CacheRoute_dataset")
    parser.add_argument("--model-dir")
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    p = AuditProfile(args.audit)
    assert replay(p,11,1031,1000,0) == (82,703), "Profile differs from rid=2"
    rows = dataset(args.data, args.model_dir)
    eligible = [r for r in rows if r[3]>=256 and sum(r[2:])+36<=4096]
    print("within B=1 fitted length and block ranges:",sum(r[3]//256<=8 and sum(r[2:])+36<=3072 for r in eligible))
    print("positive aligned blocks and in context:",len(eligible),
          "short:",sum(r[3]<256 for r in rows),"over context:",sum(sum(r[2:])+36>4096 for r in rows))
    if not eligible:
        raise ValueError("No usable pairs")
    results = []
    counts = collections.Counter()
    for bw,wait in itertools.product((1000,5000,10000,25000,100000,float("inf")),(0,100,500,2000)):
        for i,kid,q,k in eligible:
            text,kv = replay(p,q,k,bw,wait)
            choice = kv+100 < text
            counts[bw,wait] += choice
            results.append((i,kid,q,k,bw,wait,text,kv,int(choice)))
    print("scenarios:",len(counts),"KV choices:",sum(counts.values()),"/",len(results),
          "smallest KV minus text (before margin):",min(r[7]-r[6] for r in results))
    if args.csv:
        with args.csv.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow("row kid question_tokens knowledge_tokens Mbps wait_ms text_ms kv_ms chose_kv".split())
            w.writerows(results)
    # For all W>=0, X>=0: max(W,X)-max(W,3) >= -3. Thus this
    # is the best possible advantage for KV when the KDN link is idle.
    gaps = []
    for blocks in range(1,16):
        for total in range(blocks*256+36,4097):
            text,load,residual,_ = service(p,total,blocks)
            gaps.append((load+residual-text-3,blocks,total))
    print("exhaustive (block count, total length) states:",len(gaps),
          "minimum gap in ms, blocks, total:",min(gaps),
          "minimum gap within fitted ranges:",min(r for r in gaps if r[1]<=8 and r[2]<=3072))
    print("zero-margin wins under ideal transfer:",sum(g[0]<0 for g in gaps))
    for n in (1,2,4,6,8):
        text,load,residual,_ = service(p,256*n+54,n)
        print("blocks",n,"text_ms",text+3,"KV_floor_ms",load+residual)


if __name__=="__main__":
    main()
