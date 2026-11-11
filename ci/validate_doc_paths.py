from __future__ import annotations

import re
import sys
from pathlib import Path

PATH = re.compile(r"(?<![\w/])(?:ci|infra|scripts)/[A-Za-z0-9_.${}/-]+")
GENERATED_LOCAL_PATHS = {
	"infra/load-testing/k6/env.local.sh",
	"infra/maps/manifest.env",
}


def main() -> int:
	root = Path(__file__).resolve().parents[1]

	# Every feature owns one canonical README with its deployment and scaling
	# boundaries. Do not duplicate feature-level operational policy elsewhere.
	feature_root = root / "docs/features"
	heading = "## Initial production placement and scale-out (2026-11-11)"
	feature_errors: list[str] = []
	feature_dirs = sorted(path for path in feature_root.iterdir() if path.is_dir())
	if not feature_dirs:
		feature_errors.append("feature documentation directories are missing")
	for feature in feature_dirs:
		markdown = sorted(path.name for path in feature.glob("*.md"))
		if markdown != ["README.md"]:
			feature_errors.append(f"{feature.name}: exactly one README.md is required")
			continue
		content = (feature / "README.md").read_text(encoding="utf-8")
		if content.count(heading) != 1:
			feature_errors.append(f"{feature.name}: expected one initial production scale-out section")
			continue
		section = content.split(heading, 1)[1]
		labels = (
			(
				"**Owner-approved initial topology",
				"**Explicit availability exception accepted by the owner",
				"**Mandatory before initial production approval",
				"**Initial deployment implementation checkpoint",
				"**When and how to scale",
			)
			if feature.name == "maps"
			else (
				"**Planned placement (not runtime attestation):**",
				"**Initial failure boundary:**",
				"**Scaling triggers and path:**",
				"**Acceptance evidence:**",
			)
		)
		for label in labels:
			if label not in section:
				feature_errors.append(f"{feature.name}: missing scale-out policy marker: {label}")
	if feature_errors:
		print("Feature documentation or scale-out policy is incomplete:", file=sys.stderr)
		for error in feature_errors:
			print(f"- {error}", file=sys.stderr)
		return 1

	documents = [root / "README.md", *sorted((root / "docs").rglob("*.md"))]
	missing: list[str] = []
	checked: set[str] = set()
	for document in documents:
		for line_number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), 1):
			for match in PATH.findall(line):
				relative = match.rstrip(".,:;)`\"'")
				if "$" in relative or "{" in relative or relative in GENERATED_LOCAL_PATHS:
					continue
				checked.add(relative)
				if not (root / relative).exists():
					missing.append(f"{document.relative_to(root)}:{line_number}: {relative}")
	if missing:
		print("Documented repository paths are missing:", file=sys.stderr)
		for finding in missing:
			print(f"- {finding}", file=sys.stderr)
		return 1
	print(f"Documented repository paths: OK ({len(checked)} unique paths)")
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
