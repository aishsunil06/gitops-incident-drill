"""Run the incident drill and write out/drill.json.

For each incident type, two recovery arms are timed against the same fault:

  gitops      -- revert the offending commit and let the controller reconcile
  imperative  -- change the live object with kubectl, which is faster to apply
                 and, with self-heal on, does not stay applied

The question is not which is faster to type. It is what the clock reads when
the service is actually and durably serving again.
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import cluster
import gitops
from probe import Probe

DEPLOY = "checkout"
GOOD_HOST = "checkout-inventory.default.svc.cluster.local"
BAD_HOST = "checkout-inventory.wrong-namespace.svc.cluster.local"


@dataclass
class DrillResult:
    incident: str
    arm: str
    detected_s: float | None
    action_issued_s: float | None
    recovered_s: float | None
    durable_s: float | None
    # Seconds from the hand fix being applied to the controller putting the
    # broken value back into the live object. None if it was left alone.
    spec_reverted_s: float | None
    ever_healthy: bool
    impact: dict
    notes: str = ""


def settle(probe: Probe, label: str, timeout: float = 180) -> None:
    """Wait for a clean baseline, so one incident does not leak into the next."""
    t = probe.wait_for(probe.is_healthy, timeout=timeout)
    if t is None:
        raise RuntimeError(f"service never returned to baseline before {label}")


def run_gitops_arm(probe: Probe, repo: gitops.DesiredState, incident: str) -> DrillResult:
    settle(probe, f"{incident}/gitops")
    t0 = time.time()

    if incident == "config-error-rate":
        repo.set_value("faults.errorRate", "0.8")
        msg = "Raise checkout error budget burn (bad config)"
    elif incident == "dns-misroute":
        repo.set_value("inventoryHost", BAD_HOST)
        msg = "Point checkout at inventory in the wrong namespace"
    elif incident == "bad-image":
        repo.set_value("image.tag", "v9-does-not-exist")
        msg = "Deploy checkout v9 (image does not exist)"
    else:
        raise ValueError(incident)

    bad_sha = repo.commit_push(msg)
    cluster.refresh_app()

    detected = probe.wait_for(probe.is_breaching, timeout=150)
    t_detect = time.time()

    if detected is None:
        # Not every bad commit reaches a user. A rollout that refuses to retire
        # a healthy pod is a stalled deploy, not an outage, and the drill says
        # so rather than inventing an impact number.
        impact = probe.slice_stats(t0, time.time())
        repo.revert_push(bad_sha, f"Revert: {msg}")
        cluster.refresh_app()
        cluster.wait_app(lambda s, h, r: s == "Synced" and h == "Healthy", timeout=240)
        return DrillResult(incident, "gitops", None, None, None, None, None, True, impact,
                           notes="no user-visible failure; the bad revision never took traffic")

    action = round(t_detect - t0, 2)
    repo.revert_push(bad_sha, f"Revert: {msg}")
    cluster.refresh_app()

    recovered = probe.wait_for(probe.is_healthy, timeout=240)
    t_rec = time.time()
    # Durability check: stay quiet and confirm nothing pulls the fix back out.
    time.sleep(30)
    durable = probe.is_healthy()

    return DrillResult(
        incident=incident, arm="gitops",
        detected_s=round(t_detect - t0, 2),
        action_issued_s=action,
        recovered_s=round(t_rec - t0, 2) if recovered is not None else None,
        durable_s=30.0 if durable else None,
        spec_reverted_s=None,
        ever_healthy=recovered is not None,
        impact=probe.slice_stats(t0, t_rec),
    )


def run_imperative_arm(probe: Probe, repo: gitops.DesiredState, incident: str) -> DrillResult:
    """Break it through git, fix it by hand, then watch what the controller does."""
    settle(probe, f"{incident}/imperative")
    t0 = time.time()

    if incident == "config-error-rate":
        repo.set_value("faults.errorRate", "0.8")
        bad_sha = repo.commit_push("Raise checkout error budget burn (bad config)")
        fix_var, fix_value = "FAULT_ERROR_RATE", "0"
    elif incident == "dns-misroute":
        repo.set_value("inventoryHost", BAD_HOST)
        bad_sha = repo.commit_push("Point checkout at inventory in the wrong namespace")
        fix_var, fix_value = "INVENTORY_HOST", GOOD_HOST
    else:
        raise ValueError(f"{incident} has no meaningful hand fix")

    def hotfix() -> None:
        """The change an engineer makes at 3am: edit the live object."""
        cluster.set_env(DEPLOY, fix_var, fix_value)

    cluster.refresh_app()
    detected = probe.wait_for(probe.is_breaching, timeout=150)
    t_detect = time.time()
    if detected is None:
        return DrillResult(incident, "imperative", None, None, None, None, None, True,
                           probe.slice_stats(t0, time.time()),
                           notes="fault never surfaced to the client")

    hotfix()
    t_action = time.time()

    # Two clocks run from here, and they disagree, which is the point.
    #
    #   ever_healthy    -- did the client ever see a working service?
    #   spec_reverted_s -- how long before the controller put the broken value
    #                      back, because git was never told about the fix?
    #
    # Reading only the first makes the hand fix look like a recovery.
    bad_value = "0.8" if incident == "config-error-rate" else BAD_HOST
    env_var = "FAULT_ERROR_RATE" if incident == "config-error-rate" else "INVENTORY_HOST"

    recovered, reverted_at, ever_healthy = None, None, False
    deadline = t_action + 240
    while time.time() < deadline:
        if not ever_healthy and probe.is_healthy():
            ever_healthy = True
            recovered = round(time.time() - t0, 2)
        if cluster.running_env(DEPLOY, env_var) == bad_value:
            reverted_at = round(time.time() - t_action, 2)
            break
        time.sleep(0.5)

    # Leave the cluster as it was found.
    repo.revert_push(bad_sha, "Revert the injected fault")
    cluster.refresh_app()
    probe.wait_for(probe.is_healthy, timeout=240)

    return DrillResult(
        incident=incident, arm="imperative",
        detected_s=round(t_detect - t0, 2),
        action_issued_s=round(t_action - t0, 2),
        recovered_s=recovered,
        durable_s=None,
        spec_reverted_s=reverted_at,
        ever_healthy=ever_healthy,
        impact=probe.slice_stats(t0, time.time()),
        notes=("the hand fix was undone by the controller: git still described the broken "
               "state, so reconciling to git meant reinstating the incident"
               if reverted_at is not None else "hand fix survived 240s"),
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--node-ip", required=True)
    ap.add_argument("--node-port", default="30080")
    ap.add_argument("--git-port", default="30418")
    ap.add_argument("--workdir", default="/tmp/drill-desired")
    ap.add_argument("--out", default="out/drill.json")
    ap.add_argument("--rate", type=float, default=10.0)
    ap.add_argument("--incidents", default="config-error-rate,dns-misroute,bad-image")
    a = ap.parse_args()

    repo = gitops.DesiredState(
        f"git://{a.node_ip}:{a.git_port}/drill.git", Path(a.workdir))
    repo.clone()

    probe = Probe(url=f"http://{a.node_ip}:{a.node_port}/checkout", rate_per_second=a.rate)
    probe.start()
    print("warming up probe...", flush=True)
    settle(probe, "start")

    results: list[DrillResult] = []
    try:
        for incident in [i.strip() for i in a.incidents.split(",") if i.strip()]:
            print(f"\n=== {incident} / gitops ===", flush=True)
            r = run_gitops_arm(probe, repo, incident)
            results.append(r)
            print(json.dumps(asdict(r), indent=2), flush=True)

            if incident != "bad-image":
                print(f"\n=== {incident} / imperative ===", flush=True)
                r = run_imperative_arm(probe, repo, incident)
                results.append(r)
                print(json.dumps(asdict(r), indent=2), flush=True)
    finally:
        probe.stop()

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "probe_rate_per_second": a.rate,
        "detector": {"window_seconds": probe.window_seconds,
                     "error_rate_threshold": probe.error_threshold},
        "results": [asdict(r) for r in results],
    }, indent=2))

    def fmt(v):
        return "     -" if v is None else f"{v:6.1f}"

    print(f"\n{'incident':<20}{'arm':<12}{'detect':>8}{'recover':>9}{'undone':>9}  notes")
    for r in results:
        print(f"{r.incident:<20}{r.arm:<12}{fmt(r.detected_s):>8}{fmt(r.recovered_s):>9}"
              f"{fmt(r.spec_reverted_s):>9}  {r.notes}")
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
