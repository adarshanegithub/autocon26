#!/usr/bin/env python3
"""Enable IS-IS on one plane (plane routers + facing spine uplinks), or on a
pod's leaf<->spine links once its spines are already in the domain, and record
CPU load around it. See README.md.

Usage (inside the clab VM): enable_plane.py OUTDIR PLANE ACTIVE_PODS [EXTRA_EXISTING_ROUTERS]
  PLANE: plane number, or "podN" for pod N's leaf<->spine links
  ACTIVE_PODS: comma list of pods already running IS-IS
  EXTRA_EXISTING_ROUTERS: comma list of other routers already in the domain
Writes samples.csv, conv.csv, events.json to OUTDIR.
"""
import concurrent.futures as cf
import csv, json, os, re, subprocess, sys, threading, time

OUT = sys.argv[1]
POD_MODE = sys.argv[2].startswith("pod")   # "podN": pod leaf<->spine links, spines already uplinked
ACTIVE_PODS = [int(p) for p in sys.argv[3].split(",")]
BASELINE, TAIL_AFTER_CONV, MAX_AFTER = 60, 120, 600
LAB = "clab-autocon26-"
if POD_MODE:
    POD = int(sys.argv[2][3:])
    FA = []
    SP = [f"sp{POD:02d}{s:02d}" for s in range(33, 49)]
    CHANGED = [f"le{POD:02d}{n:02d}" for n in range(1, 17)] + SP
else:
    PLANE = int(sys.argv[2])
    SPINE_NUMS = range(33 + 4 * (PLANE - 1), 37 + 4 * (PLANE - 1))
    FA = [f"fa{PLANE:02d}{n:02d}" for n in range(1, 17)]
    SP = [f"sp{p:02d}{s:02d}" for p in range(1, 5) for s in SPINE_NUMS]
    CHANGED = FA + SP
EXISTING = [f"{k}{p:02d}{n:02d}" for p in ACTIVE_PODS
            for k, rng in (("le", range(1, 17)), ("sp", range(33, 49))) for n in rng]
EXISTING += [r for r in (sys.argv[4].split(",") if len(sys.argv) > 4 else []) if r]
EXISTING = [r for r in dict.fromkeys(EXISTING) if r not in CHANGED]
DOMAIN = set(CHANGED) | set(EXISTING)
EXPECT_ROUTES = len(DOMAIN) - 1
def expect_adj(r):
    if r.startswith("fa"): return 16
    if POD_MODE: return 32 if r.startswith("sp") else 16
    if r in SP: return 32 if int(r[2:4]) in ACTIVE_PODS else 16
    return 16
POLL = CHANGED + [f"le{ACTIVE_PODS[0]:02d}01", f"sp{ACTIVE_PODS[0]:02d}48"] + \
       [f"le{p:02d}16" for p in ACTIVE_PODS[1:]]
DAEMONS = ("isisd", "zebra", "mgmtd")
HZ = os.sysconf("SC_CLK_TCK")


