import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gpupeek.identity import DEFAULT_KEYS, attribution, audit_index, audit_status, submitter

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
        self.assertIn("Audit log not configured", result["identityReason"])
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

    def test_custom_kube_system_controller_does_not_authenticate_an_owner_link(self):
        helper = "system:serviceaccount:kube-system:custom-controller"
        pod = event("train", REPLICASET, "rs")
        rs = event("rs", helper, "deploy")
        deploy = event("deploy", "alice")
        self.assertEqual(self.named(pod, rs, deploy), ("alice", "Owner reference"))
        pod = event("train", helper, "deploy", impersonatedUser={"username": REPLICASET})
        self.assertEqual(self.named(pod, deploy), ("alice", "Owner reference"))
        pod = event("train", REPLICASET, "deploy", impersonatedUser={"username": helper})
        self.assertEqual(self.named(pod, deploy), ("alice", "Owner reference"))

    def test_service_account_is_named_but_not_a_submitter(self):
        log = event("train", "system:serviceaccount:lab:runner")
        self.assertEqual(self.named(log), ("", "Created by lab:runner"))
        self.meta["ownerReferences"] = [owner("rs")]
        log = event("rs", "system:serviceaccount:lab:runner")
        self.assertEqual(self.named(log), ("", "Owner created by lab:runner"))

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
        log = event("train", portal, impersonatedUser=superman)
        self.assertEqual(self.named(log), ("", "Created by portal:proxy"))
        log = event("train", "maya", impersonatedUser={"username": REPLICASET})
        self.assertEqual(self.named(log), ("maya", "Pod audit as " + REPLICASET))

    def test_why_identity_is_unknown(self):
        pod = {"metadata": self.meta, "spec": {}}
        readable = self.folder / "empty.jsonl"
        readable.write_text("")
        for paths, status, reason in (
            ([], "Audit log not configured", "Audit log not configured"),
            ([self.folder / "gone.jsonl"], "Audit log not found", "Audit log not found"),
            ([self.folder], "Audit log not readable", "Audit log not readable"),
            ([readable], "Audit log readable", "Not in audit log"),
        ):
            with self.subTest(status=status):
                index, missing = audit_index(paths)
                self.assertEqual(audit_status(missing), status)
                job = attribution(pod, index, DEFAULT_KEYS, missing)
                self.assertEqual(
                    job["identityReason"], reason + ". No configured identity key matched."
                )
        self.meta["labels"] = {"username": "lee"}
        self.assertNotIn("identityReason", attribution(pod, {}, DEFAULT_KEYS))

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
        self.assertEqual(missing, "Audit log not found")


class AppendOnlyAudit(unittest.TestCase):
    def test_append_rotation_rewrite_and_incomplete_final_line(self):
        from unittest.mock import patch

        from gpupeek import identity

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit"
            first, second = json.dumps(event("one", "sam")), json.dumps(event("two", "lee"))
            padding = '\n{"verb":"get"}' * 100 + "\n"
            path.write_text(first + padding + second[:10], encoding="utf-8")
            source = identity.AuditFiles([path])

            def names():
                return sorted(k[1] for k in identity.audit_index(source)[0])

            self.assertEqual(names(), ["one"])
            with patch.object(identity, "created", wraps=identity.created) as parsed:
                self.assertEqual(names(), ["one"])
                parsed.assert_not_called()
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(second[10:] + "\n")
                self.assertEqual(names(), ["one", "two"])
                parsed.assert_called_once()
            path.write_text(second + padding * 2, encoding="utf-8")
            self.assertEqual(names(), ["two"])
            path.rename(path.with_suffix(".old"))
            self.assertEqual(names(), [])
            path.write_text(first, encoding="utf-8")
            self.assertEqual(names(), ["one"])
