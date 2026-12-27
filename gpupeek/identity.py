"""Separate authenticated API actors from declared users and runtime identities."""

import json
from pathlib import Path

DEFAULT_KEYS = ("submitted-by", "kubeflow.org/user", "hub.jupyter.org/username", "username")


def audit_index(path: Path | None):
    """Use only successful creates with an exact resource UID. Ignore partial log lines."""
    index = {}
    if path is None:
        return index
    with path.open(encoding="utf-8") as events:
        for line in events:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("verb") != "create":
                continue
            ref = event.get("objectRef") or {}
            status = event.get("responseStatus") or {}
            if (
                event.get("stage") != "ResponseComplete"
                or ref.get("subresource")
                or not 200 <= status.get("code", 0) < 300
            ):
                continue
            meta = (event.get("responseObject") or {}).get("metadata") or {}
            uid = meta.get("uid") or ref.get("uid")
            namespace = meta.get("namespace") or ref.get("namespace")
            name = meta.get("name") or ref.get("name")
            if uid and name and namespace:
                # The authenticated actor may be a controller or a shared account.
                actor = (event.get("user") or {}).get("username", "")
                index[(namespace, name, uid)] = (actor, controller(meta))
    return index


def controller(meta):
    return next((r for r in meta.get("ownerReferences", []) if r.get("controller")), None)


def submitter(meta, audit, keys):
    ns = meta["namespace"]
    ref = meta
    for _ in range(8):
        record = audit.get((ns, ref.get("name"), ref.get("uid")))
        if record:
            actor, parent = record
            if actor and not actor.startswith("system:"):
                return actor, ("Pod audit" if ref is meta else "Workload audit")
        else:
            parent = None
        ref = controller(ref) or parent
        if not ref:
            break
    for key in keys:
        for field in ("annotations", "labels"):
            value = (meta.get(field) or {}).get(key, "").strip()
            if value and len(value) <= 128 and not value.startswith("system:"):
                return value, ("Pod annotation" if field == "annotations" else "Pod label")
    return "", ""


def attribution(pod, audit, keys):
    user, source = submitter(pod["metadata"], audit, keys)
    runtime = {}
    for status in pod.get("status", {}).get("containerStatuses", []):
        uid = ((status.get("user") or {}).get("linux") or {}).get("uid")
        if isinstance(uid, int):
            runtime[status["name"]] = uid
    return dict(
        user=user,
        source=source,
        account=pod["spec"].get("serviceAccountName") or "default",
        runtime=runtime,
    )
