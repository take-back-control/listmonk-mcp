"""Bind Trivy to the built config; refuse critical, fixable and secret findings.

Unfixed OS findings remain visible in the report and summary; this gate does
not describe the image as vulnerability-free. No matching secret is printed.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


def oci_config_digest(layout: Path, metadata: dict[str, Any]) -> str:
    """Bind the built index to its sole platform config, excluding attestations.

    BuildKit omits containerimage.config.digest for an index with attestations.
    Never derive the expected config from the scan report being verified.
    """
    def blob(descriptor: dict[str, Any]) -> dict[str, Any]:
        digest = descriptor.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("invalid OCI descriptor digest")
        raw = (layout / "blobs" / "sha256" / digest.split(":")[1]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest.split(":")[1]:
            raise ValueError("OCI descriptor content digest mismatch")
        if type(descriptor.get("size")) is not int or descriptor["size"] != len(raw):
            raise ValueError("OCI descriptor size mismatch")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("OCI blob must be a JSON object")
        return value

    digest = metadata.get("containerimage.digest")
    catalog = json.loads((layout / "index.json").read_text())
    roots = catalog.get("manifests", [])
    if len(roots) != 1 or roots[0].get("digest") != digest:
        raise ValueError("OCI layout does not identify the sole built index")
    index = blob(roots[0])
    if index.get("mediaType") != "application/vnd.oci.image.index.v1+json":
        raise ValueError("built artifact is not an OCI index")
    platforms = [
        item for item in index.get("manifests", [])
        if item.get("platform", {}).get("os") == "linux"
        and item.get("platform", {}).get("architecture") == "amd64"
    ]
    if len(platforms) != 1:
        raise ValueError("built index must contain exactly one linux/amd64 image")
    manifest = blob(platforms[0])
    if manifest.get("mediaType") != "application/vnd.oci.image.manifest.v1+json":
        raise ValueError("platform descriptor is not an OCI image manifest")
    config_descriptor = manifest["config"]
    if config_descriptor.get("mediaType") != "application/vnd.oci.image.config.v1+json":
        raise ValueError("config descriptor is not an OCI image config")
    config = blob(config_descriptor)
    if config.get("os") != "linux" or config.get("architecture") != "amd64":
        raise ValueError("image config does not match the built platform")
    result = str(config_descriptor["digest"])
    if metadata.get("containerimage.config.digest", result) != result:
        raise ValueError("optional BuildKit config digest disagrees with the OCI image")
    return result


def verify(
    scan: dict[str, Any], version: str, config: str, secret_scan: dict[str, Any]
) -> dict[str, int]:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", config):
        raise ValueError("invalid expected config digest")
    for report in (scan, secret_scan):
        if (
            report.get("SchemaVersion") != 2
            or report.get("ArtifactType") != "container_image"
            or report.get("Metadata", {}).get("ImageID") != config
        ):
            raise ValueError("scan does not identify the exact built image config")
    results = scan.get("Results")
    if not isinstance(results, list) or not results:
        raise ValueError("missing scan results")
    if not any(r.get("Class") == "os-pkgs" and r.get("Packages") for r in results):
        raise ValueError("missing positive OS package inventory")
    packages = [p for r in results for p in r.get("Packages", [])]
    app = [p for p in packages if p.get("Name") == "listmonk-mcp"]
    if len(app) != 1 or app[0].get("Version") != version:
        raise ValueError("missing or conflicting application version inventory")
    findings = [v for r in results for v in r.get("Vulnerabilities", [])]
    # The pinned scanner retains package inventory even without secret matches.
    # Require it rather than accepting a metadata-only empty report.
    secret_results = secret_scan.get("Results")
    if not isinstance(secret_results, list) or not any(
        r.get("Class") == "os-pkgs" and r.get("Packages") for r in secret_results
    ):
        raise ValueError("missing positive secret-scan OS package inventory")
    secrets = sum(len(r.get("Secrets", [])) for r in secret_results)
    fixable = sum(bool(v.get("FixedVersion")) for v in findings)
    if any(v.get("Severity") not in {"HIGH", "CRITICAL"} for v in findings):
        raise ValueError("unexpected vulnerability scan severity scope")
    critical = sum(v.get("Severity") == "CRITICAL" for v in findings)
    if fixable or critical or secrets:
        raise ValueError(
            f"image gate refused: {fixable} fixable findings, {critical} critical, {secrets} secrets"
        )
    return {
        "packages": len(packages),
        "high_critical_findings": len(findings),
        "unfixed_findings": len(findings),
        "fixable_findings": 0,
        "critical_findings": 0,
        "secrets": 0,
    }


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == "--oci-config":
        try:
            print(oci_config_digest(Path(sys.argv[2]), json.loads(Path(sys.argv[3]).read_text())))
        except (ValueError, TypeError, KeyError, AttributeError, OSError) as error:
            raise SystemExit(f"OCI config resolution refused: {error}") from None
        return
    if len(sys.argv) != 5:
        raise SystemExit(
            "usage: verify_image_scan.py REPORT VERSION CONFIG_DIGEST SECRET_REPORT "
            "or --oci-config LAYOUT BUILDKIT_METADATA"
        )
    try:
        result = verify(
            json.loads(Path(sys.argv[1]).read_text()), sys.argv[2], sys.argv[3],
            json.loads(Path(sys.argv[4]).read_text()),
        )
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as error:
        raise SystemExit(f"image qualification refused: {error}") from None
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
