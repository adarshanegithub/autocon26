#!/usr/bin/env python3
"""Enable IS-IS on one pod's leaf<->spine links and record CPU load around it.

For a pod whose spines are not yet in the IS-IS domain (no plane links), so
each router should reach 16 adjacencies and 31 routes. See README.md.

Usage (inside the clab VM): enable_pod.py OUTDIR POD
Writes samples.csv, conv.csv, events.json to OUTDIR.
"""
import concurrent.futures as cf
import json, os, re, subprocess, sys, threading, time

OUT = sys.argv[1]
POD = int(sys.argv[2])
BASELINE = 60
TAIL_AFTER_CONV = 120
MAX_AFTER = 600
LAB = "clab-autocon26-"
LEAVES = [f"le{POD:02d}{n:02d}" for n in range(1, 17)]
SPINES = [f"sp{POD:02d}{n:02d}" for n in range(33, 49)]
POD1 = LEAVES + SPINES
DAEMONS = ("isisd", "zebra", "mgmtd", "bgpd", "staticd", "watchfrr")
HZ = os.sysconf("SC_CLK_TCK")
NCPU = os.cpu_count()


def sh(cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout


ids = {}
for line in sh(["docker", "ps", "--no-trunc", "--format", "{{.Names}} {{.ID}}"]).splitlines():
    name, cid = line.split()
    if name.startswith(LAB):
        ids[name[len(LAB):]] = cid
assert all(r in ids for r in POD1), "pod 1 containers missing"
cg = {r: f"/sys/fs/cgroup/system.slice/docker-{cid}.scope" for r, cid in ids.items()}


def cg_usage(r):
    with open(cg[r] + "/cpu.stat") as f:
        return int(f.readline().split()[1])  # usage_usec


def pod1_pids():
    pids = {}
    for r in POD1:
        with open(cg[r] + "/cgroup.procs") as f:
            for p in f.read().split():
                pids[int(p)] = r
    return pids


def proc_cpu(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            s = f.read()
    except OSError:
        return None, 0
    name = s[s.index("(") + 1:s.rindex(")")]
    fields = s[s.rindex(")") + 2:].split()
    return name, int(fields[11]) + int(fields[12])  # utime + stime ticks


def host_cpu():
    with open("/proc/stat") as f:
        v = list(map(int, f.readline().split()[1:]))
    idle = v[3] + v[4]
    return sum(v[:8]), idle


stop = threading.Event()
samples = []
events = {}


def sampler():
    pids = pod1_pids()
    t_prev = time.time()
    h_prev = host_cpu()
    cg_prev = {r: cg_usage(r) for r in ids}
    p_prev = {p: proc_cpu(p) for p in pids}
    while not stop.is_set():
        time.sleep(1)
        t = time.time()
        dt = t - t_prev
        h = host_cpu()
        tot, idle = h[0] - h_prev[0], h[1] - h_prev[1]
        busy = 100.0 * (tot - idle) / tot if tot else 0
        cg_now = {r: cg_usage(r) for r in ids}
        per = {r: (cg_now[r] - cg_prev[r]) / 1e6 / dt for r in ids}
        pod1 = sum(per[r] for r in POD1)
        other = sum(v for r, v in per.items() if r not in POD1)
        pids = pod1_pids()
        dmn = {d: 0.0 for d in DAEMONS}
        isisd_max = 0.0
        p_now = {}
        for p in pids:
            name, ticks = proc_cpu(p)
            p_now[p] = (name, ticks)
            if name in dmn and p in p_prev and p_prev[p][0] == name:
                c = (ticks - p_prev[p][1]) / HZ / dt
                dmn[name] += c
                if name == "isisd":
                    isisd_max = max(isisd_max, c)
        with open("/proc/loadavg") as f:
            la = float(f.read().split()[0])
        samples.append(dict(t=t, host_busy_pct=busy, load1=la, pod_cores=pod1,
                            other_cores=other, isisd_max_router_cores=isisd_max,
                            **{f"{d}_cores": v for d, v in dmn.items()}))
        t_prev, h_prev, cg_prev, p_prev = t, h, cg_now, p_now


conv = []


def check(r):
    out = sh(["docker", "exec", LAB + r, "vtysh", "-c", "show isis neighbor",
              "-c", "show ipv6 route isis json"])
    up = len(re.findall(r"\sUp\s", out))
    j = out[out.find("{"):] if "{" in out else "{}"
    try:
        routes = len(json.loads(j))
    except json.JSONDecodeError:
        routes = -1
    return r, up, routes


def poller():
    with cf.ThreadPoolExecutor(8) as ex:
        while not stop.is_set():
            t = time.time()
            res = list(ex.map(check, POD1))
            ups = [u for _, u, _ in res]
            rts = [n for _, _, n in res]
            conv.append(dict(t=t, adj_up=sum(ups), routers_full_adj=sum(u == 16 for u in ups),
                             routes_min=min(rts), routes_total=sum(rts),
                             routers_full_routes=sum(n == 31 for n in rts)))
            stop.wait(max(0, 5 - (time.time() - t)))


def enable(r):
    args = ["docker", "exec", LAB + r, "vtysh", "-c", "configure terminal"]
    for n in range(1, 17):
        args += ["-c", f"interface eth{n:02d}", "-c", "ipv6 router isis labnet",
                 "-c", "isis network point-to-point", "-c", "exit"]
    t0 = time.time()
    p = subprocess.run(args, capture_output=True, text=True)
    return r, t0, time.time(), p.returncode, (p.stdout + p.stderr).strip()


ts = threading.Thread(target=sampler); ts.start()
tp = threading.Thread(target=poller); tp.start()
events["start"] = time.time()
time.sleep(BASELINE)

events["enable_start"] = time.time()
with cf.ThreadPoolExecutor(32) as ex:
    res = list(ex.map(enable, POD1))
events["enable_end"] = time.time()
events["enable"] = [dict(router=r, t0=a, t1=b, rc=rc, out=o) for r, a, b, rc, o in res]

deadline = events["enable_start"] + MAX_AFTER
while time.time() < deadline:
    c = conv[-1] if conv else None
    if c and c["t"] > events["enable_end"] and c["routers_full_adj"] == 32 and c["routers_full_routes"] == 32:
        events.setdefault("converged", c["t"])
        if time.time() > events["converged"] + TAIL_AFTER_CONV:
            break
    time.sleep(1)
stop.set(); ts.join(); tp.join()
events["end"] = time.time()

import csv
for fn, rows in (("samples.csv", samples), ("conv.csv", conv)):
    with open(os.path.join(OUT, fn), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)
with open(os.path.join(OUT, "events.json"), "w") as f:
    json.dump(events, f, indent=1)
print(json.dumps({k: v for k, v in events.items() if k != "enable"}),
      "errors:", [e for e in events["enable"] if e["rc"] or e["out"]])
