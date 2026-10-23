from __future__ import annotations

import argparse
import ast
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEGIN = "<!-- BEGIN CODE-DERIVED ENDPOINTS -->"
END = "<!-- END CODE-DERIVED ENDPOINTS -->"

FEATURE_DOCS = {
	"accounts": "docs/features/accounts/README.md",
	"activity": "docs/features/activity/README.md",
	"ads": "docs/features/ads/README.md",
	"analytics_pipeline": "docs/features/analytics/README.md",
	"auth": "docs/features/authentication/README.md",
	"calls": "docs/features/calls/README.md",
	"catalog": "docs/features/catalog/README.md",
	"chat": "docs/features/chat/README.md",
	"live": "docs/features/live/README.md",
	"localization": "docs/features/localization/README.md",
	"maps": "docs/features/maps/README.md",
	"media": "docs/features/media/README.md",
	"notifications": "docs/features/notifications/README.md",
	"reports": "docs/features/reports/README.md",
	"reviews": "docs/features/reviews/README.md",
	"saved_search": "docs/features/saved-search/README.md",
	"search_ranking": "docs/features/search-ranking/README.md",
	"sellers": "docs/features/sellers/README.md",
	"shorts": "docs/features/shorts/README.md",
	"social": "docs/features/social/README.md",
	"verification": "docs/features/verification/README.md",
	"wishlist": "docs/features/wishlist/README.md",
}

REQUIRED_HARDENED_FEATURE_SECTIONS = (
	"## Overview",
	"## Responsibilities",
	"## Boundaries",
	"## Architecture",
	"## Data Model",
	"## Fields",
	"## API",
	"## Cross-feature Dependencies",
	"## Transaction / Concurrency Model",
	"## Caching",
	"## Performance / Scalability",
	"## Testing",
)

SINGLE_FILE_FEATURE_DOCS = {
	"calls": "docs/features/calls/README.md",
	"livekit": "docs/features/livekit/README.md",
	"video_processing": "docs/features/video-processing/README.md",
	"live": "docs/features/live/README.md",
	"reports": "docs/features/reports/README.md",
	"moderation": "docs/features/moderation/README.md",
	"analytics": "docs/features/analytics/README.md",
	"activity": "docs/features/activity/README.md",
	"chat": "docs/features/chat/README.md",
	"diagnostics": "docs/features/diagnostics/README.md",
	"accounts": "docs/features/accounts/README.md",
	"ads": "docs/features/ads/README.md",
	"auth": "docs/features/authentication/README.md",
	"catalog": "docs/features/catalog/README.md",
	"localization": "docs/features/localization/README.md",
	"maps": "docs/features/maps/README.md",
	"media": "docs/features/media/README.md",
	"notifications": "docs/features/notifications/README.md",
	"reviews": "docs/features/reviews/README.md",
	"saved_search": "docs/features/saved-search/README.md",
	"search_ranking": "docs/features/search-ranking/README.md",
	"sellers": "docs/features/sellers/README.md",
	"social": "docs/features/social/README.md",
	"verification": "docs/features/verification/README.md",
	"wishlist": "docs/features/wishlist/README.md",
	"shorts": "docs/features/shorts/README.md",
}

PLATFORM_DOCS = {
	"translation": "docs/production/translation.md",
	"livekit": "docs/features/livekit/README.md",
	"moderation": "docs/features/moderation/README.md",
	"video_processing": "docs/features/video-processing/README.md",
	"metrics": "docs/api/internal.md",
	"health": "docs/features/diagnostics/README.md",
}

DOMAIN_LABELS = {
	"translation": "Translation",
	"accounts": "Accounts",
	"activity": "Activity",
	"ads": "Ads",
	"analytics_pipeline": "Analytics Pipeline",
	"auth": "Auth",
	"calls": "Calls",
	"catalog": "Catalog",
	"chat": "Chat",
	"live": "Live",
	"livekit": "LiveKit",
	"localization": "Localization",
	"maps": "Maps",
	"media": "Media",
	"metrics": "Private Metrics",
	"health": "Infrastructure Health",
	"moderation": "Moderation",
	"notifications": "Notifications",
	"reports": "Reports",
	"reviews": "Reviews",
	"saved_search": "Saved Search",
	"search_ranking": "Search/Ranking",
	"sellers": "Sellers",
	"shorts": "Shorts",
	"social": "Social",
	"verification": "Verification",
	"video_processing": "Video Processing",
	"wishlist": "Wishlist",
}


