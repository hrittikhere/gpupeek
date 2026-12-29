"""Separate authenticated API actors from declared users and runtime identities."""

import hashlib
import json
import os

DEFAULT_KEYS = ("submitted-by", "kubeflow.org/user", "hub.jupyter.org/username", "username")
SERVICE_ACCOUNT = "system:serviceaccount:"
TRUSTED_CONTROLLERS = {
    "system:kube-controller-manager",
    "system:serviceaccount:kube-system:cronjob-controller",
    "system:serviceaccount:kube-system:daemon-set-controller",
    "system:serviceaccount:kube-system:deployment-controller",
    "system:serviceaccount:kube-system:job-controller",
    "system:serviceaccount:kube-system:replicaset-controller",
    "system:serviceaccount:kube-system:replication-controller",
    "system:serviceaccount:kube-system:statefulset-controller",
}
NO_AUDIT_MATCH = "Not in audit log"
AUDIT_NOT_FOUND = "Audit log not found"
AUDIT_UNREADABLE = "Audit log not readable"


class AuditFiles:
    """An append-only index per server. No raw event or cache is written to disk."""

    def __init__(self, paths):
        self.paths = paths or ()
        self.files = {}

    def read(self, path):
        with path.open("rb") as stream:
            st = os.fstat(stream.fileno())
            key = st.st_dev, st.st_ino
            version = (key, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            digest = hashlib.sha256()
            if path in self.files:
                old, offset, previous, index, partial = self.files[path]
                if old == version:
                    return index, partial
                if old[0] == key and st.st_size > old[1]:
                    # Same inode can be truncated and regrown between polls. Validate the
                    # committed prefix before trusting old actors, without parsing it again.
                    while stream.tell() < offset:
                        chunk = stream.read(min(1024**2, offset - stream.tell()))
                        if not chunk:
                            break
                        digest.update(chunk)
                    if digest.digest() != previous:
                        stream.seek(0)
                        digest = hashlib.sha256()
            if not stream.tell():
                index = {}
            partial = {}
            # Only commit newline-terminated records to the index. Revisit the final
            # unterminated line on append, even if it is valid JSON at this instant.
            offset = stream.tell()
            while offset < st.st_size:
                line = stream.readline(st.st_size - offset)
                if not line:
                    break
                complete = line.endswith(b"\n")
                if complete:
                    offset += len(line)
                    digest.update(line)
                try:
                    record = created(json.loads(line.decode("utf-8-sig", "replace")))
                    (index if complete else partial).update(record)
                except (ValueError, TypeError, AttributeError, RecursionError):
                    pass
                if not complete:
                    break
            self.files[path] = version, offset, digest.digest(), index, partial
            return index, partial

    def index(self):
        combined = {}
        missing = NO_AUDIT_MATCH if self.paths else ""
        for path in self.paths:
            try:
                index, partial = self.read(path)
                combined.update(index)
                combined.update(partial)
            except FileNotFoundError:
                self.files.pop(path, None)
                if missing != AUDIT_UNREADABLE:
                    missing = AUDIT_NOT_FOUND
            except OSError:
                self.files.pop(path, None)
                missing = AUDIT_UNREADABLE
        return combined, missing


def audit_index(paths):
    """Return the creation index and a reason if events may be missing."""
    return (paths if isinstance(paths, AuditFiles) else AuditFiles(paths)).index()


def audit_status(missing):
    return {
        "": "Audit log not configured",
        NO_AUDIT_MATCH: "Audit log readable",
    }.get(missing, missing)


def created(event):
    """Index the actor, parent, impersonation, and trust of a successful creation."""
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
    if not all(isinstance(part, str) and part for part in key):
        return {}
    # The authenticated actor may be a controller or a shared account.
    actor = (event.get("user") or {}).get("username") or ""
    acting = event.get("impersonatedUser") or {}
    person = acting.get("username") or ""
    if not actor or not isinstance(actor, str) or not isinstance(person, str):
        return {}
    parent = controller(meta)
    if not acting:
        return {key: (actor, parent, "", actor in TRUSTED_CONTROLLERS)}
    # Whoever takes full rights with kubectl --as-group=system:masters can type any name.
    if person.startswith("system:") or "system:masters" in (acting.get("groups") or ()):
        return {key: (actor, parent, " as " + person, False)}
    if person:
        return {key: (person, parent, " via " + actor, False)}
    return {key: (actor, parent, "", False)}


def controller(meta):
    return next(
        (
            ref
            for ref in meta.get("ownerReferences") or []
            if ref.get("controller")
            and isinstance(ref.get("name"), str)
            and isinstance(ref.get("uid"), str)
        ),
        None,
    )


def submitter(meta, audit, keys, missing=""):
    ns = meta["namespace"]
    creation = ""
    # Follow the parents recorded at creation first. Whoever can edit the pod can also change its
    # present owner reference, so a name found through that is declared and not audited.
    for ref, source in ((meta, "Workload audit"), (controller(meta), "Owner reference")):
        for _ in range(8):
            record = ref and audit.get((ns, ref.get("name"), ref.get("uid")))
            if not record:
                break
            actor, parent, note, trusted = record
            if actor and not actor.startswith("system:"):
                return actor, ("Pod audit" if ref is meta else source) + note
            # Only the named Kubernetes controllers authenticate this link to a parent.
            if not trusted:
                source = "Owner reference"
            if not creation and actor and (ref is meta or not parent):
                prefix = "Created by " if ref is meta else "Owner created by "
                creation = prefix + actor.removeprefix(SERVICE_ACCOUNT)
            ref = parent
    for key in keys:
        for field in ("annotations", "labels"):
            value = (meta.get(field) or {}).get(key, "")
            value = value.strip() if isinstance(value, str) else ""
            if value and len(value) <= 128 and not value.startswith("system:"):
                return value, ("Pod annotation" if field == "annotations" else "Pod label")
    return "", creation or missing


def attribution(pod, audit, keys, missing=""):
    user, source = submitter(pod["metadata"], audit, keys, missing)
    runtime = {}
    for status in pod.get("status", {}).get("containerStatuses", []):
        uid = ((status.get("user") or {}).get("linux") or {}).get("uid")
        if isinstance(uid, int):
            runtime[status["name"]] = uid
    result = dict(
        user=user,
        source=source,
        account=pod["spec"].get("serviceAccountName") or "default",
        runtime=runtime,
    )
    if not user:
        problem = source or audit_status(missing)
        declared = "No configured identity key matched." if keys else "No identity keys configured."
        result["identityReason"] = f"{problem}. {declared}"
    return result
