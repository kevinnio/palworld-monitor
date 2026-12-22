"""Static integrity tests for the public landing page under docs/."""

from html.parser import HTMLParser
from pathlib import Path
import re
import tomllib

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
INDEX_HTML = DOCS_DIR / "index.html"
STYLES_CSS = DOCS_DIR / "styles.css"
APP_JS = DOCS_DIR / "app.js"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"
AGENTS_MD = REPO_ROOT / "AGENTS.md"


class _LandingHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts: list[str] = []
        self.meta_by_name: dict[str, str] = {}
        self.meta_by_property: dict[str, str] = {}
        self.links: list[dict[str, str]] = []
        self.scripts: list[dict[str, str]] = []
        self.refs: list[tuple[str, str, str]] = []
        self.ids: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if "id" in attr_map and attr_map["id"]:
            self.ids.add(attr_map["id"])
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            name = attr_map.get("name", "").lower()
            prop = attr_map.get("property", "").lower()
            content = attr_map.get("content", "")
            if name:
                self.meta_by_name[name] = content
            if prop:
                self.meta_by_property[prop] = content
        elif tag == "link":
            self.links.append(attr_map)
        elif tag == "script":
            self.scripts.append(attr_map)

        for key in ("src", "href", "srcset"):
            if key in attr_map:
                self.refs.append((tag, key, attr_map[key]))

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()


def _parse_landing_html() -> tuple[str, _LandingHTMLParser]:
    html_text = INDEX_HTML.read_text(encoding="utf-8")
    parser = _LandingHTMLParser()
    parser.feed(html_text)
    parser.close()
    return html_text, parser


def _resolve_doc_asset(ref: str) -> Path:
    clean = ref.split("#", 1)[0].split("?", 1)[0].strip()
    target = (DOCS_DIR / clean).resolve()
    assert target.is_relative_to(DOCS_DIR.resolve()), (
        f"Asset reference escapes docs/: {ref}"
    )
    return target


def test_landing_core_files_exist():
    for path in (INDEX_HTML, STYLES_CSS, APP_JS):
        assert path.is_file(), f"Missing landing page file: {path}"


def test_landing_metadata_and_favicon():
    _, parser = _parse_landing_html()

    assert parser.title, "<title> must be non-empty"
    assert parser.meta_by_name.get("description", "").strip(), (
        '<meta name="description"> must be present and non-empty'
    )
    assert parser.meta_by_property.get("og:title", "").strip(), (
        '<meta property="og:title"> must be present and non-empty'
    )
    assert parser.meta_by_property.get("og:description", "").strip(), (
        '<meta property="og:description"> must be present and non-empty'
    )

    og_image = parser.meta_by_property.get("og:image", "").strip()
    assert og_image, '<meta property="og:image"> must be present and non-empty'
    assert _resolve_doc_asset(og_image).is_file(), f"Missing og:image asset: {og_image}"

    icons = [
        link for link in parser.links if "icon" in link.get("rel", "").lower().split()
    ]
    assert icons, 'Favicon <link rel="icon"> must be present'
    for icon in icons:
        href = icon.get("href", "").strip()
        assert href, "Favicon href must be non-empty"
        assert _resolve_doc_asset(href).is_file(), f"Missing favicon asset: {href}"


def test_landing_local_assets_and_no_placeholders_or_cdns():
    _, parser = _parse_landing_html()

    for tag, attr, value in parser.refs:
        val = value.strip()
        assert val != "", f"Empty {attr} attribute on <{tag}>"
        assert val != "#", f"Placeholder href='#' found on <{tag}>"

        if val.startswith("#"):
            target_id = val[1:]
            assert target_id in parser.ids, f"Broken in-page anchor target: {val}"
            continue

        if val.startswith(("http://", "https://")):
            continue

        if attr == "srcset":
            for candidate in val.split(","):
                url = candidate.strip().split()[0]
                assert not url.startswith(("http://", "https://")), (
                    f"External CDN srcset is disallowed: {url}"
                )
                assert _resolve_doc_asset(url).is_file(), (
                    f"Missing local asset referenced by <{tag} srcset='{val}'>"
                )
            continue

        assert _resolve_doc_asset(val).is_file(), (
            f"Missing local asset referenced by <{tag} {attr}='{val}'>"
        )

    for script in parser.scripts:
        src = script.get("src", "").strip()
        assert not src.startswith(("http://", "https://")), (
            f"External CDN script is disallowed: {src}"
        )

    for link in parser.links:
        rel_tokens = set(link.get("rel", "").lower().split())
        href = link.get("href", "").strip()
        if "stylesheet" in rel_tokens:
            assert not href.startswith(("http://", "https://")), (
                f"External CDN stylesheet is disallowed: {href}"
            )

    css_text = STYLES_CSS.read_text(encoding="utf-8")
    for raw_url in re.findall(r'url\(\s*["\']?([^"\')]+)["\']?\s*\)', css_text):
        url = raw_url.strip()
        if url.startswith(("data:", "http://", "https://")):
            continue
        assert _resolve_doc_asset(url).is_file(), (
            f"Missing CSS url(...) asset in docs/styles.css: {url}"
        )

    js_text = APP_JS.read_text(encoding="utf-8")
    js_assets = re.findall(r'["\'](assets/[^"\']+)["\']', js_text)
    assert js_assets, "Expected mascot asset paths in docs/app.js"
    for asset_path in js_assets:
        assert _resolve_doc_asset(asset_path).is_file(), (
            f"Missing JS asset referenced in docs/app.js: {asset_path}"
        )


def test_landing_dual_audience_and_version_alignment():
    html_text, _ = _parse_landing_html()
    lower_html = html_text.lower()

    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert version in html_text, (
        f"Expected current version {version} from pyproject.toml in docs/index.html"
    )

    # Keep splash page aligned with both players and hosts without jargon
    assert "friend" in lower_html
    assert "server" in lower_html
    assert "dashboard" in lower_html
    assert "download" in lower_html
    assert "github" in lower_html
    assert "dashboard-cattiva-mobile.webp" in html_text
    assert "dashboard-cattiva-desktop.webp" in html_text

    # Keep landing page copy crisp and free of em-dash crutches
    js_text = APP_JS.read_text(encoding="utf-8")
    for palette in ("cattiva", "sekhmet", "solenne"):
        assert palette in lower_html, f"Expected theme '{palette}' in docs/index.html"
        assert f"dashboard-{palette}-desktop.webp" in js_text
        assert f"dashboard-{palette}-mobile.webp" in js_text
    assert "\u2014" not in html_text, "Avoid em dashes in docs/index.html copy"
    assert "\u2014" not in js_text, "Avoid em dashes in docs/app.js copy"


def test_agents_md_documents_landing_page_and_release_rule():
    agents_text = AGENTS_MD.read_text(encoding="utf-8")
    lower = agents_text.lower()

    assert "## Landing Page" in agents_text
    assert "docs/" in agents_text
    assert "ui/ux" in lower
    assert "version" in lower
    assert "release" in lower

    assert "## Codebase Map" in agents_text
    codebase_map_section = agents_text.split("## Codebase Map", 1)[1].split("## ", 1)[0]
    assert "docs/" in codebase_map_section
    assert "tools/" in codebase_map_section
