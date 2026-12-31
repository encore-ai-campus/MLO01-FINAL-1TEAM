"""Regression checks for image build inputs, independent of the runner's DB."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from apps.rag_shared import image_db


class ImageRequirements(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.apps = Path(temp.name)
        self.write("rag_api/main.py")
        self.write("rag_pipeline/main.py")

    def write(self, name, body=""):
        path = self.apps / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(body, encoding="utf-8")

    def assert_features(self, app, pipe):
        self.assertEqual(image_db.features("APP", self.apps), app)
        self.assertEqual(image_db.features("PIPE", self.apps), pipe)

    def test_independent_service_inputs(self):
        # reconcile.py existed before the guarded reservation protocol.
        self.write("rag_pipeline/reconcile.py")
        self.assert_features("", "")
        self.write("rag_pipeline/ingestion.py", "async def acl_denied(self): pass")
        self.assert_features("", "pipe-guards")
        self.write("rag_pipeline/ingestion.py")
        self.write("rag_pipeline/intake_store.py")
        self.write("rag_api/contracts/documents_admin.py")
        self.assert_features("review-tasks", "pipe-guards")
        self.write("rag_api/contracts/documents_admin.py", "class RestoreJobAcceptedResponse(BaseModel): pass")
        self.assert_features("review-tasks,restore-results", "pipe-guards")
        self.write("rag_api/settings/snapshot.py")
        self.assert_features("review-tasks,restore-results,settings", "pipe-guards")
        self.write("rag_pipeline/settings_snapshot.py")
        self.write("rag_shared/workflow_policy.py")
        self.assert_features("review-tasks,restore-results,settings,document-review",
                             "pipe-guards,settings,document-review")
        self.write("rag_api/documents/admin/common.py", "v.source_format")
        self.assert_features("review-tasks,restore-results,settings,document-review,upload-formats",
                             "pipe-guards,settings,document-review")
        self.write("rag_pipeline/intake_store.py", "reservation_source_format")
        self.assert_features("review-tasks,restore-results,settings,document-review,upload-formats",
                             "pipe-guards,settings,document-review,upload-formats")
        self.write("rag_pipeline/intake_store.py", "reservation_source_format accepted_role")
        self.assert_features("review-tasks,restore-results,settings,document-review,upload-formats",
                             "pipe-guards,settings,document-review,upload-formats,ingest_accepted_basis")

    def test_reject_missing_service(self):
        with self.assertRaises(ValueError):
            image_db.features("PIPE", self.apps / "absent")

    def test_image_declaration_must_match_packaged_code(self):
        for service in ("APP", "PIPE"):
            contract = f"{service}_IMAGE_DB_CONTRACT"
            feature = f"{service}_IMAGE_DB_FEATURES"
            with patch.dict(os.environ, {}, clear=True), patch.object(image_db, "features", return_value="settings"):
                for declaration in ({}, {contract: "v2.4"}, {contract: "v2.2", feature: "settings"},
                                    {contract: "v2.4", feature: ""}, {contract: "v2.4", feature: "settings,settings"}):
                    with self.subTest(service=service, declaration=declaration), patch.dict(os.environ, declaration):
                        with self.assertRaises(RuntimeError):
                            image_db.check_image(service)
                os.environ.update({contract: "v2.4", feature: "settings"})
                image_db.check_image(service)

    def test_isolated_builder_does_not_import_service_tokenize(self):
        for service in ("APP", "PIPE"):
            output = subprocess.check_output([sys.executable, "-I", image_db.__file__, service], text=True)
            self.assertEqual(output.strip(), image_db.features(service))
