import json
import os
import statistics
import time

from scanner import scan


def pct(v, p):
    s = sorted(v)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def main():
    files = []
    for cat in sorted(os.listdir("corpus")):
        for fn in sorted(os.listdir(os.path.join("corpus", cat))):
            files.append((cat, fn, os.path.join("corpus", cat, fn)))

    for _, fn, path in files[:20]:
        scan(fn, open(path, "rb").read())

    by_cat = {}
    total_cpu = 0.0
    for cat, fn, path in files:
        data = open(path, "rb").read()
        c0, w0 = time.process_time(), time.perf_counter()
        r = scan(fn, data)
        cpu = (time.process_time() - c0) * 1000
        wall = (time.perf_counter() - w0) * 1000
        total_cpu += cpu
        d = by_cat.setdefault(cat, {"cpu": [], "wall": [], "bytes": [], "verdicts": {}, "reasons": {}})
        d["cpu"].append(cpu)
        d["wall"].append(wall)
        d["bytes"].append(len(data))
        d["verdicts"][r["verdict"]] = d["verdicts"].get(r["verdict"], 0) + 1
        key = r.get("reason") or ",".join(sorted({f.split("=")[0].split("@")[0] for f in r["findings"]})) or "-"
        d["reasons"][key] = d["reasons"].get(key, 0) + 1

    out = {}
    all_cpu = []
    clean_cpu = []
    for cat, d in by_cat.items():
        all_cpu += d["cpu"]
        if cat.startswith("clean_"):
            clean_cpu += d["cpu"]
        out[cat] = {
            "files": len(d["cpu"]),
            "avg_kb": round(statistics.mean(d["bytes"]) / 1024, 1),
            "cpu_ms_p50": round(pct(d["cpu"], 50), 2),
            "cpu_ms_p99": round(pct(d["cpu"], 99), 2),
            "cpu_ms_max": round(max(d["cpu"]), 2),
            "verdicts": d["verdicts"],
            "reasons": d["reasons"],
        }
    summary = {
        "files": len(all_cpu),
        "cpu_ms_mean_all": round(statistics.mean(all_cpu), 2),
        "cpu_ms_p50_all": round(pct(all_cpu, 50), 2),
        "cpu_ms_p99_all": round(pct(all_cpu, 99), 2),
        "cpu_ms_mean_clean": round(statistics.mean(clean_cpu), 2),
        "cpu_ms_p99_clean": round(pct(clean_cpu, 99), 2),
    }
    res = {"summary": summary, "by_category": out}
    print(json.dumps(res, indent=1))
    json.dump(res, open("result_scanner.json", "w"), indent=1)


if __name__ == "__main__":
    main()
