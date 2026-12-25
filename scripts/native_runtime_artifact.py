"""Read-only validation of an immutable native source and exported OCI archive."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile

MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"


def validate_revision(value):
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("source revision must be a full lowercase Git commit SHA")
    return value


def source_tree(root, revision):
    revision = validate_revision(revision)
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()
    if git("cat-file", "-t", revision) != "commit":
        raise ValueError("source revision is not a commit")
    # The workflow itself is checked out from the approved main dispatch SHA.
    git("merge-base", "--is-ancestor", revision, "HEAD")
    return validate_revision(git("rev-parse", revision + "^{tree}"))


def _sha(file):
    with open(file, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_oci_archive(path, revision):
    revision = validate_revision(revision)
    path = Path(path)
    with tarfile.open(path, "r:*") as package:
        files = {}
        for member in package.getmembers():
            name = member.name.removeprefix("./")
            if member.isdir():
                continue
            if (not member.isfile() or name.startswith("/") or ".." in Path(name).parts
                    or name in files):
                raise ValueError("ambiguous or unsafe OCI archive member")
            files[name] = member

        def member(name):
            if name not in files:
                raise ValueError("missing OCI archive member")
            return files[name]

        def read_json(name):
            item = member(name)
            if item.size > 1024 * 1024:
                raise ValueError("oversized OCI JSON metadata")
            with package.extractfile(item) as stream:
                value = json.load(stream)
            if not isinstance(value, dict):
                raise ValueError("invalid OCI JSON metadata")
            return value

        def check_blob(descriptor):
            digest = descriptor.get("digest", "")
            size = descriptor.get("size")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or type(size) is not int:
                raise ValueError("invalid OCI blob descriptor")
            name = "blobs/sha256/" + digest[7:]
            item = member(name)
            if item.size != size:
                raise ValueError("OCI blob size mismatch")
            with package.extractfile(item) as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != digest[7:]:
                raise ValueError("OCI blob digest mismatch")
            return name

        if read_json("oci-layout").get("imageLayoutVersion") != "1.0.0":
            raise ValueError("not an OCI layout")
        index = read_json("index.json")
        manifests = index.get("manifests", [])
        if index.get("schemaVersion") != 2 or len(manifests) != 1:
            raise ValueError("expected exactly one OCI image manifest")
        image = manifests[0]
        if image.get("mediaType") != MANIFEST:
            raise ValueError("expected OCI image manifest")
        manifest = read_json(check_blob(image))
        if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != MANIFEST:
            raise ValueError("invalid OCI image manifest")
        config_descriptor = manifest.get("config", {})
        if config_descriptor.get("mediaType") != CONFIG:
            raise ValueError("invalid OCI image config descriptor")
        config = read_json(check_blob(config_descriptor))
        if config.get("os") != "linux" or config.get("architecture") != "amd64":
            raise ValueError("OCI image platform mismatch")
        platform = image.get("platform")
        if platform is not None and (not isinstance(platform, dict)
                or platform.get("os") != "linux" or platform.get("architecture") != "amd64"):
            raise ValueError("OCI index platform mismatch")
        runtime = config.get("config", {})
        if (runtime.get("Labels", {}).get("org.opencontainers.image.revision") != revision
                or runtime.get("User") != "65532:65532"):
            raise ValueError("OCI runtime revision or user mismatch")
        layers = manifest.get("layers", [])
        if not layers:
            raise ValueError("OCI image contains no layers")
        for layer in layers:
            check_blob(layer)
    return {
        "source_revision": revision, "platform": "linux/amd64",
        "image_manifest_digest": image["digest"], "image_config_digest": config_descriptor["digest"],
        "oci_archive_sha256": _sha(path), "oci_archive_bytes": path.stat().st_size,
    }


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "source":
        print(source_tree(Path.cwd(), sys.argv[2]))
    elif len(sys.argv) == 7 and sys.argv[1] == "verify":
        _, _, revision, tree, oci, source, manifest = sys.argv
        receipt = verify_oci_archive(oci, revision)
        receipt.update(source_tree=validate_revision(tree), source_archive_sha256=_sha(source),
                       native_manifest_sha256=_sha(manifest))
        print(json.dumps(receipt, sort_keys=True, indent=2))
    else:
        raise SystemExit("usage: native_runtime_artifact.py source REV | verify REV TREE OCI SOURCE MANIFEST")