@dataclass(frozen=True)
class Endpoint:
	domain: str
	function: str
	route: str
	methods: tuple[str, ...]
	allow_guest: bool
	source: str
	versioned: bool

	@property
	def method_label(self) -> str:
		return "/".join(self.methods) if self.methods else "Any*"

	@property
	def access_label(self) -> str:
		return "Guest allowed" if self.allow_guest else "Session required"

	@property
	def audience_label(self) -> str:
		if self.domain == "health":
			return "Infrastructure probe"
		if self.domain == "metrics":
			return "Private monitoring"
		if self.domain == "livekit" and self.function == "handle_webhook":
			return "Provider webhook"
		if self.domain == "notifications" and self.function == "handle_delivery_callback":
			return "Signed callback"
		if self.function == "handle_callback" and self.domain in {
			"analytics_pipeline",
			"moderation",
			"search_ranking",
			"video_processing",
		}:
			return "Signed callback"
		return "Client"


def _whitelist_metadata(decorator: ast.expr) -> tuple[bool, tuple[str, ...]] | None:
	if isinstance(decorator, ast.Attribute):
		if (
			isinstance(decorator.value, ast.Name)
			and decorator.value.id == "frappe"
			and decorator.attr == "whitelist"
		):
			return False, ()
		return None
	if not isinstance(decorator, ast.Call):
		return None
	func = decorator.func
	if not (
		isinstance(func, ast.Attribute)
		and isinstance(func.value, ast.Name)
		and func.value.id == "frappe"
		and func.attr == "whitelist"
	):
		return None

	allow_guest = False
	methods: tuple[str, ...] = ()
	for keyword in decorator.keywords:
		if keyword.arg == "allow_guest" and isinstance(keyword.value, ast.Constant):
			allow_guest = bool(keyword.value.value)
		elif keyword.arg == "methods" and isinstance(keyword.value, (ast.List, ast.Tuple)):
			methods = tuple(
				str(item.value)
				for item in keyword.value.elts
				if isinstance(item, ast.Constant) and isinstance(item.value, str)
			)
	return allow_guest, methods


def _discover_file(path: Path, *, domain: str, versioned: bool) -> list[Endpoint]:
	relative_module = path.relative_to(ROOT).with_suffix("")
	if path.name == "__init__.py":
		relative_module = relative_module.parent
	module = ".".join(relative_module.parts)
	tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
	found: list[Endpoint] = []
	for node in tree.body:
		if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
			continue
		metadata = next(
			(value for decorator in node.decorator_list if (value := _whitelist_metadata(decorator))), None
		)
		if metadata is None:
			continue
		allow_guest, methods = metadata
		found.append(
			Endpoint(
				domain=domain,
				function=node.name,
				route=f"/api/method/{module}.{node.name}",
				methods=methods,
				allow_guest=allow_guest,
				source=str(path.relative_to(ROOT)),
				versioned=versioned,
			)
		)
	return found


def discover_endpoints() -> list[Endpoint]:
	endpoints: list[Endpoint] = []
	for path in sorted((ROOT / "aos/api/v1").glob("*/__init__.py")):
		endpoints.extend(_discover_file(path, domain=path.parent.name, versioned=True))
	endpoints.extend(_discover_file(ROOT / "aos/api/metrics.py", domain="metrics", versioned=False))
	endpoints.extend(_discover_file(ROOT / "aos/api/health.py", domain="health", versioned=False))
	return sorted(endpoints, key=lambda item: (item.domain, item.function))


