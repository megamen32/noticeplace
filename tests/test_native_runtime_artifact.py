"""Artifact export contract: immutable source and OCI bytes, all synthetic."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from scripts.native_runtime_artifact import source_tree, validate_revision, verify_oci_archive

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".tmp"
REV = "a" * 40


def encoded(value):
    return json.dumps(value, sort_keys=True).encode()


def fixture(path, *, revision=REV, architecture="amd64", corrupt=False):
    blobs = {}
    def blob(data, media):
        digest = hashlib.sha256(data).hexdigest()
        blobs["blobs/sha256/" + digest] = data
        return {"mediaType": media, "digest": "sha256:" + digest, "size": len(data)}
    config = blob(encoded({"os":"linux","architecture":architecture,"config":{
        "User":"65532:65532","Labels":{"org.opencontainers.image.revision":revision}}}),
        "application/vnd.oci.image.config.v1+json")
    layer = blob(b"fake compressed layer", "application/vnd.oci.image.layer.v1.tar+gzip")
    manifest = blob(encoded({"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json",
        "config":config,"layers":[layer]}), "application/vnd.oci.image.manifest.v1+json")
    if corrupt:
        blobs["blobs/sha256/" + layer["digest"].split(":")[1]] = b"changed layer"
    files = {"oci-layout":encoded({"imageLayoutVersion":"1.0.0"}),
        "index.json":encoded({"schemaVersion":2,"manifests":[manifest]}), **blobs}
    with tarfile.open(path, "w") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return manifest["digest"], config["digest"]


class NativeArtifactTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_source_rejects_mutable_ref_and_nonancestor(self):
        def git(*args):
            return subprocess.check_output(["git","-C",str(self.root),*args],text=True).strip()
        git("init","-q")
        git("config","user.name","fixture")
        git("config","user.email","fixture@invalid")
        (self.root/"file").write_text("one")
        git("add","file")
        git("commit","-qm","one")
        old = git("rev-parse","HEAD")
        tree = git("rev-parse","HEAD^{tree}")
        git("commit","--allow-empty","-qm","two")
        self.assertEqual(tree, source_tree(self.root, old))
        for bad in ("main", old[:7], old.upper(), old+"\n", "0"*40, tree):
            with self.subTest(bad=bad), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                source_tree(self.root,bad)
        unrelated = git("commit-tree",tree,"-m","unrelated")
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            source_tree(self.root,unrelated)
        self.assertEqual(old,validate_revision(old))

    def test_workflow_is_manual_only_and_artifact_only(self):
        workflow = (ROOT / ".github/workflows/native-runtime-export.yml").read_text()
        self.assertIn("on:\n  workflow_dispatch:", workflow)
        self.assertNotIn("pull_request:", workflow)
        self.assertNotIn("push:", workflow)
        self.assertIn("if: github.ref == 'refs/heads/main'", workflow)
        self.assertIn("ref: ${{ github.sha }}", workflow)
        self.assertIn('git archive "$SOURCE_REVISION"', workflow)
        self.assertIn("--platform linux/amd64", workflow)
        self.assertIn("--output type=oci,dest=.tmp/export/runtime.oci.tar", workflow)
        self.assertNotIn("--push", workflow)
        self.assertNotIn("docker login", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02", workflow)
        self.assertIn(".tmp/export/SHA256SUMS", workflow)

    def test_archive_verifies_manifest_config_label_layer_and_platform(self):
        path = self.root/"runtime.oci.tar"
        manifest,config = fixture(path)
        actual = verify_oci_archive(path, REV)
        self.assertEqual(manifest, actual["image_manifest_digest"])
        self.assertEqual(config, actual["image_config_digest"])
        self.assertEqual("linux/amd64", actual["platform"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),actual["oci_archive_sha256"])
        for options in ({"revision":"b"*40},{"architecture":"arm64"},{"corrupt":True}):
            fixture(path,**options)
            with self.subTest(options=options), self.assertRaises(ValueError):
                verify_oci_archive(path, REV)


if __name__ == "__main__":
    unittest.main()
