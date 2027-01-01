#!/usr/bin/env python3
"""Fail-closed Windows Authenticode binding through the central signing service.

The reusable workflow `miyako/4d-windows-signing/.github/workflows/sign-windows.yml`
is called by pinned full SHA and signs only policy-allowlisted files through
Azure Trusted Signing. This module never signs anything itself: it validates the
central service's evidence artifact and stages the exact signed bytes into the
component resources, binding original and signed digests to the tested build
manifest. Local or offline signing is impossible without that evidence.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import zipfile

from build_provenance import sha256, verify
from ci_config import ROOT, load_config


SERVICE_REPOSITORY = "miyako/4d-windows-signing"
SERVICE_WORKFLOW_REF = (
    SERVICE_REPOSITORY + "/.github/workflows/sign-windows.yml"
    "@64b109de5473650452815bffe045dc2006abfaf4"
)
SERVICE_POLICY_REF = SERVICE_REPOSITORY + "@refs/heads/main"
REPOSITORY = "miyako/CalDAV"
REPOSITORY_ID = "1447544127"
OWNER_ID = "1725068"
PUBLISHER_SUBJECT = (
    "CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, "
    "L=渋谷区, S=Tokyo-to, C=JP"
)
PROFILE_EKU = "1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369"
SIGNER_ROOT_SHA256 = "5367f20c7ade0e2bca790915056d086b720c33c1fa2a2661acf787e3292e1270"
TIMESTAMP_ROOT_SHA256 = SIGNER_ROOT_SHA256
EVIDENCE_SUFFIX = ".signing-evidence.json"
HEX64 = re.compile(r"[0-9a-fA-F]{64}")
DECIMAL = re.compile(r"[1-9][0-9]*")
UNSIGNED_ARTIFACT_NAME = "windows-unsigned-{run_id}-{run_attempt}"


def caller_refs():
    """Approved caller workflow refs; derived so identity stays in one place."""
    return (
        REPOSITORY + "/.github/workflows/windows-signing.yml@refs/heads/main",
        REPOSITORY + "/.github/workflows/publish.yml@refs/heads/main",
    )


def release_caller_ref():
    return caller_refs()[1]


class WindowsSigningError(ValueError):
    pass


def _fail(message):
    raise WindowsSigningError(message)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def normalize_digest(value):
    match = HEX64.fullmatch(str(value or ""))
    if match is None:
        _fail("SHA-256 digest is missing or malformed")
    return match.group(0).lower()


def is_pe(data):
    if len(data) < 64 or data[:2] != b"MZ":
        return False
    offset = int.from_bytes(data[0x3C:0x40], "little")
    if offset + 26 > len(data) or data[offset:offset + 4] != b"PE\0\0":
        return False
    machine = int.from_bytes(data[offset + 4:offset + 6], "little")
    optional_magic = int.from_bytes(data[offset + 24:offset + 26], "little")
    return machine == 0x8664 and optional_magic == 0x20B


def evidence_bytes(evidence):
    """Canonical serialization; the staged evidence file must equal these bytes."""
    return (json.dumps(evidence, indent=2) + "\n").encode("utf-8")


def safe_relative(path):
    pure = PurePosixPath(path)
    if (not isinstance(path, str) or not path or pure.is_absolute()
            or any(part in ("", ".", "..") for part in pure.parts)
            or "\\" in path or ":" in path):
        _fail("unsafe artifact path: " + repr(path))
    return pure


def artifact_paths(directory, exe):
    """Return {name: Path} for the exact central artifact layout, or fail."""
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        _fail("signed artifact directory is missing or not a regular directory")
    for path in directory.rglob("*"):
        if path.is_symlink():
            _fail("signed artifact contains a symbolic link")
    expected = {"evidence.json", "original/" + exe, "signed/" + exe}
    actual = {path.relative_to(directory).as_posix() for path in directory.rglob("*")
              if path.is_file()}
    if actual != expected:
        _fail("unexpected central artifact layout: " + ", ".join(sorted(actual)))
    return {name: directory.joinpath(*safe_relative(name).parts) for name in expected}


def validate_signature(signature):
    if not isinstance(signature, dict):
        _fail("central signature evidence is malformed")
    if (signature.get("valid") is not True or signature.get("timestamped") is not True
            or signature.get("subject") != PUBLISHER_SUBJECT
            or signature.get("profile_eku") != PROFILE_EKU
            or str(signature.get("signer_root_sha256", "")).lower() != SIGNER_ROOT_SHA256
            or str(signature.get("timestamp_root_sha256", "")).lower() != TIMESTAMP_ROOT_SHA256):
        _fail("central Authenticode evidence does not match the pinned publisher profile")


def validate_evidence(evidence, config, *, release_caller=False):
    """Validate the central evidence structure without network access."""
    if not isinstance(evidence, dict) or evidence.get("schema_version") != 1:
        _fail("central evidence schema is invalid")
    source = evidence.get("source")
    if not isinstance(source, dict):
        _fail("central evidence source metadata is malformed")
    caller_refs_ = (release_caller_ref(),) if release_caller else caller_refs()
    if (source.get("repository") != REPOSITORY
            or str(source.get("repository_id")) != REPOSITORY_ID
            or str(source.get("owner_id")) != OWNER_ID
            or source.get("service_workflow_ref") != SERVICE_WORKFLOW_REF
            or source.get("policy_ref") != SERVICE_POLICY_REF
            or source.get("ref") != "refs/heads/main"
            or source.get("event") != "workflow_dispatch"
            or source.get("workflow_ref") not in caller_refs_
            or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("commit", "")))
            or not DECIMAL.fullmatch(str(source.get("run_id", "")))
            or not DECIMAL.fullmatch(str(source.get("run_attempt", "")))
            or not DECIMAL.fullmatch(str(source.get("artifact_id", "")))
            or not HEX64.fullmatch(str(source.get("artifact_sha256", "")))
            or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("policy_sha", "")))):
        _fail("central evidence does not bind the approved caller, service or policy")
    files = evidence.get("files")
    if not isinstance(files, list) or len(files) != 1:
        _fail("central evidence must contain exactly the approved PE file")
    item = files[0]
    if not isinstance(item, dict) or item.get("path") != config["cli"] + ".exe":
        _fail("central evidence names an unexpected executable")
    original = normalize_digest(item.get("original_sha256"))
    signed = normalize_digest(item.get("signed_sha256"))
    if original == signed:
        _fail("central evidence does not bind changed signed bytes")
    validate_signature(item.get("signature"))
    return original, signed


def load_evidence(directory, config):
    """Validate layout, evidence and the exact original/signed bytes on disk."""
    exe = config["cli"] + ".exe"
    paths = artifact_paths(directory, exe)
    try:
        evidence = json.loads(paths["evidence.json"].read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        _fail("cannot read central evidence.json: " + str(error))
    original, signed = validate_evidence(evidence, config)
    original_data = paths["original/" + exe].read_bytes()
    signed_data = paths["signed/" + exe].read_bytes()
    if sha256(paths["original/" + exe]) != original or not is_pe(original_data):
        _fail("preserved original executable does not match the evidence digest")
    if sha256(paths["signed/" + exe]) != signed or not is_pe(signed_data):
        _fail("signed executable does not match the evidence digest")
    return evidence, original, signed


def component_paths(config, component=None):
    """Absolute evidence/exe destinations inside the component resources."""
    base = (Path(component) if component is not None
            else Path("component") / config["repository"]) / "Resources" / "bin" / "Windows"
    exe = base / (config["cli"] + ".exe")
    return exe, exe.with_name(exe.name + EVIDENCE_SUFFIX)


def unsigned_input(root=ROOT, env=None):
    """Verify the tested unsigned Windows build and report its artifact input."""
    root = Path(root)
    env = os.environ if env is None else env
    config = load_config(root, initialized=True, repository=env.get("GITHUB_REPOSITORY"))
    executable = root / "build" / "windows-x64" / (config["cli"] + ".exe")
    manifest = verify(root, "windows-x64", executable)
    if manifest.get("execution") != "passed":
        _fail("signing input requires native Windows CLI execution: " + config["cli"])
    return {"binary_sha256": manifest["binary_sha256"],
            "source_sha256": manifest["source_sha256"],
            "executable": str(executable)}


def stage_signed_windows(root, directory, config):
    """Bind central evidence to the tested build manifest and stage exact bytes."""
    root = Path(root)
    evidence, original, signed = load_evidence(directory, config)
    manifest_path = root / "build" / "windows-x64" / "build-manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        _fail("missing Windows build manifest; the signed bytes cannot be bound")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        _fail("cannot read the Windows build manifest: " + str(error))
    if manifest.get("binary_sha256") != original:
        _fail("signed original does not match the tested Windows build manifest")
    target, evidence_path = component_paths(config, root / "component" / config["repository"])
    if any(path.is_symlink() for path in (*target.parents, *evidence_path.parents)):
        _fail("component resource destination must not traverse symlinks")
    target.parent.mkdir(parents=True, exist_ok=True)
    signed_file = Path(directory) / "signed" / (config["cli"] + ".exe")
    target.write_bytes(signed_file.read_bytes())
    target.chmod(0o755)
    evidence_path.write_bytes(evidence_bytes(evidence))
    evidence_path.chmod(0o644)
    return {"evidence": evidence,
            "original_sha256": original, "signed_sha256": signed,
            "staged": [target.relative_to(root).as_posix(),
                       evidence_path.relative_to(root).as_posix()]}


def reject_stale_evidence(config, component=None):
    """An unsigned assembly must never package stale signing evidence."""
    _, evidence_path = component_paths(config, component)
    if evidence_path.exists() or evidence_path.is_symlink():
        _fail("stale Windows signing evidence must be removed before an unsigned assembly: "
              + str(evidence_path))


def verify_unsigned_zip(archive, config, unsigned_manifest):
    """An unsigned release ZIP must carry the exact tested build without evidence."""
    prefix = config["repository"] + ".4dbase/Contents/"
    exe_name = prefix + "Resources/bin/Windows/" + config["cli"] + ".exe"
    evidence_name = exe_name + EVIDENCE_SUFFIX
    try:
        with zipfile.ZipFile(archive) as packed:
            names = set(packed.namelist())
            if evidence_name in names:
                _fail("unsigned release ZIP must not contain Windows signing evidence")
            if exe_name not in names:
                _fail("packaged component lacks the Windows executable")
            executable = packed.read(exe_name)
    except (zipfile.BadZipFile, OSError) as error:
        _fail("cannot inspect the packaged component: " + str(error))
    if not isinstance(unsigned_manifest, dict):
        _fail("Windows build manifest details are missing")
    if not is_pe(executable) or sha256_bytes(executable) != unsigned_manifest.get("binary_sha256"):
        _fail("packaged Windows executable is not the tested unsigned build")
    return {"exe": exe_name}


def verify_packaged_zip(archive, config, evidence, *, unsigned_manifest=None,
                        release_caller=True):
    """Verify the packaged component ZIP carries the exact signed bytes and evidence."""
    original, signed = validate_evidence(evidence, config, release_caller=release_caller)
    prefix = config["repository"] + ".4dbase/Contents/"
    exe_name = prefix + "Resources/bin/Windows/" + config["cli"] + ".exe"
    evidence_name = exe_name + EVIDENCE_SUFFIX
    try:
        with zipfile.ZipFile(archive) as packed:
            names = set(packed.namelist())
            if evidence_name not in names or exe_name not in names:
                _fail("packaged component lacks the signed executable or its evidence")
            if packed.read(evidence_name) != evidence_bytes(evidence):
                _fail("packaged signing evidence differs from the accepted central evidence")
            executable = packed.read(exe_name)
    except (zipfile.BadZipFile, OSError) as error:
        _fail("cannot inspect the packaged component: " + str(error))
    if not is_pe(executable) or sha256_bytes(executable) != signed:
        _fail("packaged Windows executable is not the evidenced signed build")
    if unsigned_manifest is not None and unsigned_manifest.get("binary_sha256") != original:
        _fail("signed original does not match the tested Windows build manifest")
    return {"exe": exe_name, "evidence": evidence_name, "signed_sha256": signed}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("unsigned-input", "stage", "verify-zip"))
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--directory", type=Path, help="central signed artifact directory")
    parser.add_argument("--archive", type=Path, help="packaged component ZIP")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.root, initialized=True,
                             repository=os.environ.get("GITHUB_REPOSITORY"))
        if args.command == "unsigned-input":
            print(json.dumps(unsigned_input(args.root)))
        elif args.command == "stage":
            if args.directory is None:
                raise WindowsSigningError("stage requires --directory")
            print(json.dumps(stage_signed_windows(args.root, args.directory, config),
                             ensure_ascii=False))
        else:
            if args.directory is None or args.archive is None:
                raise WindowsSigningError("verify-zip requires --directory and --archive")
            evidence, _, _ = load_evidence(args.directory, config)
            print(json.dumps(verify_packaged_zip(args.archive, config, evidence),
                             ensure_ascii=False))
    except (ValueError, OSError, TypeError, KeyError) as error:
        print("Windows signing failed: " + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
