import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gpupeek.identity import DEFAULT_KEYS, attribution, audit_index, submitter

REPLICASET = "system:serviceaccount:kube-system:replicaset-controller"


def owner(name):
    return {"controller": True, "name": name, "uid": name + "-uid"}


def event(name, user, parent=None, verb="create", code=201, **more):
    meta = {"name": name, "namespace": "lab", "uid": name + "-uid"}
    if parent:
        meta["ownerReferences"] = [owner(parent)]
    return {
        "stage": "ResponseComplete",
        "responseStatus": {"code": code},
        "verb": verb,
        "user": {"username": user},
        "responseObject": {"metadata": meta},
        **more,
    }


class Attribution(unittest.TestCase):
    def setUp(self):
        self.meta = {"name": "train", "namespace": "lab", "uid": "train-uid"}
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def named(self, *events):
        """Return the submitter of the pod lab/train according to a log with these events."""
        log = self.folder / "events.jsonl"
        log.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        index, missing = audit_index([log])
        return submitter(self.meta, index, DEFAULT_KEYS, missing)

    def test_no_local_user_fallback(self):
        pod = {
            "metadata": self.meta,
            "spec": {"serviceAccountName": "runner"},
            "status": {"containerStatuses": [{"name": "worker", "user": {"linux": {"uid": 0}}}]},
        }
        result = attribution(pod, {}, DEFAULT_KEYS)
        self.assertEqual((result["user"], result["source"]), ("", ""))
        self.assertEqual(result["account"], "runner")
        self.assertEqual(result["runtime"], {"worker": 0})

    def test_declared_identity(self):
        self.meta["labels"] = {"username": "lee"}
        self.meta["annotations"] = {"team/creator": "sam"}
        self.assertEqual(submitter(self.meta, {}, DEFAULT_KEYS), ("lee", "Pod label"))
        self.assertEqual(submitter(self.meta, {}, ["team/creator"]), ("sam", "Pod annotation"))

    def test_only_successful_create(self):
        self.meta["labels"] = {"username": "sam"}
        created, denied = event("train", "lee"), event("train", "other", code=403)
        self.assertEqual(self.named(created, denied), ("lee", "Pod audit"))

    def test_uid_reuse(self):
        old = event("train", "other")
        old["responseObject"]["metadata"]["uid"] = "old-uid"
        self.assertEqual(self.named(old), ("", "Not in audit log"))

    def test_uid_from_a_client_is_ignored(self):
        claim = {"name": "train", "namespace": "lab", "uid": "train-uid"}
        typed = event("other", "mallory", objectRef=claim)
        typed["responseObject"] = {}  # As logged at the Metadata level
        self.assertEqual(self.named(event("train", "lee"), typed), ("lee", "Pod audit"))

    def test_server_side_apply_creates_with_patch(self):
        created = event("train", "lee", verb="patch")
        changed = event("train", "other", verb="patch", code=200)
        self.assertEqual(self.named(created, changed), ("lee", "Pod audit"))

    def test_controller_chain(self):
        self.meta["ownerReferences"] = [owner("rs")]
        log = (
            event("train", REPLICASET, "rs"),
            event("rs", "system:serviceaccount:kube-system:deployment-controller", "deploy"),
            event("deploy", "jay"),
        )
        self.assertEqual(self.named(*log), ("jay", "Workload audit"))
        # The pod's own event has left the log, so the link to its owner is only declared.
        self.assertEqual(self.named(*log[1:]), ("jay", "Owner reference"))

    def test_edited_owner_reference_does_not_blame_a_colleague(self):
        self.meta["ownerReferences"] = [owner("deploy")]
        log = event("train", REPLICASET, "job"), event("job", "mallory"), event("deploy", "alice")
        self.assertEqual(self.named(*log), ("mallory", "Workload audit"))
        # With a service account, a user can name any owner while creating the pod.
        for account in ("lab:runner", "ci:bot"):
            created = event("train", "system:serviceaccount:" + account, "deploy")
            result = self.named(created, event("deploy", "alice"))
            self.assertEqual(result, ("alice", "Owner reference"), account)

    def test_owner_written_by_a_controller_in_its_own_namespace(self):
        self.meta["namespace"] = "kube-system"
        created, deploy = event("train", REPLICASET, "deploy"), event("deploy", "alice")
        for e in (created, deploy):
            e["responseObject"]["metadata"]["namespace"] = "kube-system"
        self.assertEqual(self.named(created, deploy), ("alice", "Workload audit"))

    def test_service_account_is_named_but_not_a_submitter(self):
        log = event("train", "system:serviceaccount:lab:runner")
        self.assertEqual(self.named(log), ("", "Created by lab:runner"))

    def test_impersonated_person(self):
        portal = "system:serviceaccount:portal:proxy"
        log = event("train", portal, impersonatedUser={"username": "lee"})
        self.assertEqual(self.named(log), ("lee", "Pod audit via " + portal))
        # Portals can also sign in with an ordinary account.
        log = event("train", "portal", impersonatedUser={"username": "lee", "groups": ["ml"]})
        self.assertEqual(self.named(log), ("lee", "Pod audit via portal"))
        # The example from the Kubernetes documentation. Any name works, so the real one counts.
        superman = {"username": "superman", "groups": ["system:masters"]}
        log = event("train", "maya", impersonatedUser=superman)
        self.assertEqual(self.named(log), ("maya", "Pod audit as superman"))

    def test_unusable_files_and_lines(self):
        good = json.dumps(event("train", "lee")).encode()
        log = self.folder / "damaged.jsonl"
        for damage in (b"\xff\xfe", b"{", b"[]", b'"text"', b'{"verb": "create", "user": "x"}'):
            for lines in ([damage, good], [good, damage]):
                log.write_bytes(b"\n".join(lines))
                self.assertIn(("lab", "train", "train-uid"), audit_index([log])[0], damage)
        log.write_bytes(b"\xef\xbb\xbf" + good)  # PowerShell starts a file like this.
        index, missing = audit_index([self.folder / "rotated-away", log])
        self.assertIn(("lab", "train", "train-uid"), index)
        self.assertEqual(missing, "Audit log not readable")
