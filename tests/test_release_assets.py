"""Publication verifies downloaded bytes and full host contracts; gh is always mocked."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import release_assets
import test_delivery
import test_host_runner
import windows_signing
from build_provenance import record


class ReleaseAssetsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_delivery.DeliveryTests("test_matrix_only_selected_language")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.revision = "a" * 40
        contract = self.root / "tests/host/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text(json.dumps(test_host_runner.CONTRACT))
        archive = self.fixture.package()
        self.evidence = archive.with_suffix(".acceptance.json")
        with zipfile.ZipFile(archive) as packed:
            packaged = packed.read("example-component.4dbase/Contents/Resources/bin/Windows/"
                                   + self.fixture.config["cli"] + ".exe")
        self.report = {
            "schema": 1, "scope": "hosted", "commit": self.revision,
            "finished": True, "result": "partial", "release_ready": False,
            "configuration": self.fixture.config,
            "steps": {
                "assembly": {"status": "passed"}, "package": {"status": "passed"},
                "compile": {"status": "passed", "details": self.fixture.status},
                "source_host": {"status": "passed", "details": test_host_runner.valid_status(False)},
                "compiled_host": {"status": "passed", "details": test_host_runner.valid_status(True)},
                "signing": {"status": "not_run"},
                "windows_signing": {"status": "not_run"},
            },
            "assets": [{"path": "dist/" + archive.name, "sha256": release_assets.sha256(archive),
                        "bytes": archive.stat().st_size}],
        }
        for target in release_assets.TARGETS:
            details = {
                "target": target, "execution": "passed", "commit": self.revision,
                "source_sha256": release_assets.source_digest(self.root)}
            if target == "windows-x64":
                details["binary_sha256"] = windows_signing.sha256_bytes(packaged)
            self.report["steps"]["cli_test_" + target] = {"status": "passed", "details": details}
        self.report["artifact"] = self.report["assets"][0]
        self.save()

    def packaged_exe(self):
        archive = self.root / self.report["artifact"]["path"]
        with zipfile.ZipFile(archive) as packed:
            return packed.read("example-component.4dbase/Contents/Resources/bin/Windows/"
                               + self.fixture.config["cli"] + ".exe")

    def save(self):
        self.evidence.write_text(json.dumps(self.report))

    def save(self):
        self.evidence.write_text(json.dumps(self.report))

    def verify(self, signed=False):
        with patch.object(release_assets, "commit", return_value=self.revision):
            return release_assets.verify_assets(
                self.root, "owner/example-component", "0.1.0", self.revision, signed)

    def test_unsigned_exact_bytes_and_complete_contract_pass_without_secrets(self):
        with patch.dict("os.environ", {}, clear=True):
            assets = self.verify()
        self.assertEqual([path.name for path in assets],
                         ["example-component.zip", "example-component.acceptance.json"])

    def test_false_finished_wrong_commit_and_source_shaped_host_are_rejected(self):
        original = copy.deepcopy(self.report)
        for field, value in (("finished", False), ("finished", 1), ("commit", "b" * 40),
                             ("result", "failed"), ("scope", "local")):
            self.report = {**copy.deepcopy(original), field: value}
            self.save()
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.verify()
        self.report = original
        self.report["steps"]["compiled_host"]["details"]["compiled"] = False
        self.save()
        with self.assertRaisesRegex(ValueError, "exact compiled"):
            self.verify()

    def test_missing_negative_assertion_and_compiler_provenance_fail(self):
        original = copy.deepcopy(self.report)
        del self.report["steps"]["source_host"]["details"]["rejectedNul"]
        self.save()
        with self.assertRaisesRegex(ValueError, "missing host contract"):
            self.verify()
        self.report = original
        del self.report["steps"]["compile"]["details"]["output_sha256"]
        self.save()
        with self.assertRaisesRegex(ValueError, "compiler targets"):
            self.verify()

    def test_cross_only_or_other_source_native_evidence_fails(self):
        details = self.report["steps"]["cli_test_windows-x64"]["details"]
        original = details.copy()
        for field, value in (("execution", "not_run"), ("commit", "b" * 40),
                             ("source_sha256", "0" * 64)):
            details.clear()
            details.update({**original, field: value})
            self.save()
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "native build evidence"):
                self.verify()

    def test_tampered_extra_or_traversal_assets_fail(self):
        archive = self.root / self.report["artifact"]["path"]
        original = archive.read_bytes()
        archive.write_bytes(original + b"tamper")
        with self.assertRaisesRegex(ValueError, "accepted bytes"):
            self.verify()
        archive.write_bytes(original)
        self.report["assets"][0]["path"] = "../outside.zip"
        self.save()
        with self.assertRaisesRegex(ValueError, "exact policy-required"):
            self.verify()
        self.report["assets"][0]["path"] = "dist/" + archive.name
        self.save()
        (archive.parent / "unexpected.zip").write_bytes(b"unvalidated")
        with self.assertRaisesRegex(ValueError, "unvalidated assets"):
            self.verify()

    def stage_signed(self, caller=None, *, flip_zip=False, tamper_evidence=False):
        """Stage a synthetic central signing artifact and run publication verification."""
        with patch.object(windows_signing, "REPOSITORY", "owner/example-component"), patch.object(
                windows_signing, "REPOSITORY_ID", "123"):
            config = self.fixture.config
            exe = config["cli"] + ".exe"
            exe_bytes = self.packaged_exe()
            signed_bytes = exe_bytes[:-4] + b"sig!"
            executable = self.root / "build" / "windows-x64" / exe
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.write_bytes(exe_bytes)
            record(self.root, "windows-x64", executable, True, "synthetic test compiler")
            directory = self.root / "central-signed"
            (directory / "original").mkdir(parents=True, exist_ok=True)
            (directory / "signed").mkdir(parents=True, exist_ok=True)
            (directory / "original" / exe).write_bytes(exe_bytes)
            (directory / "signed" / exe).write_bytes(signed_bytes)
            evidence = {
                "schema_version": 1,
                "source": {
                    "repository": "owner/example-component", "repository_id": "123",
                    "owner_id": windows_signing.OWNER_ID,
                    "workflow_ref": windows_signing.caller_refs()[0] if caller == "canary"
                    else windows_signing.release_caller_ref(),
                    "service_workflow_ref": windows_signing.SERVICE_WORKFLOW_REF,
                    "ref": "refs/heads/main", "event": "workflow_dispatch",
                    "commit": "a" * 40, "run_id": "12", "run_attempt": "1",
                    "artifact_id": "34", "artifact_sha256": "b" * 64,
                    "policy_ref": windows_signing.SERVICE_POLICY_REF, "policy_sha": "c" * 40,
                },
                "files": [{
                    "path": exe,
                    "original_sha256": windows_signing.sha256_bytes(exe_bytes),
                    "signed_sha256": windows_signing.sha256_bytes(signed_bytes),
                    "signature": {
                        "valid": True, "timestamped": True,
                        "subject": windows_signing.PUBLISHER_SUBJECT,
                        "profile_eku": windows_signing.PROFILE_EKU,
                        "signer_root_sha256": windows_signing.SIGNER_ROOT_SHA256,
                        "timestamp_root_sha256": windows_signing.TIMESTAMP_ROOT_SHA256,
                    },
                }],
            }
            (directory / "evidence.json").write_bytes(windows_signing.evidence_bytes(evidence))
            details = windows_signing.stage_signed_windows(self.root, directory, config)
            self.fixture.write_status()  # staging changes the component inputs before packaging
            self.fixture.package()
            archive = self.root / self.report["artifact"]["path"]
            if flip_zip:
                with zipfile.ZipFile(archive) as packed:
                    contents = {name: packed.read(name) for name in packed.namelist()}
                contents["example-component.4dbase/Contents/Resources/bin/Windows/" + exe] = exe_bytes
                with zipfile.ZipFile(archive, "w") as packed:
                    for name, data in contents.items():
                        packed.writestr(name, data)
            if tamper_evidence:
                with zipfile.ZipFile(archive) as packed:
                    contents = {name: packed.read(name) for name in packed.namelist()}
                key = ("example-component.4dbase/Contents/Resources/bin/Windows/" + exe
                       + windows_signing.EVIDENCE_SUFFIX)
                contents[key] = contents[key] + b" "
                with zipfile.ZipFile(archive, "w") as packed:
                    for name, data in contents.items():
                        packed.writestr(name, data)
            self.report["assets"][0].update(
                sha256=release_assets.sha256(archive), bytes=archive.stat().st_size)
            self.report["steps"]["windows_signing"] = {"status": "passed", "details": details}
            self.save()
            return self.verify()

    def test_windows_signed_zip_binds_central_evidence_to_the_tested_build(self):
        assets = self.stage_signed()
        self.assertEqual([path.name for path in assets],
                         ["example-component.zip", "example-component.acceptance.json"])

    def stage_signed_expect_failure(self, regex, **options):
        with self.assertRaisesRegex(ValueError, regex):
            self.stage_signed(**options)

    def test_canary_signed_evidence_cannot_publish_a_release(self):
        self.stage_signed_expect_failure("does not bind the approved caller", caller="canary")

    def test_zip_without_the_evidenced_signed_bytes_is_rejected(self):
        self.stage_signed_expect_failure("not the evidenced signed build", flip_zip=True)

    def test_tampered_zip_evidence_is_rejected(self):
        self.stage_signed_expect_failure("evidence differs", tamper_evidence=True)

    def test_missing_windows_signing_step_is_rejected(self):
        self.stage_signed()
        del self.report["steps"]["windows_signing"]
        self.save()
        with self.assertRaisesRegex(ValueError, "windows signing acceptance step"):
            self.verify()

    def test_policy_cannot_downgrade_or_approve_missing_signed_assets(self):
        with self.assertRaisesRegex(ValueError, "signing"):
            self.verify(signed=True)
        self.report["steps"]["signing"] = {"status": "passed"}
        self.report["steps"]["signing_proof"] = {"status": "passed"}
        self.report["steps"]["unsigned_compiled_host"] = {
            "status": "passed", "details": test_host_runner.valid_status(True)}
        self.save()
        with self.assertRaisesRegex(ValueError, "unsigned publication"):
            self.verify()
        with self.assertRaisesRegex(ValueError, "policy-required"):
            self.verify(signed=True)

    def test_publication_rechecks_version_policy_without_secrets(self):
        (self.root / "release-policy.json").write_text(
            '{"schema":1,"apple_notarized_versions":["0.1.0"]}')
        with self.assertRaisesRegex(ValueError, "cannot downgrade"):
            self.verify()

    def signed_assets(self):
        name = "example-component"
        dmg = self.root / "dist" / (name + ".dmg")
        dmg.write_bytes(b"synthetic DMG, not Apple evidence")
        proof = {
            "schema": 1, "version": "0.1.0", "sourceSHA": self.revision, "releaseTag": "0.1.0",
            "unsignedCompileInputSHA256": self.fixture.status["input_sha256"],
            "unsignedZIPHashSHA256": "0" * 64, "hostValidation": "required-after-signing",
            "notarization": {"status": "Accepted", "submissionUUID": "12345678-1234-4321-8765-123456789abc"},
            "dmg": {"stapled": True, "validated": True, "sha256": release_assets.sha256(dmg)},
            "zip": {"stapled": False, "notarizedViaDMG": True, "origin": "final-mounted-accepted-DMG",
                    "sha256": self.report["artifact"]["sha256"]},
            "signedFiles": [{"path": path, "verified": True} for path in (
                "Contents/Resources/bin/macOS/example-cli", "Contents/Libraries/lib4d-arm64.dylib")],
        }
        signing = dmg.with_name(name + "-signing.json")
        signing.write_text(json.dumps(proof))
        self.report["unsigned_artifact"] = {"path": "dist/" + name + ".zip", "sha256": "0" * 64}
        self.report["steps"]["signing"] = {"status": "passed"}
        self.report["steps"]["signing_proof"] = {"status": "passed", "details": proof}
        self.report["steps"]["unsigned_compiled_host"] = {
            "status": "passed", "details": test_host_runner.valid_status(True)}
        self.report["assets"] += [
            {"path": "dist/" + path.name, "sha256": release_assets.sha256(path),
             "bytes": path.stat().st_size} for path in (dmg, signing)]
        self.save()
        return signing, proof

    def test_signed_publication_requires_proof_and_separate_final_host(self):
        signing, proof = self.signed_assets()
        self.assertEqual(len(self.verify(signed=True)), 4)
        original = copy.deepcopy(proof)
        for section, field, value in (
                ("", "releaseTag", "v0.1.0"),
                ("notarization", "status", "Rejected"), ("notarization", "submissionUUID", "bad"),
                ("dmg", "stapled", False), ("dmg", "validated", 1), ("dmg", "sha256", "0" * 64),
                ("zip", "origin", "staged-copy"), ("zip", "stapled", True)):
            altered = copy.deepcopy(original)
            if section:
                altered[section][field] = value
            else:
                altered[field] = value
            signing.write_text(json.dumps(altered))
            asset = self.report["assets"][-1]
            asset.update(sha256=release_assets.sha256(signing), bytes=signing.stat().st_size)
            self.save()
            with self.subTest(section=section, field=field), self.assertRaises(ValueError):
                self.verify(signed=True)
        proof = copy.deepcopy(original)
        proof["signedFiles"][0]["verified"] = False
        signing.write_text(json.dumps(proof))
        self.report["assets"][-1].update(
            sha256=release_assets.sha256(signing), bytes=signing.stat().st_size)
        self.save()
        with self.assertRaisesRegex(ValueError, "verified CLI"):
            self.verify(signed=True)

    def test_gh_receives_only_verified_literal_assets_and_existing_tag(self):
        with patch.object(release_assets, "commit", return_value=self.revision), patch.object(
                release_assets, "verify_tag") as tag, patch.object(
                release_assets.subprocess, "run") as run:
            release_assets.publish(self.root, "owner/example-component", "0.1.0", self.revision)
        tag.assert_called_once_with(self.root, "0.1.0", self.revision)
        arguments = run.call_args.args[0]
        self.assertEqual(arguments[:4], ["gh", "release", "create", "0.1.0"])
        self.assertIn("--verify-tag", arguments)
        self.assertIn(str(self.evidence), arguments)
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertNotIn("*.zip", arguments)

    def test_release_secret_gate_and_manual_escalation_are_explicit(self):
        workflow = (ROOT / ".github/workflows/publish.yml").read_text()
        unsigned = workflow.split("name: Build and accept the component without Apple secrets")[1].split(
            "name: Sign, notarize, staple")[0]
        self.assertIn("apple_signing == 'false'", unsigned)
        self.assertNotIn("secrets.", unsigned)
        self.assertIn("--windows-signing artifacts/windows-signed", unsigned)
        signed = workflow.split("name: Sign, notarize, staple")[1].split(
            "uses: actions/upload-artifact")[0]
        self.assertIn("apple_signing == 'true'", signed)
        self.assertEqual(signed.count("secrets."), 7)
        self.assertIn("--require-apple-signing", signed)
        self.assertIn("--windows-signing artifacts/windows-signed", signed)
        self.assertIn("require_apple_signing:", workflow)
        self.assertIn("--require-windows-signing", workflow)
        self.assertIn("scripts/release_assets.py", workflow)
        self.assertNotIn("continue-on-error", workflow)
        self.assertIn(
            "windows-unsigned-${{ github.run_id }}-${{ github.run_attempt }}", workflow)
        self.assertIn(
            "miyako/4d-windows-signing/.github/workflows/sign-windows.yml@"
            "64b109de5473650452815bffe045dc2006abfaf4", workflow)

    def test_new_tag_is_created_only_after_assets_pass_and_before_release(self):
        order = []
        with patch.object(release_assets, "verify_assets", side_effect=lambda *args: order.append("assets") or [
                self.evidence]), patch.object(
                release_assets, "create_release_tag", side_effect=lambda *args: order.append("tag")), patch.object(
                release_assets.subprocess, "run", side_effect=lambda *args, **kwargs: order.append("release")):
            release_assets.publish(self.root, "owner/example-component", "0.1.0",
                                   self.revision, create_tag=True)
        self.assertEqual(order, ["assets", "tag", "release"])

    def test_invalid_assets_or_tag_collision_never_create_release(self):
        with patch.object(release_assets, "verify_assets", side_effect=ValueError("asset mismatch")), patch.object(
                release_assets, "create_release_tag") as tag, patch.object(
                release_assets.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "asset mismatch"):
                release_assets.publish(self.root, "owner/example-component", "0.1.0",
                                       self.revision, create_tag=True)
            tag.assert_not_called()
            run.assert_not_called()
        with patch.object(release_assets, "verify_assets", return_value=[self.evidence]), patch.object(
                release_assets, "create_release_tag", side_effect=ValueError("collision")), patch.object(
                release_assets.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "collision"):
                release_assets.publish(self.root, "owner/example-component", "0.1.0",
                                       self.revision, create_tag=True)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