def _doc_path(domain: str) -> str:
	try:
		return FEATURE_DOCS.get(domain) or PLATFORM_DOCS[domain]
	except KeyError as exc:
		raise RuntimeError(f"No documentation owner configured for API domain {domain!r}") from exc


def _relative_link(from_path: str, to_path: str) -> str:
	from_dir = (ROOT / from_path).parent
	return Path(os.path.relpath(ROOT / to_path, from_dir)).as_posix()


def render_inventory(domain: str, endpoints: list[Endpoint], doc_path: str) -> str:
	domain_endpoints = [endpoint for endpoint in endpoints if endpoint.domain == domain]
	lines = [
		BEGIN,
		"## Endpoint inventory (code-derived)",
		"",
		"This table is generated from the current `@frappe.whitelist` declarations. Business semantics are documented below; do not hand-edit this inventory.",
		"",
		"| Endpoint | HTTP | Decorator access | Audience |",
		"|---|---|---|---|",
	]
	for endpoint in domain_endpoints:
		lines.append(
			f"| `{endpoint.function}` | {endpoint.method_label} | {endpoint.access_label} | {endpoint.audience_label} |"
		)
	lines.extend(
		[
			"",
			"`Any*` means the whitelist decorator does not restrict HTTP methods; the implementation contract below remains authoritative for intended client use.",
			END,
		]
	)
	return "\n".join(lines)


def _replace_generated_block(text: str, block: str) -> str:
	if BEGIN in text or END in text:
		if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) > text.index(END):
			raise RuntimeError("Malformed generated endpoint markers")
		start = text.index(BEGIN)
		finish = text.index(END) + len(END)
		return f"{text[:start].rstrip()}\n\n{block}\n\n{text[finish:].lstrip()}".rstrip() + "\n"

	lines = text.splitlines()
	if not lines or not lines[0].startswith("# "):
		raise RuntimeError("API document must start with one H1 before endpoint inventory can be inserted")
	try:
		api_index = lines.index("## API")
	except ValueError:
		return "\n".join([lines[0], "", block, "", *lines[1:]]).rstrip() + "\n"
	return "\n".join([*lines[: api_index + 1], "", block, "", *lines[api_index + 1 :]]).rstrip() + "\n"


def render_reference(endpoints: list[Endpoint]) -> str:
	versioned_count = sum(endpoint.versioned for endpoint in endpoints)
	operations_count = len(endpoints) - versioned_count
	lines = [
		"# Complete AOS API Reference",
		"",
		"> **Code-derived inventory.** Generated by `ci/validate_api_documentation.py` from the current `@frappe.whitelist` declarations. Do not hand-edit endpoint rows.",
		"",
		f"The repository currently exposes **{versioned_count} versioned v1 methods** and **{operations_count} unversioned operations methods** (private metrics or infrastructure probes), for **{len(endpoints)} whitelisted HTTP methods** in total.",
		"",
		"For request fields, response payloads, state rules, errors, limits and privacy semantics, follow the owning documentation link for the domain. The `Decorator access` column reports only the Frappe whitelist declaration; domain policy can impose additional authentication/authorization.",
		"",
		"`Any*` means the whitelist decorator does not restrict HTTP methods. It does not imply that every method is a supported client contract; use the owning feature documentation for intended transport semantics.",
	]

	for domain in sorted({endpoint.domain for endpoint in endpoints}, key=lambda value: DOMAIN_LABELS[value]):
		domain_endpoints = [endpoint for endpoint in endpoints if endpoint.domain == domain]
		doc_path = _doc_path(domain)
		link = _relative_link("docs/api/reference.md", doc_path)
		lines.extend(
			[
				"",
				f"## {DOMAIN_LABELS[domain]} ({len(domain_endpoints)})",
				"",
				f"Owner documentation: [{doc_path}]({link})",
				"",
				"| Route | HTTP | Decorator access | Audience | Source |",
				"|---|---|---|---|---|",
			]
		)
		for endpoint in domain_endpoints:
			lines.append(
				f"| `{endpoint.route}` | {endpoint.method_label} | {endpoint.access_label} | {endpoint.audience_label} | `{endpoint.source}` |"
			)
	return "\n".join(lines).rstrip() + "\n"


