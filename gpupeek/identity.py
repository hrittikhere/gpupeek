"""Separate authenticated API actors from declared users and runtime identities."""

import json

DEFAULT_KEYS = ("submitted-by", "kubeflow.org/user", "hub.jupyter.org/username", "username")


def audit_index(paths):
    """Index who created each object. Also return why a pod can be missing from the index."""
    index = {}
    missing = "Not in audit log" if paths else ""
    for path in paths or ():
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as events:
                for line in events:
                    try:
                        index.update(created(json.loads(line)))
                    except (ValueError, TypeError, AttributeError, RecursionError):
                        continue  # A damaged or partial line costs only itself.
        except OSError:  # An optional file must not hide the free GPUs.
            missing = "Audit log not readable"
    return index, missing


def created(event):
    """Return {(namespace, name, uid): (actor, parent, note)} if this event created an object."""
    verb, code = event.get("verb"), (event.get("responseStatus") or {}).get("code", 0)
    # Server-side apply is a patch. The server answers 201 when it creates and 200 when it changes.
    if not (verb == "create" and 200 <= code < 300 or verb == "patch" and code == 201):
        return {}
    ref = event.get("objectRef") or {}
    if event.get("stage") != "ResponseComplete" or ref.get("subresource"):
        return {}
    # ref["uid"] is whatever the client sent. The UID the server assigned is only in its response.
    meta = (event.get("responseObject") or {}).get("metadata") or {}
    key = (meta.get("namespace"), meta.get("name"), meta.get("uid"))
    if not all(key):
        return {}
    # The authenticated actor may be a controller or a shared account.
    actor = str((event.get("user") or {}).get("username") or "")
    acting = event.get("impersonatedUser") or {}
    person = str(acting.get("username") or "")
    if not person or person.startswith("system:"):
        return {key: (actor, controller(meta), "")}
    # Whoever takes full rights with kubectl --as-group=system:masters can type any name.
    if "system:masters" in (acting.get("groups") or ()) and not actor.startswith("system:"):
        return {key: (actor, controller(meta), " as " + person)}
    return {key: (person, controller(meta), " via " + actor)}  # A portal acted for this person.


def controller(meta):
    return next((r for r in meta.get("ownerReferences") or [] if r.get("controller")), None)


def submitter(meta, audit, keys, missing=""):
    ns = meta["namespace"]
    # Follow the parents recorded at creation first. Whoever can edit the pod can also change its
    # present owner reference, so a name found through that is declared and not audited.
    for ref, source in ((meta, "Workload audit"), (controller(meta), "Owner reference")):
        for _ in range(8):
            record = ref and audit.get((ns, ref.get("name"), ref.get("uid")))
            if not record:
                break
            actor, parent, note = record
            if actor and not actor.startswith("system:"):
                return actor, ("Pod audit" if ref is meta else source) + note
            # Users of a service account can name any parent. Kubernetes' own controllers do not.
            account = actor.removeprefix("system:serviceaccount:")
            if account != actor and not account.startswith("kube-system:"):
                source = "Owner reference"
            if actor and not parent:
                missing = "Created by " + account
            ref = parent
    for key in keys:
        for field in ("annotations", "labels"):
            value = (meta.get(field) or {}).get(key, "").strip()
            if value and len(value) <= 128 and not value.startswith("system:"):
                return value, ("Pod annotation" if field == "annotations" else "Pod label")
    return "", missing


def attribution(pod, audit, keys, missing=""):
    user, source = submitter(pod["metadata"], audit, keys, missing)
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
