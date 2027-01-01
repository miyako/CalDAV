"""Windows Authenticode evidence must be centrally bound, never locally invented."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import accept_hosted
import test_delivery
import verify_signed_windows_artifact
import windows_signing
from build_provenance import record, sha256


class WindowsSigningTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_delivery.DeliveryTests("test_matrix_only_selected_language")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.config = self.fixture.config
        self.exe_bytes = test_delivery.synthetic_pe()
        self.signed_bytes = self.exe_bytes[:-4] + b"sig!"
        self.tool = self.root / "tool4d"
        self.tool.write_bytes(b"synthetic tool4d")
        self.tool.chmod(0o755)
        for target in ("macos-x64", "macos-arm64"):
            executable = self.root / "build" / target / "example-cli"
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.write_bytes(b"native slice")
            record(self.root, target, executable, True, "synthetic test compiler")
        self.build()
        self.repo_patch = [
            patch.object(windows_signing, "REPOSITORY", "owner/example-component"),
            patch.object(windows_signing, "REPOSITORY_ID", "123"),
            patch.object(verify_signed_windows_artifact, "REPOSITORY", "owner/example-component"),
            patch.object(verify_signed_windows_artifact, "REPOSITORY_ID", "123"),
        ]
        for item in self.repo_patch:
            item.start()
            self.addCleanup(item.stop)

    def build(self):
        executable = self.root / "build" / "windows-x64" / (self.config["cli"] + ".exe")
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_bytes(self.exe_bytes)
        record(self.root, "windows-x64", executable, True, "synthetic test compiler")

    def evidence(self, *, caller=None, mutate=None, original=None, signed=None):
        digest = lambda data: windows_signing.sha256_bytes(data)
        evidence = {
            "schema_version": 1,
            "source": {
                "repository": windows_signing.REPOSITORY,
                "repository_id": windows_signing.REPOSITORY_ID,
                "owner_id": windows_signing.OWNER_ID,
                "workflow_ref": caller or windows_signing.caller_refs()[0],
                "service_workflow_ref": windows_signing.SERVICE_WORKFLOW_REF,
                "ref": "refs/heads/main",
                "event": "workflow_dispatch",
                "commit": "a" * 40,
                "run_id": "123",
                "run_attempt": "1",
                "artifact_id": "456",
                "artifact_sha256": "b" * 64,
                "policy_ref": windows_signing.SERVICE_POLICY_REF,
                "policy_sha": "c" * 40,
            },
            "files": [{
                "path": self.config["cli"] + ".exe",
                "original_sha256": digest(original if original is not None else self.exe_bytes),
                "signed_sha256": digest(signed if signed is not None else self.signed_bytes),
                "signature": {
                    "valid": True, "timestamped": True,
                    "subject": windows_signing.PUBLISHER_SUBJECT,
                    "profile_eku": windows_signing.PROFILE_EKU,
                    "signer_root_sha256": windows_signing.SIGNER_ROOT_SHA256,
                    "timestamp_root_sha256": windows_signing.TIMESTAMP_ROOT_SHA256,
                },
            }],
        }
        if mutate is not None:
            mutate(evidence)
        return evidence

    def artifact(self, *, evidence=None, original=None, signed=None, layout=None):
        directory = self.root / "central-signed"
        exe = self.config["cli"] + ".exe"
        if directory.exists():
            import shutil
            shutil.rmtree(directory)
        (directory / "original").mkdir(parents=True)
        (directory / "signed").mkdir()
        (directory / "original" / exe).write_bytes(
            self.exe_bytes if original is None else original)
        (directory / "signed" / exe).write_bytes(
            self.signed_bytes if signed is None else signed)
        (directory / "evidence.json").write_bytes(windows_signing.evidence_bytes(
            evidence if evidence is not None else self.evidence()))
        if layout is not None:
            layout(directory, exe)
        return directory

    def stage(self, **options):
        return windows_signing.stage_signed_windows(self.root, self.artifact(**options), self.config)

    def test_staged_component_binds_evidence_and_exact_signed_bytes(self):
        details = self.stage()
        exe, evidence_path = windows_signing.component_paths(
            self.config, self.root / "component" / self.config["repository"])
        self.assertEqual(exe.read_bytes(), self.signed_bytes)
        self.assertEqual(exe.stat().st_mode & 0o777, 0o755)
        evidence = details["evidence"]
        self.assertEqual(evidence_path.read_bytes(), windows_signing.evidence_bytes(evidence))
        self.assertEqual(evidence_path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(details["original_sha256"], sha256(
            self.root / "build" / "windows-x64" / (self.config["cli"] + ".exe")))
        self.assertEqual(details["staged"], [
            exe.relative_to(self.root).as_posix(), evidence_path.relative_to(self.root).as_posix()])

    def test_evidence_identity_and_signature_metadata_are_pinned(self):
        mutations = {
            "repository": lambda e: e["source"].__setitem__("repository", "owner/other"),
            "repository_id": lambda e: e["source"].__setitem__("repository_id", "124"),
            "owner_id": lambda e: e["source"].__setitem__("owner_id", "999"),
            "caller": lambda e: e["source"].__setitem__(
                "workflow_ref", "owner/example-component/.github/workflows/build.yml@refs/heads/main"),
            "service": lambda e: e["source"].__setitem__(
                "service_workflow_ref", windows_signing.SERVICE_WORKFLOW_REF[:-1] + "0"),
            "policy_ref": lambda e: e["source"].__setitem__(
                "policy_ref", windows_signing.SERVICE_POLICY_REF[:-1] + "0"),
            "ref": lambda e: e["source"].__setitem__("ref", "refs/heads/dev"),
            "event": lambda e: e["source"].__setitem__("event", "push"),
            "commit": lambda e: e["source"].__setitem__("commit", "short"),
            "run_id": lambda e: e["source"].__setitem__("run_id", "0"),
            "artifact_sha": lambda e: e["source"].__setitem__("artifact_sha256", "b" * 63),
            "policy_sha": lambda e: e["source"].__setitem__("policy_sha", "c" * 39),
            "files": lambda e: e.__setitem__("files", e["files"] * 2),
            "path": lambda e: e["files"][0].__setitem__("path", "other.exe"),
            "same_digest": lambda e: e["files"][0].__setitem__(
                "signed_sha256", e["files"][0]["original_sha256"]),
            "subject": lambda e: e["files"][0]["signature"].__setitem__("subject", "CN=Other"),
            "eku": lambda e: e["files"][0]["signature"].__setitem__("profile_eku", "1.2.3"),
            "root": lambda e: e["files"][0]["signature"].__setitem__(
                "signer_root_sha256", "0" * 64),
            "valid": lambda e: e["files"][0]["signature"].__setitem__("valid", False),
            "timestamped": lambda e: e["files"][0]["signature"].__setitem__("timestamped", None),
            "signature_type": lambda e: e["files"][0].__setitem__("signature", "valid"),
            "schema": lambda e: e.__setitem__("schema_version", 2),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name), self.assertRaises(ValueError):
                windows_signing.validate_evidence(self.evidence(mutate=mutate), self.config)

    def test_release_verification_requires_the_publish_caller(self):
        evidence = self.evidence(caller=windows_signing.caller_refs()[0])
        windows_signing.validate_evidence(evidence, self.config)
        with self.assertRaises(ValueError):
            windows_signing.validate_evidence(evidence, self.config, release_caller=True)

    def test_layout_and_byte_failures_are_rejected(self):
        exe = self.config["cli"] + ".exe"
        layouts = {
            "missing original": lambda d, name: (d / "original" / name).unlink(),
            "missing evidence": lambda d, name: (d / "evidence.json").unlink(),
            "extra file": lambda d, name: (d / "original" / "notes.txt").write_text("x"),
            "traversal file": lambda d, name: (d / "original").joinpath("../outside").write_text("x"),
        }
        for name, layout in layouts.items():
            with self.subTest(layout=name), self.assertRaises(ValueError):
                self.stage(layout=layout)
        link = self.root / "central-signed" / "signed" / "link"
        with self.subTest(layout="symlink"):
            self.stage()
            if link.exists():
                link.unlink()
            link.symlink_to(self.root / "central-signed" / "signed" / exe)
            with self.assertRaises(ValueError):
                windows_signing.load_evidence(self.root / "central-signed", self.config)
            link.unlink()
        cases = {
            "original hash": dict(original=self.exe_bytes + b"x"),
            "signed hash": dict(signed=self.signed_bytes + b"x"),
            "original is not PE": dict(
                original=b"garbage",
                evidence=self.evidence(original=b"garbage", mutate=lambda e: e["files"][0].__setitem__(
                    "original_sha256", windows_signing.sha256_bytes(b"garbage")))),
            "signed is not PE": dict(
                signed=b"garbage",
                evidence=self.evidence(signed=b"garbage", mutate=lambda e: e["files"][0].__setitem__(
                    "signed_sha256", windows_signing.sha256_bytes(b"garbage")))),
        }
        for name, options in cases.items():
            with self.subTest(bytes=name), self.assertRaises(ValueError):
                self.stage(**options)

    def test_stage_requires_the_tested_build_manifest(self):
        manifest = self.root / "build" / "windows-x64" / "build-manifest.json"
        content = json.loads(manifest.read_text())
        manifest.unlink()
        with self.subTest(state="missing"), self.assertRaisesRegex(ValueError, "manifest"):
            self.stage()
        self.build()
        manifest.write_text(json.dumps({**content, "binary_sha256": "0" * 64}))
        with self.subTest(state="mismatch"), self.assertRaisesRegex(ValueError, "manifest"):
            self.stage()
        self.build()

    def test_stale_evidence_is_rejected_before_unsigned_assembly(self):
        evidence_file = windows_signing.component_paths(
            self.config, self.root / "component" / self.config["repository"])[1]
        windows_signing.reject_stale_evidence(self.config, self.root / "component" / self.config["repository"])
        evidence_file.write_bytes(b"stale")
        with self.assertRaisesRegex(ValueError, "stale"):
            windows_signing.reject_stale_evidence(
                self.config, self.root / "component" / self.config["repository"])

    def test_unsigned_input_requires_native_execution(self):
        with patch("build_provenance.commit", return_value=None), patch.dict(
                "os.environ", {"GITHUB_REPOSITORY": "owner/example-component"}):
            report = windows_signing.unsigned_input(self.root)
            self.assertEqual(report["binary_sha256"], sha256(
                self.root / "build" / "windows-x64" / (self.config["cli"] + ".exe")))
            manifest = self.root / "build" / "windows-x64" / "build-manifest.json"
            content = json.loads(manifest.read_text())
            manifest.write_text(json.dumps({**content, "execution": "not_run"}))
            with self.assertRaisesRegex(ValueError, "execution"):
                windows_signing.unsigned_input(self.root)

    def test_verify_signed_windows_artifact_module_binds_run_and_bytes(self):
        import verify_signed_windows_artifact as module
        directory = self.artifact(evidence=self.evidence(
            caller=windows_signing.caller_refs()[1],
            mutate=lambda e: e["source"].update(
                commit="d" * 40, run_id="77", run_attempt="2", artifact_id="66",
                artifact_sha256="f" * 64)))
        expected = {
            "workflow_ref": windows_signing.caller_refs()[1],
            "run_id": "77", "run_attempt": "2", "head_sha": "d" * 40,
            "artifact_id": "88", "artifact_digest": "sha256:" + "e" * 64,
            "unsigned_artifact_id": "66", "unsigned_artifact_digest": "f" * 64,
        }
        run = {"id": 77, "run_attempt": 2, "event": "workflow_dispatch",
               "path": ".github/workflows/publish.yml", "head_branch": "main",
               "head_sha": "d" * 40, "repository": {"id": "123"}}
        artifact = {"id": "88", "expired": False, "digest": "sha256:" + "e" * 64,
                    "name": "windows-signed-77-2",
                    "workflow_run": {"id": 77, "head_sha": "d" * 40, "repository_id": "123"}}
        module._verify_run(run, expected)
        module._verify_artifact_metadata(artifact, expected)
        evidence = module._verify_artifact_files(directory, expected, self.config)
        self.assertEqual(evidence["files"][0]["signed_sha256"],
                         windows_signing.sha256_bytes(self.signed_bytes))
        bad_run = {**run, "head_branch": "dev"}
        with self.assertRaises(ValueError):
            module._verify_run(bad_run, expected)
        bad_artifact = {**artifact, "digest": "sha256:" + "0" * 64}
        with self.assertRaises(ValueError):
            module._verify_artifact_metadata(bad_artifact, expected)

    def host(self, root, tool, component=None):
        self.host_calls.append(component is not None)
        return {"success": True, "finished": True, "compiled": component is not None}

    def accept(self, windows_dir):
        self.host_calls = []
        with patch.object(accept_hosted, "require_tool4d_host"), patch.object(
                accept_hosted, "assemble"), patch.object(
                accept_hosted, "compile_component", return_value=self.fixture.status), patch.object(
                accept_hosted, "test_4d", side_effect=self.host), patch.object(
                accept_hosted.subprocess, "run",
                return_value=__import__("subprocess").CompletedProcess([], 0, "tool4d 20.7\n", "")), patch(
                "build_provenance.commit", return_value=None), patch.object(
                accept_hosted, "commit", return_value="a" * 40):
            return accept_hosted.accept(self.root, "owner/example-component",
                                        self.tool, "0.1.0", windows_signing=windows_dir)

    def test_full_acceptance_embeds_windows_signing_evidence_in_the_zip(self):
        directory = self.artifact(evidence=self.evidence(
            caller=windows_signing.release_caller_ref()))
        self.stage(evidence=self.evidence(caller=windows_signing.release_caller_ref()))
        self.fixture.write_status()  # staging changes the component inputs before compile
        report = self.accept(directory)
        self.assertTrue(report["finished"])
        self.assertEqual(report["steps"]["windows_signing"]["status"], "passed")
        details = report["steps"]["windows_signing"]["details"]
        archive = self.root / report["artifact"]["path"]
        result = windows_signing.verify_packaged_zip(
            archive, self.config, details["evidence"],
            unsigned_manifest=report["steps"]["cli_test_windows-x64"]["details"],
            release_caller=True)
        self.assertIn("evidence", result["evidence"])
        with zipfile.ZipFile(archive) as packed:
            self.assertIn("example-component.4dbase/Contents/Resources/bin/Windows/"
                          + self.config["cli"] + ".exe.signing-evidence.json", packed.namelist())

    def test_acceptance_without_windows_signing_marks_the_step_not_run(self):
        report = self.accept(None)
        self.assertEqual(report["steps"]["windows_signing"],
                         {"status": "not_run", "reason": "not exercised"})
        self.assertEqual(self.host_calls, [False, True])


if __name__ == "__main__":
    unittest.main()
