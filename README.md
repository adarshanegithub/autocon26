# autocon26: 192-router FRR fabric in containerlab

A multi-plane Clos fabric built from FRRouting containers. It has four pods
(16 leaves and 16 spines each) and four fabric planes (16 routers each), 192
routers and 2,048 links in all. Every router config, and the containerlab
topology, is generated from templates by two Python scripts.

The fabric currently runs **IS-IS (level 2, IPv6) on every link**: each router
learns a route to all 191 other loopbacks, with up to 16-way ECMP between pods.
The [isis-rollout/](isis-rollout/) folder records how IS-IS was turned on, one
pod or plane at a time, with CPU and convergence measurements for each step.

## Topology

```
              plane 1          plane 2          plane 3          plane 4
            fa0101-0116      fa0201-0216      fa0301-0316      fa0401-0416
                 |                |                |                |
   spines 33-36 -+   spines 37-40 +   spines 41-44 +   spines 45-48 +   (in every pod)
                 |                |                |                |
   pod N:   spNN33 ... spNN48   (16 spines)
                 \  full mesh  /
   pod N:   leNN01 ... leNN16   (16 leaves)
```

- **Inside a pod**, every leaf connects to every spine: 256 links per pod.
  Leaf eth01-16 go to spines 33-48, and spine eth01-16 go to leaves 01-16.
- **Pod to plane**: each spine belongs to one plane. Spines 33-36 go to plane
  1, 37-40 to plane 2, 41-44 to plane 3, and 45-48 to plane 4. Spine eth17-32
  go to that plane's routers 01-16. On each plane router, pod 1 uses eth01-04,
  pod 2 eth05-08, pod 3 eth09-12 and pod 4 eth13-16. That makes 256 links per
  plane.
- **Totals**: 64 leaves, 64 spines, 64 plane routers. There are 1,024
  leaf-spine links and 1,024 spine-plane links.

All nodes run `quay.io/frrouting/frr:master` as containerlab `linux` nodes.

## Numbering

Everything counts from 1, and single digits are padded to two characters.
The full rules are in [numbering.txt](numbering.txt).

| | name | loopback IPv4 | loopback IPv6 | IS-IS NET |
|---|---|---|---|---|
| leaf | `le<pod><01-16>` | `10.10.<pod>.<n>/32` | `3fff:10:10:<pod><n>::<pod><n>/128` | `49.0001.0010.0010.<pod><n>.00` |
| spine | `sp<pod><33-48>` | `10.10.<pod>.<n>/32` | `3fff:10:10:<pod><n>::<pod><n>/128` | `49.0001.0010.0010.<pod><n>.00` |
| plane | `fa<plane><01-16>` | `10.11.<plane>.<n>/32` | `3fff:11:11:<plane><n>::<plane><n>/128` | `49.0001.0011.0011.<plane><n>.00` |

For example, le0316 has loopback `3fff:10:10:316::316`.

| link | subnet |
|---|---|
| leaf - spine | `3fff:1:<spine>:<leaf>::/64`, host part = local router number |
| spine - plane | `3fff:2:<spine>:<plane router>::/64`, host part = local router number |
| management | `10.99.0.0/16`, `3fff:99:99::/48` |

Fabric links are IPv6 only; IPv4 is configured on the loopbacks only.

## Routing

All routers share the configuration from the templates:

- `router isis labnet`, `is-type level-2-only`, one area (`49.0001`)
- `advertise-passive-only`: only the loopbacks are advertised, not link
  subnets
- every fabric interface has `ipv6 router isis labnet` and
  `isis network point-to-point`; the loopback is `isis passive`. Plane
  router loopbacks also have `ip router isis labnet` (IPv4); pod router
  loopbacks don't.
- timers: `spf-interval 5`, `lsp-gen-interval 5`,
  `spf-delay-ietf init-delay 100 short-delay 500 long-delay 5000 holddown 10000 time-to-learn 1000`

[daemons.txt](daemons.txt) enables zebra, mgmtd, isisd and bgpd. The configs
don't use BGP yet.

## Repository layout

| path | what it is |
|---|---|
| `templates/pod/leaf-template.conf`, `spine-template.conf` | FRR config templates for pod routers |
| `templates/plane/plane-template.conf` | FRR config template for plane routers |
| `templates/pod/pod-template.yaml` | containerlab nodes and links for one pod |
| `make_pods.py` | fills the config templates, writing `pods/podNN/*.conf` and `planes/planeNN/*.conf` |
| `make_topology.py` | writes `lab/fabric.clab.yml` from the pod template and the plane list |
| `pods/`, `planes/` | generated router configs (committed) |
| `lab/fabric.clab.yml` | generated containerlab topology (committed) |
| `daemons.txt`, `vtysh.conf` | FRR daemon list and vtysh settings, bound into every node |
| `numbering.txt` | the naming and addressing scheme |
| `isis-rollout/` | staged IS-IS rollout: scripts, measurements and results |

The config templates use placeholders: `tt` is the pod or plane number, `qq`
the router number, `pp` the plane a spine uplinks to, and `s1`-`s4` a plane's
spine numbers. The docstrings in `make_pods.py` and `make_topology.py`
describe them in full.

## Build and deploy

The generated files are committed, so you can deploy without running the
scripts. After changing a template, regenerate both:

```sh
python3 make_pods.py       # pods/ and planes/ configs
python3 make_topology.py   # lab/fabric.clab.yml
```

Deploy from the `lab/` folder, because the bind paths in the topology are
relative to it:

```sh
cd lab
sudo containerlab deploy -t fabric.clab.yml
sudo containerlab destroy -t fabric.clab.yml   # when finished
```

The lab has been run in an OrbStack Linux VM with 8 vCPUs and 12 GB of RAM.
With all 192 routers up and IS-IS on every link, it uses about 9 GB of memory,
and the VM is about 17% busy at idle.

## Checking the fabric

The routers have no SSH, so open a shell with `docker exec`. The containers are
named `clab-autocon26-<router>`:

```sh
docker exec -it clab-autocon26-le0101 vtysh   # FRR CLI
docker exec -it clab-autocon26-le0101 bash    # Linux shell
```

```
show isis neighbor          ! 16 on leaves and plane routers, 32 on spines
show isis database          ! 192 LSPs
show ipv6 route isis        ! 191 loopback routes
show ipv6 route 3fff:10:10:416::416
```

```sh
ping -I 3fff:10:10:101::101 3fff:10:10:416::416
traceroute -6 -s 3fff:10:10:101::101 3fff:10:10:416::416   # leaf, spine, plane, spine, leaf
```

## IS-IS rollout results

IS-IS was turned on across the running lab in eight steps: pods 1-3, planes
1-4, then pod 4. CPU and convergence were recorded at each step. In short:

- every step converged within about 15 s
- steps that join an existing domain run the VM above 80% for about 2 s
- a second route-calculation wave about 6 s later grows with the size of the
  domain (from 1.1 to 3.7 cores)
- no single router's isisd went above 0.14 cores

The full results, caveats and the commands to repeat the rollout are in
[isis-rollout/README.md](isis-rollout/README.md).
