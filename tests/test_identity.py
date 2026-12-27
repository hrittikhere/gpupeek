import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gpupeek.identity import DEFAULT_KEYS, attribution, audit_index, submitter


class Attribution(unittest.TestCase):
    def setUp(self):
        self.meta = {"name": "train", "namespace": "lab", "uid": "pod-1"}

    def test_no_local_user_fallback(self):
        pod = {
            "metadata": self.meta,
            "spec": {"serviceAccountName": "runner"},
            "status": {"containerStatuses": [{"name": "worker", "user": {"linux": {"uid": 0}}}]},
        }
        result = attribution(pod, {}, DEFAULT_KEYS)
        self.assertEqual(result["user"], "")
        self.assertEqual(result["account"], "runner")
        self.assertEqual(result["runtime"], {"worker": 0})

    def test_declared_identity(self):
        self.meta["labels"] = {"username": "lee"}
        self.meta["annotations"] = {"team/creator": "sam"}
        self.assertEqual(submitter(self.meta, {}, DEFAULT_KEYS), ("lee", "Pod label"))
        self.assertEqual(submitter(self.meta, {}, ["team/creator"]), ("sam", "Pod annotation"))

    def test_uid_reuse_and_system_actor(self):
        for uid, user in [("old-uid", "other"), ("pod-1", "system:serviceaccount:lab:runner")]:
            audit = {("lab", "train", uid): (user, None)}
            self.assertEqual(submitter(self.meta, audit, DEFAULT_KEYS), ("", ""))

    def test_controller_chain(self):
        self.meta["ownerReferences"] = [{"controller": True, "name": "rs", "uid": "rs-1"}]
        audit = {
            ("lab", "rs", "rs-1"): ("system:controller", {"name": "deploy", "uid": "dep-1"}),
            ("lab", "deploy", "dep-1"): ("jay", None),
        }
        self.assertEqual(submitter(self.meta, audit, DEFAULT_KEYS), ("jay", "Workload audit"))

    def test_only_successful_create(self):
        ev = {
            "stage": "ResponseComplete",
            "responseStatus": {"code": 201},
            "verb": "create",
            "user": {"username": "lee"},
            "responseObject": {"metadata": self.meta},
        }
        deny = {**ev, "user": {"username": "other"}, "responseStatus": {"code": 403}}
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "events.jsonl"
            log.write_text(json.dumps(ev) + "\n" + json.dumps(deny) + "\n{", encoding="utf-8")
            self.meta["labels"] = {"username": "sam"}
            self.assertEqual(
                submitter(self.meta, audit_index(log), DEFAULT_KEYS), ("lee", "Pod audit")
            )
