"""Thin wrappers over kubectl and the Argo CD Application resource."""

from __future__ import annotations

import json
import os
import subprocess
import time

KUBECTL = os.environ.get("KUBECTL", "kubectl")
APP = os.environ.get("DRILL_APP", "checkout")
NS = os.environ.get("DRILL_NAMESPACE", "default")


def kubectl(*args: str, check: bool = True, timeout: int = 60) -> str:
    r = subprocess.run([KUBECTL, *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def app_status() -> tuple[str, str, str]:
    """(sync status, health status, synced revision) for the Argo Application."""
    out = kubectl("-n", "argocd", "get", "app", APP, "-o", "json", check=False)
    if not out:
        return ("Unknown", "Unknown", "")
    s = json.loads(out).get("status", {})
    return (
        s.get("sync", {}).get("status", "Unknown"),
        s.get("health", {}).get("status", "Unknown"),
        s.get("sync", {}).get("revision", ""),
    )


def refresh_app(hard: bool = False) -> None:
    """Ask the controller to re-read git now instead of at its next poll.

    The drill does this deliberately and says so: Argo CD's default poll is
    three minutes, and leaving it in would mean every reported recovery time
    was dominated by one configuration value rather than by the mechanism.
    What is measured is reconcile-and-roll, with polling latency taken out and
    reported separately.
    """
    kubectl("-n", "argocd", "annotate", "app", APP,
            f"argocd.argoproj.io/refresh={'hard' if hard else 'normal'}", "--overwrite")


def running_env(deployment: str, var: str) -> str | None:
    out = kubectl("-n", NS, "get", "deploy", deployment, "-o", "json", check=False)
    if not out:
        return None
    containers = json.loads(out)["spec"]["template"]["spec"]["containers"]
    for env in containers[0].get("env", []):
        if env["name"] == var:
            return env.get("value")
    return None


def running_image(deployment: str) -> str | None:
    out = kubectl("-n", NS, "get", "deploy", deployment, "-o",
                  "jsonpath={.spec.template.spec.containers[0].image}", check=False)
    return out or None


def set_env(deployment: str, var: str, value: str) -> None:
    """The hand-applied hotfix: change the live object, not git."""
    kubectl("-n", NS, "set", "env", f"deployment/{deployment}", f"{var}={value}")


def ready_replicas(deployment: str) -> int:
    out = kubectl("-n", NS, "get", "deploy", deployment, "-o",
                  "jsonpath={.status.readyReplicas}", check=False)
    return int(out) if out.isdigit() else 0


def wait_rollout(deployment: str, timeout: int = 180) -> bool:
    r = subprocess.run([KUBECTL, "-n", NS, "rollout", "status", f"deploy/{deployment}",
                        f"--timeout={timeout}s"], capture_output=True, text=True)
    return r.returncode == 0


def wait_app(predicate, timeout: float = 240, poll: float = 1.0) -> float | None:
    start = time.time()
    while time.time() - start < timeout:
        if predicate(*app_status()):
            return round(time.time() - start, 2)
        time.sleep(poll)
    return None