def sh(cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout


ids = {}
for line in sh(["docker", "ps", "--no-trunc", "--format", "{{.Names}} {{.ID}}"]).splitlines():
    name, cid = line.split()
    if name.startswith(LAB):
        ids[name[len(LAB):]] = cid
assert DOMAIN <= set(ids)
cg = {r: f"/sys/fs/cgroup/system.slice/docker-{cid}.scope" for r, cid in ids.items()}
GROUPS = {"chg": set(CHANGED), "exist": set(EXISTING)}


def cg_usage(r):
    with open(cg[r] + "/cpu.stat") as f:
        return int(f.readline().split()[1])


def group_pids():
    pids = {}
    for g, rs in GROUPS.items():
        for r in rs:
            with open(cg[r] + "/cgroup.procs") as f:
                for p in f.read().split():
                    pids[int(p)] = (g, r)
    return pids


def proc_cpu(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            s = f.read()
    except OSError:
        return None, 0
    fields = s[s.rindex(")") + 2:].split()
    return s[s.index("(") + 1:s.rindex(")")], int(fields[11]) + int(fields[12])


def host_cpu():
    with open("/proc/stat") as f:
        v = list(map(int, f.readline().split()[1:]))
    return sum(v[:8]), v[3] + v[4]


stop = threading.Event()
samples, conv, events = [], [], {}


def sampler():
    t_prev, h_prev = time.time(), host_cpu()
    cg_prev = {r: cg_usage(r) for r in ids}
    p_prev = {p: proc_cpu(p) for p in group_pids()}
    while not stop.is_set():
        time.sleep(1)
        t = time.time(); dt = t - t_prev
        h = host_cpu(); tot, idle = h[0] - h_prev[0], h[1] - h_prev[1]
        cg_now = {r: cg_usage(r) for r in ids}
        per = {r: (cg_now[r] - cg_prev[r]) / 1e6 / dt for r in ids}
        row = dict(t=t, host_busy_pct=100.0 * (tot - idle) / tot if tot else 0)
        with open("/proc/loadavg") as f:
            row["load1"] = float(f.read().split()[0])
        for g, rs in GROUPS.items():
            row[f"{g}_cores"] = sum(per[r] for r in rs)
        row["rest_cores"] = sum(v for r, v in per.items() if r not in DOMAIN)
        acc = {f"{g}_{d}": 0.0 for g in GROUPS for d in DAEMONS}
        mx = {g: 0.0 for g in GROUPS}
        p_now = {}
        for p, (g, r) in group_pids().items():
            name, ticks = proc_cpu(p); p_now[p] = (name, ticks)
            if name in DAEMONS and p in p_prev and p_prev[p][0] == name:
                c = (ticks - p_prev[p][1]) / HZ / dt
                acc[f"{g}_{name}"] += c
                if name == "isisd":
                    mx[g] = max(mx[g], c)
        row.update(acc)
        row.update({f"{g}_isisd_max1": v for g, v in mx.items()})
        samples.append(row)
        t_prev, h_prev, cg_prev, p_prev = t, h, cg_now, p_now


def check(r):
    out = sh(["docker", "exec", LAB + r, "vtysh", "-c", "show isis neighbor",
              "-c", "show ipv6 route isis json"])
    up = len(re.findall(r"\sUp\s", out))
    try:
        routes = len(json.loads(out[out.find("{"):])) if "{" in out else 0
    except json.JSONDecodeError:
        routes = -1
    return r, up, routes


def poller():
    with cf.ThreadPoolExecutor(8) as ex:
        while not stop.is_set():
            t = time.time()
            res = list(ex.map(check, POLL))
            conv.append(dict(
                t=t, t_done=time.time(), adj_up=sum(u for _, u, _ in res),
                full_adj=sum(u == expect_adj(r) for r, u, _ in res),
                full_routes=sum(n == EXPECT_ROUTES for _, _, n in res),
                routes_min=min(n for _, _, n in res), routes_max=max(n for _, _, n in res)))
            stop.wait(max(0, 5 - (time.time() - t)))


def enable(r):
    ports = range(1, 17) if (POD_MODE or r.startswith("fa")) else range(17, 33)
    args = ["docker", "exec", LAB + r, "vtysh", "-c", "configure terminal"]
    for n in ports:
        args += ["-c", f"interface eth{n:02d}", "-c", "ipv6 router isis labnet",
                 "-c", "isis network point-to-point", "-c", "exit"]
    t0 = time.time()
    p = subprocess.run(args, capture_output=True, text=True)
    out = "\n".join(l for l in (p.stdout + p.stderr).splitlines()
                    if l and "No changes found" not in l and "applied with notes" not in l)
    return dict(router=r, t0=t0, t1=time.time(), rc=p.returncode, out=out)


events.update(changed=CHANGED, existing_count=len(EXISTING), poll=POLL,
              expect_routes=EXPECT_ROUTES)
ts = threading.Thread(target=sampler); ts.start()
tp = threading.Thread(target=poller); tp.start()
events["start"] = time.time()
time.sleep(BASELINE)
events["enable_start"] = time.time()
with cf.ThreadPoolExecutor(len(CHANGED)) as ex:
    events["enable"] = list(ex.map(enable, CHANGED))
events["enable_end"] = time.time()
n_poll = len(POLL)
while time.time() < events["enable_start"] + MAX_AFTER:
    c = conv[-1] if conv else None
    if c and c["t"] > events["enable_end"] and c["full_adj"] == n_poll and c["full_routes"] == n_poll:
        events.setdefault("converged", c["t"])
        if time.time() > events["converged"] + TAIL_AFTER_CONV:
            break
    time.sleep(1)
stop.set(); ts.join(); tp.join()
events["end"] = time.time()
for fn, rows in (("samples.csv", samples), ("conv.csv", conv)):
    with open(os.path.join(OUT, fn), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
with open(os.path.join(OUT, "events.json"), "w") as f:
    json.dump(events, f, indent=1)
t0 = events["enable_start"]
print("push done +%.2f" % (events["enable_end"] - t0),
      "converged +%.1f" % (events["converged"] - t0) if "converged" in events else "NOT CONVERGED",
      "problems:", [(e["router"], e["rc"], e["out"]) for e in events["enable"] if e["rc"] or e["out"]])
