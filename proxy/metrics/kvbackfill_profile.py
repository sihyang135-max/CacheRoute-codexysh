"""Opt-in B=1 IWS service profile for the isolated DeepSeek-7B experiment.

Run this file directly with the audit directory for a read-only check. Set
KVBACKFILL_AUDIT_DIR only on a new Proxy process to use the checked estimates.
The L2 term is effective additional TTFT, not an isolated Redis command time.
"""
import argparse
import json
import math
from pathlib import Path


def require(condition, hint):
    if not condition:
        raise ValueError(hint)


class AuditProfile:
    def __init__(self, folder):
        def read(name):
            return json.loads((Path(folder) / (name + ".json")).read_text())

        run = read("run")
        local = read("local")
        text = read("text")
        cold = read("cold")
        decode = read("decode")
        require(run["model"][0]["id"] == "deepseek-7b", "Wrong model")
        require(local["assumed_chunk_tokens"] == 256 and local["bytes_per_token"] == 57344,
                "Unexpected KV layout")
        require(all(cold["valid"][str(n)] >= 3 for n in (1, 2, 4, 6, 8)), "Insufficient cold samples")
        self.bytes_per_token = local["bytes_per_token"]
        self.line = text["long_seconds"]
        self.anchors = sorted((int(k), v) for k, v in text["short_ms"].items())
        self.tpot = decode["seconds_per_token_fit"]
        self.load = cold["effective_ms_per_decimal_GB"]
        require([k for k, _ in self.anchors] == [16, 32, 96, 128, 256, 320, 345], "Missing short anchors")
        for params in (self.line, self.tpot, self.load):
            require(all(math.isfinite(params[k]) for k in ("slope", "intercept")), "Invalid fit")
        require(self.line["slope"] > 0 and self.load["slope"] > 0, "Invalid slope")
        require(all(math.isfinite(v) and v > 0 for _, v in self.anchors), "Invalid anchor")
        self.validation = text["checks_ms"]
        self.cold_error = cold["held_out_error_ms"]

    def prefill(self, length, bs=1):
        require(bs == 1 and length > 0, "Only measured for B=1")
        if length <= self.anchors[0][0]:
            return self.anchors[0][1] / 1000
        for (l, a), (r, b) in zip(self.anchors, self.anchors[1:]):
            if length <= r:
                return (a + (b - a) * (length - l) / (r - l)) / 1000
        return max(0., self.line["slope"] * length + self.line["intercept"])

    def decode(self, length, bs=1):
        require(bs == 1, "Only measured for B=1")
        return max(0., self.tpot["slope"] * length + self.tpot["intercept"])

    def extra_ms(self, *, kvcache_size_gb):
        if kvcache_size_gb <= 0:
            return 0.
        return max(0., self.load["slope"] * kvcache_size_gb + self.load["intercept"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder")
    p = AuditProfile(parser.parse_args().folder)
    for length, sample in p.validation.items():
        predicted = 1000 * p.prefill(int(length))
        require(abs(predicted - sample["predicted"]) < 1e-5, "Audit prediction mismatch")
        print(f"{length} tokens: predicted {predicted:.2f}, measured {sample['actual']:.2f} ms")
    print(f"4-block L2 held-out error: {p.cold_error:.2f} ms")
    # Replay rid=1 with no waiting, unchanged 3 ms overhead, fallback bandwidth,
    # utilization and margin. The actual Proxy continues to use live link inputs.
    size = 1024 * p.bytes_per_token
    text = 3 + int(1000 * p.prefill(1078))
    transfer = int(size / 1e6 / (1000 / 8 * .825) * 1000)
    load = int(p.extra_ms(kvcache_size_gb=size / 1e9))
    residual = int(1000 * p.prefill(54))
    kv = transfer + load + residual
    print(dict(text_ms=text, transfer_ms=transfer, load_ms=load, residual_ms=residual,
               kv_ms=kv, margin_ms=100, choice="kvcache" if kv+100 < text else "text"))
    print("Offline only. Proxy unchanged.")