def write_docs(endpoints: list[Endpoint]) -> None:
	reference = ROOT / "docs/api/reference.md"
	reference.write_text(render_reference(endpoints), encoding="utf-8")

	for domain, relative in FEATURE_DOCS.items():
		path = ROOT / relative
		if not path.exists():
			raise RuntimeError(f"Missing feature API document: {relative}")
		block = render_inventory(domain, endpoints, relative)
		path.write_text(_replace_generated_block(path.read_text(encoding="utf-8"), block), encoding="utf-8")


def validate_docs(endpoints: list[Endpoint]) -> list[str]:
	errors: list[str] = []
	reference_path = ROOT / "docs/api/reference.md"
	if not reference_path.exists():
		errors.append("docs/api/reference.md is missing; run validate_api_documentation.py --write")
	elif reference_path.read_text(encoding="utf-8") != render_reference(endpoints):
		errors.append("docs/api/reference.md is stale; run validate_api_documentation.py --write")

	for domain, relative in FEATURE_DOCS.items():
		path = ROOT / relative
		if not path.exists():
			errors.append(f"canonical feature API document is missing: {relative}")
			continue
		text = path.read_text(encoding="utf-8")
		expected = render_inventory(domain, endpoints, relative)
		if expected not in text:
			errors.append(f"code-derived endpoint inventory is stale or missing: {relative}")

	for domain, relative in SINGLE_FILE_FEATURE_DOCS.items():
		doc_dir = (ROOT / relative).parent
		markdown_files = sorted(path.name for path in doc_dir.glob("*.md"))
		if markdown_files != ["README.md"]:
			errors.append(
				f"single-file feature {domain} must have exactly one documentation file named README.md; found {markdown_files}"
			)
		readme = ROOT / relative
		if readme.exists():
			text = readme.read_text(encoding="utf-8")
			for heading in (
				REQUIRED_HARDENED_FEATURE_SECTIONS
				if domain
				in {
					"activity",
					"chat",
					"diagnostics",
					"accounts",
					"ads",
					"auth",
					"catalog",
					"localization",
					"maps",
					"media",
					"notifications",
					"reviews",
					"saved_search",
					"search_ranking",
					"sellers",
					"social",
					"verification",
					"wishlist",
					"shorts",
					"livekit",
					"video_processing",
				}
				else ()
			):
				if heading not in text:
					errors.append(f"hardened feature {domain} README is missing required section: {heading}")

	feature_index = ROOT / "docs/features/README.md"
	if not feature_index.exists():
		errors.append("docs/features/README.md is missing")
	else:
		index_text = feature_index.read_text(encoding="utf-8")
		for relative in FEATURE_DOCS.values():
			feature_dir = Path(relative).parent.name
			if feature_dir not in index_text:
				errors.append(f"docs/features/README.md does not link feature directory: {feature_dir}")

	for domain in {endpoint.domain for endpoint in endpoints}:
		try:
			doc_path = _doc_path(domain)
		except RuntimeError as exc:
			errors.append(str(exc))
			continue
		if not (ROOT / doc_path).exists():
			errors.append(f"documentation owner for {domain} does not exist: {doc_path}")
	return errors


def main() -> int:
	parser = argparse.ArgumentParser(description="Validate code-derived AOS API documentation.")
	parser.add_argument("--write", action="store_true", help="Regenerate endpoint inventories from code.")
	args = parser.parse_args()
	endpoints = discover_endpoints()
	if args.write:
		write_docs(endpoints)
		print(f"API documentation regenerated from {len(endpoints)} whitelisted methods.")
		return 0

	errors = validate_docs(endpoints)
	if errors:
		print("API documentation validation failed:", file=sys.stderr)
		for error in errors:
			print(f"- {error}", file=sys.stderr)
		return 1
	versioned = sum(endpoint.versioned for endpoint in endpoints)
	print(f"API documentation: OK ({len(endpoints)} methods; {versioned} versioned v1)")
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
