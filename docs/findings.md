# What the drill measured

All figures come from `out/drill.json`, produced by `drill/run.py` against a
single-node kind cluster running Argo CD 2.13.2 with `selfHeal: true`. Timings
are seconds, measured by a client probing the Service at 10 requests per second
through a NodePort. Detection is that client's own SLO rule: more than 10%
errors over a trailing 10-second window.

## 1. The hand-applied hotfix never recovered the service

| Incident | Arm | Detected | Recovered | Hotfix undone after | Ever healthy |
|---|---|---|---|---|---|
| Bad config (80% error rate) | GitOps revert | 5.2 s | **21.5 s** | — | yes |
| Bad config (80% error rate) | `kubectl set env` | 9.8 s | never | **1.1 s** | no |
| Wrong dependency DNS name | GitOps revert | 7.1 s | **23.1 s** | — | yes |
| Wrong dependency DNS name | `kubectl set env` | 6.9 s | never | **1.4 s** | no |

The imperative arm is the one worth sitting with. Applying the fix by hand is
instant, which is exactly why it is reached for during an incident. But the
cluster is not the source of truth: git is, and git still described the broken
state. The controller noticed the divergence and corrected it — back to broken
— **1.1 and 1.4 seconds** after the hotfix landed, before the new pods had
even finished rolling. The probe never once saw a healthy service on that arm.

This is not a bug in Argo CD. Reverting unrequested changes is the feature, and
the feature does not have a special case for the change being an improvement.
The practical consequence is that under GitOps-with-self-heal, `kubectl` is not
a recovery tool. It only looks like one for about a second.

## 2. Detection was never the expensive part

Detection took 5.2 to 9.8 seconds across every arm, against 21.5 to 23.1
seconds to actually recover. Faster alerting would have moved total time to
recovery by at most a third, and the probe here is already generous — a
10-second window at 10 rps is tighter than most production alert rules.

The remaining two thirds is reconcile-and-roll: the controller reading git, the
Deployment producing a new ReplicaSet, and readiness gating the new pods into
the Service. That is the budget worth attacking, and none of it is observability
spend.

One deliberate intervention: the drill annotates the Application to force a
refresh instead of waiting for Argo CD's three-minute poll. Without that, every
recovery number above would have been dominated by one configuration value
rather than by the mechanism. Production numbers with default polling would be
up to three minutes worse, and that difference is a setting, not a property of
GitOps.

## 3. The bad image never reached a user

Committing `image.tag: v9-does-not-exist` produced **1,487 requests and zero
errors**. No alert fired, because there was nothing to alert on.

`maxUnavailable: 0` means the rollout will not retire a healthy pod until a
replacement is ready, and a replacement stuck in `ImagePullBackOff` never
becomes ready. The bad revision therefore took no traffic at all. The incident
was a stalled deploy, which is a real problem — it silently blocks every
subsequent release — but it is a pipeline alert, not a pager.

This is worth stating because it cuts against the intuition the other two
incidents build. Not every bad commit is an outage. Which failures reach users
depends on the rollout policy, and a deployment configured this way converts an
entire class of incident into a different and quieter class.

## What this does not measure

- **One cluster, one run per cell.** The timings are consistent in shape across
  the incident types, but they are not distributions. Treat 21.5 s and 23.1 s
  as the same number.
- **No multi-node scheduling.** A single kind node removes image pull across
  nodes, node pressure, and zone-aware rollout, all of which add to recovery in
  a real cluster.
- **`selfHeal: true` throughout.** With self-heal off, the imperative arm would
  have recovered and then drifted silently, which is the other failure mode and
  a different experiment.
- **The probe is the detector.** A real alert would add scrape interval and
  alertmanager group wait, typically tens of seconds, on top of the detection
  figures here.
