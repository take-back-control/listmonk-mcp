"""Negative controls for publishing the exact scanned image."""

import copy
import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

SPEC = importlib.util.spec_from_file_location(
    "image_scan_gate", Path(__file__).parents[1] / "scripts/verify_image_scan.py"
)
assert SPEC is not None and SPEC.loader is not None
GATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GATE)
CONFIG = "sha256:" + "a" * 64
REPORT = {
    "SchemaVersion": 2,
    "ArtifactType": "container_image",
    "Metadata": {"ImageID": CONFIG},
    "Results": [
        {"Class": "os-pkgs", "Packages": [{"Name": "libc6", "Version": "synthetic"}]},
        {"Class": "lang-pkgs", "Packages": [{"Name": "listmonk-mcp", "Version": "0.3.1"}]},
    ],
}


def test_reports_unfixed_findings_without_claiming_zero_vulnerabilities() -> None:
    report: dict[str, Any] = copy.deepcopy(REPORT)
    secrets: dict[str, Any] = copy.deepcopy(REPORT)
    report["Results"][0]["Vulnerabilities"] = [{"Severity": "HIGH"}]
    result = GATE.verify(report, "0.3.1", CONFIG, secrets)
    assert result["unfixed_findings"] == result["high_critical_findings"] == 1
    assert result["fixable_findings"] == 0


@pytest.mark.parametrize("defect", ["config", "empty", "os", "version", "duplicate", "fixable", "critical", "secret", "secret_config", "secret_shape", "secret_empty", "scope"])
def test_refuses_unbound_incomplete_or_unsafe_scan(defect: str) -> None:
    report: dict[str, Any] = copy.deepcopy(REPORT)
    secrets: dict[str, Any] = copy.deepcopy(REPORT)
    if defect == "config":
        report["Metadata"]["ImageID"] = "sha256:" + "b" * 64
    elif defect == "empty":
        report["Results"] = []
    elif defect == "os":
        report["Results"].pop(0)
    elif defect == "version":
        report["Results"][1]["Packages"][0]["Version"] = "0.3.0"
    elif defect == "duplicate":
        report["Results"][1]["Packages"] *= 2
    elif defect == "fixable":
        report["Results"][0]["Vulnerabilities"] = [{"Severity": "HIGH", "FixedVersion": "fixed"}]
    elif defect == "critical":
        report["Results"][0]["Vulnerabilities"] = [{"Severity": "CRITICAL"}]
    elif defect == "secret":
        secrets["Results"][0]["Secrets"] = [{"Severity": "MEDIUM", "Match": "synthetic never print"}]
    elif defect == "secret_config":
        secrets["Metadata"]["ImageID"] = "sha256:" + "b" * 64
    elif defect == "secret_shape":
        secrets["Results"] = None
    elif defect == "secret_empty":
        secrets.pop("Results")
    else:
        report["Results"][0]["Vulnerabilities"] = [{"Severity": "UNKNOWN"}]
    with pytest.raises(ValueError):
        GATE.verify(report, "0.3.1", CONFIG, secrets)


def oci_fixture(tmp_path: Path, defect: str = "") -> tuple[Path, dict[str, Any], str]:
    """BuildKit's attested shape: an index, image, and separate empty attestation config."""
    layout = tmp_path / "layout"
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def put(value: dict[str, Any], media_type: str) -> dict[str, Any]:
        raw = json.dumps(value, sort_keys=True).encode()
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        (blobs / digest.split(":")[1]).write_bytes(raw)
        return {"digest": digest, "size": len(raw), "mediaType": media_type}

    config = put(
        {"os": "linux", "architecture": "arm64" if defect == "wrong_config_platform" else "amd64"},
        "application/vnd.oci.image.config.v1+json",
    )
    empty_config = put({}, "application/vnd.oci.image.config.v1+json")
    if defect == "config_corruption":
        (blobs / config["digest"].split(":")[1]).write_bytes(b"{}")
    if defect == "config_missing":
        (blobs / config["digest"].split(":")[1]).unlink()
    if defect == "missing_size":
        del config["size"]
    if defect == "config_media_type":
        config["mediaType"] = "application/vnd.in-toto+json"
    image = put(
        {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "config": config, "layers": []},
        "application/vnd.oci.image.manifest.v1+json",
    )
    image["platform"] = {"os": "linux", "architecture": "amd64"}
    attestation = put(
        {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "config": empty_config, "layers": []},
        "application/vnd.oci.image.manifest.v1+json",
    )
    attestation["platform"] = {"os": "unknown", "architecture": "unknown"}
    attestation["annotations"] = {"vnd.docker.reference.type": "attestation-manifest"}
    if defect == "manifest_corruption":
        (blobs / image["digest"].split(":")[1]).write_bytes(b"{}")
    if defect == "manifest_size":
        image["size"] += 1
    if defect == "manifest_missing":
        (blobs / image["digest"].split(":")[1]).unlink()
    if defect == "unsafe_digest":
        image["digest"] = "../../not-a-blob"
    images = [attestation, image]  # Attestation first: selecting the first config is wrong.
    if defect == "duplicate_platform":
        images.append(image)
    if defect == "missing_platform":
        images = [attestation]
    root = put(
        {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": images},
        "application/vnd.oci.image.index.v1+json",
    )
    if defect == "index_corruption":
        (blobs / root["digest"].split(":")[1]).write_bytes(b"{}")
    if defect == "index_size":
        root["size"] += 1
    (layout / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [root]}))
    metadata = {"containerimage.digest": root["digest"]}
    if defect == "unbound_index":
        metadata["containerimage.digest"] = "sha256:" + "0" * 64
    if defect == "conflicting_shortcut":
        metadata["containerimage.config.digest"] = empty_config["digest"]
    return layout, metadata, str(config["digest"])


def test_attested_index_resolves_image_without_buildkit_config_shortcut(tmp_path: Path) -> None:
    layout, metadata, expected = oci_fixture(tmp_path)
    assert "containerimage.config.digest" not in metadata
    assert GATE.oci_config_digest(layout, metadata) == expected


@pytest.mark.parametrize("defect", [
    "index_corruption", "index_size", "unbound_index", "manifest_corruption",
    "manifest_size", "manifest_missing", "unsafe_digest", "duplicate_platform",
    "missing_platform", "config_corruption", "config_missing", "wrong_config_platform",
    "conflicting_shortcut", "missing_size", "config_media_type",
])
def test_oci_config_refuses_unbound_or_ambiguous_content(tmp_path: Path, defect: str) -> None:
    layout, metadata, _ = oci_fixture(tmp_path, defect)
    with pytest.raises((ValueError, OSError)):
        GATE.oci_config_digest(layout, metadata)


def test_actual_ci_config_command_accepts_attested_metadata(tmp_path: Path) -> None:
    layout, metadata, expected = oci_fixture(tmp_path)
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(json.dumps(metadata))
    repo = Path(__file__).parents[1]
    workflow = yaml.safe_load((repo / ".github/workflows/release.yml").read_text())
    step = next(s for s in workflow["jobs"]["release"]["steps"] if s.get("name") == "Bind the scan to the built image")
    command = next(line.strip() for line in step["run"].splitlines() if line.strip().startswith('CONFIG="'))
    command = command.replace("/tmp/listmonk-mcp.oci", str(layout)).replace("/tmp/listmonk-mcp-build-metadata.json", str(metadata_path))
    result = subprocess.run(["bash", "-eu", "-c", command + '\nprintf "%s" "$CONFIG"'], cwd=repo, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected
