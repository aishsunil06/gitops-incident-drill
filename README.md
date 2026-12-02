# GitOps Incident Drill

How long does it actually take to recover a Kubernetes service, and does it
matter whether the fix goes through git or through `kubectl`?

This repository breaks a running service on purpose, three different ways, and
times two recovery paths against each break. Everything is measured from a
client's point of view — a probe hitting the Service at 10 requests per second
— because "the controller reports Healthy" and "customers can check out" are
different claims.

**The headline:** with Argo CD self-heal on, a hotfix applied with `kubectl`
was reverted by the controller in **1.1 seconds** and the service never became
healthy at all. The only recovery that held was the one that went through git,
at **21.5 seconds**. Meanwhile a deliberately broken image produced **1,487
requests and zero errors**, because the rollout policy refused to retire a
healthy pod for one that would never be ready.

Full numbers and caveats: [`docs/findings.md`](docs/findings.md).

## The three incidents

| Incident | How it is injected | What breaks |
|---|---|---|
| `config-error-rate` | `faults.errorRate: 0.8` committed to `values.yaml` | 80% of checkouts answer 500 |
| `dns-misroute` | `inventoryHost` pointed at a namespace that does not exist | CoreDNS returns NXDOMAIN; checkout's dependency call fails |
| `bad-image` | `image.tag: v9-does-not-exist` | New pods never pull; the rollout stalls |

The DNS incident is a genuine resolver failure against the cluster's real
CoreDNS, not a mocked error — the service resolves `inventoryHost` on every
checkout, so changing that name in git changes what the resolver is asked.

## The two recovery arms

- **GitOps** — `git revert` the offending commit and push. The controller
  reconciles. Reverting forward rather than force-pushing, because that is what
  teams do and it costs an extra reconcile that a force-push would not.
- **Imperative** — change the live object with `kubectl set env`. Faster to
  apply, and with `selfHeal: true` it does not stay applied. The drill times
  both how long the client saw a working service (it did not) and how long
  until the controller put the broken value back.

## What is in here

```
app/                 checkout-api: the service under test, Go, ~7 MB image
inventory/           its downstream, so there is a DNS name worth breaking
charts/checkout-api/ the Helm chart; editing values.yaml and committing IS the deploy
clusters/drill/      Argo CD Application + AppProject, and the in-cluster git server
ansible/             bootstrap.yml: builds the whole environment, idempotently
drill/               the experiment: probe, git driver, kubectl driver, runner
docs/findings.md     the numbers and what they do not cover
out/                 drill.json, the raw results
```

## Running it

Requires Docker and Python 3.11+. Ansible builds everything else.

```bash
ansible-playbook -i ansible/inventory.ini ansible/bootstrap.yml
```

The playbook installs kind and helm, creates the cluster, builds and loads the
four images, installs Argo CD, and applies the manifests. It is idempotent: a
second run reports `changed=0`. It prints the node address to use next.

```bash
./scripts/seed-desired-state.sh <node-ip>     # push the chart Argo CD tracks
python3 drill/run.py --node-ip <node-ip>      # run the drill, ~12 minutes
```

Results land in `out/drill.json` and a summary table prints at the end.

To watch it by hand instead:

```bash
kubectl -n argocd get app checkout -w
curl -X POST http://<node-ip>:30080/checkout
curl  http://<node-ip>:30080/metrics
```

## Notes on the setup

- **Argo CD core install.** No UI, no Dex, no server component — the
  application controller and repo server are the parts under test, and the
  rest is weight on a two-core box.
- **The git server runs inside the cluster** with anonymous push enabled. That
  is safe only because the cluster is a throwaway kind node with no ingress,
  and it is what lets the drill script commits without an auth dance. It is
  called out in `gitserver/Dockerfile` too.
- **Polling is short-circuited.** The drill forces an Application refresh
  rather than waiting out Argo CD's three-minute default poll, so the numbers
  measure reconcile-and-roll instead of one configuration value. See
  `docs/findings.md`.
