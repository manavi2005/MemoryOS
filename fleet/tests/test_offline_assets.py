"""The Console must work with no internet: every script, stylesheet and font is served by
the app itself (static/vendor/), never by another host."""

import re
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from fleet.twin_service import advance_host

from .helpers import make_active_policy, make_twin, make_user

BASE_DIR = Path(settings.BASE_DIR)
VENDOR = BASE_DIR / "static" / "vendor"

# Tags that make the browser fetch something as soon as the page loads. Plain <a href>
# links to sources are fine: they are only followed when someone clicks them.
LOADING_TAG = re.compile(r"<(script|link|img|iframe|source|video|audio)\b[^>]*>", re.I)
TAG_URL = re.compile(r"""\b(?:src|href)\s*=\s*["']?\s*(?:https?:)?//""", re.I)
SRCSET = re.compile(r"""\bsrcset\s*=\s*(["'])(.*?)\1""", re.I | re.S)
CSS_REMOTE = re.compile(r"""(?:url\(\s*["']?\s*(?:https?:)?//|@import\s+(?:url\(\s*)?["']?\s*(?:https?:)?//)""", re.I)
# Script code (our own .js files and inline <script> bodies) must not name another host at
# all: a remote URL in a string is how a CDN script, module import or fetch sneaks back in.
SCRIPT_REMOTE = re.compile(r"""["'`]\s*(?:https?:)?//[^\s"'`/]""", re.I)
# JSON data blocks (json_script) are skipped: a Vega-Lite spec's "$schema" URL is a label
# that vega-embed parses for the version and never fetches.
INLINE_SCRIPT = re.compile(
    r"<script\b(?![^>]*\bsrc\s*=)(?![^>]*\btype\s*=\s*[\"']?application/(?:ld\+)?json)[^>]*>(.*?)</script>",
    re.I | re.S,
)
STATIC_TAG = re.compile(r"""\{%\s*static\s+["']([^"']+)["']\s*%\}""")


def remote_loads(html):
    """Every place in an HTML document or template that fetches from another host on load."""
    found = []
    for tag in LOADING_TAG.finditer(html):
        text = tag.group(0)
        if TAG_URL.search(text):
            found.append(text[:160])
        for match in SRCSET.finditer(text):
            if any(re.match(r"\s*(?:https?:)?//", c) for c in match.group(2).split(",")):
                found.append(text[:160])
    found += [m.group(0) for m in CSS_REMOTE.finditer(html)]
    for body in INLINE_SCRIPT.findall(html):
        found += [m.group(0) for m in SCRIPT_REMOTE.finditer(body)]
    return found


def project_templates():
    roots = [BASE_DIR / "templates"] + sorted(BASE_DIR.glob("*/templates"))
    for root in roots:
        if ".venv" in root.parts:
            continue
        yield from sorted(root.rglob("*.html"))


def own_stylesheets_and_scripts():
    static = BASE_DIR / "static"
    for path in sorted(static.rglob("*")):
        if path.suffix in {".css", ".js"} and path.is_file():
            yield path


def is_vendored(path):
    return VENDOR in path.parents


class NoRemoteAssetsInSourceTests(TestCase):
    def test_templates_load_nothing_from_another_host(self):
        offenders = []
        templates = list(project_templates())
        self.assertGreater(len(templates), 20)
        for path in templates:
            offenders += [f"{path.relative_to(BASE_DIR)}: {hit}" for hit in remote_loads(path.read_text())]
        self.assertEqual(offenders, [])

    def test_stylesheets_and_scripts_load_nothing_from_another_host(self):
        offenders, scripts = [], 0
        for path in own_stylesheets_and_scripts():
            text = path.read_text(errors="replace")
            if path.suffix == ".css":
                offenders += [f"{path.relative_to(BASE_DIR)}: {m.group(0)}" for m in CSS_REMOTE.finditer(text)]
            elif not is_vendored(path):
                # The vendored Vega bundles hold inert URL strings (the SVG namespace, the
                # Vega editor link); a reviewer checked they fetch nothing for our specs.
                scripts += 1
                offenders += [f"{path.relative_to(BASE_DIR)}: {m.group(0)}" for m in SCRIPT_REMOTE.finditer(text)]
        self.assertGreaterEqual(scripts, 1)
        self.assertEqual(offenders, [])

    def test_every_static_file_a_template_names_exists(self):
        missing = []
        for path in project_templates():
            for name in STATIC_TAG.findall(path.read_text()):
                if not finders.find(name):
                    missing.append(f"{path.relative_to(BASE_DIR)}: {name}")
        self.assertEqual(missing, [])


class RemoteLoadDetectorTests(TestCase):
    """The checks above are only as good as remote_loads(); prove what it catches."""

    def test_catches_each_way_a_remote_load_can_come_back(self):
        caught = [
            '<script src="https://cdn.jsdelivr.net/npm/vega@5"></script>',
            '<script src="//cdn.jsdelivr.net/npm/vega@5"></script>',
            "<script src=https://cdn.example.com/x.js></script>",
            '<link rel="preload" as="font" href="https://fonts.gstatic.com/s/inter.woff2" crossorigin>',
            '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter">',
            '<img src="/static/a.png" srcset="/static/a.png 1x, https://cdn.example.com/a@2x.png 2x">',
            '<style>@import url("https://fonts.googleapis.com/css2?family=Inter");</style>',
            "<style>body { background: url(//cdn.example.com/bg.png); }</style>",
            '<script type="module">import embed from "https://cdn.jsdelivr.net/npm/vega-embed@6/+esm";</script>',
            "<script>var s = document.createElement('script'); s.src = '//cdn.example.com/x.js';</script>",
        ]
        for html in caught:
            self.assertNotEqual(remote_loads(html), [], html)

    def test_leaves_links_and_local_files_alone(self):
        fine = [
            '<a href="https://status.e2b.dev/incidents/x">E2B incident</a>',
            '<script src="/static/vendor/vega/vega-5.30.0.min.js"></script>',
            '<link rel="stylesheet" href="/static/vendor/fonts/fonts.css">',
            '<img src="data:image/svg+xml;base64,AAAA" alt="">',
            '<img src="/static/a.png" srcset="/static/a.png 1x, /static/a@2x.png 2x">',
            "<script>// fetch the series from our own API\nfetch('/api/v1/hosts/1/timeseries/');</script>",
            "<style>.x { background: url(/static/img/favicon.svg); }</style>",
            '<script id="spec-1" type="application/json">{"$schema": "https://vega.github.io/schema/vega-lite/v5.json"}</script>',
        ]
        for html in fine:
            self.assertEqual(remote_loads(html), [], html)

    def test_script_check_catches_a_cdn_added_to_our_own_javascript(self):
        self.assertTrue(SCRIPT_REMOTE.search('s.src = "https://cdn.jsdelivr.net/npm/vega-tooltip";'))
        self.assertTrue(SCRIPT_REMOTE.search("import('//esm.sh/vega-tooltip')"))
        self.assertIsNone(SCRIPT_REMOTE.search("fetch(url, { credentials: 'same-origin' }) // see https://x"))


class VendoredFilesTests(TestCase):
    def test_vega_scripts_partial_uses_the_vendored_files(self):
        partial = (BASE_DIR / "templates" / "partials" / "vega_scripts.html").read_text()
        names = STATIC_TAG.findall(partial)
        self.assertEqual(names, [
            "vendor/vega/vega-5.30.0.min.js",
            "vendor/vega/vega-lite-5.21.0.min.js",
            "vendor/vega/vega-embed-6.26.0.min.js",
            "js/charts.js",
        ])

    def test_vendored_scripts_are_whole_and_carry_no_source_map_reference(self):
        # A sourceMappingURL to a .map file that is not shipped makes production's
        # CompressedManifestStaticFilesStorage fail collectstatic.
        for name, marker in [("vega-5.30.0.min.js", 'version="5.30.0"'),
                             ("vega-lite-5.21.0.min.js", '"5.21.0"'),
                             ("vega-embed-6.26.0.min.js", '"6.26.0"')]:
            text = (VENDOR / "vega" / name).read_text()
            self.assertGreater(len(text), 50_000, name)
            self.assertIn(marker, text, name)
            self.assertTrue(text.rstrip().endswith("}));"), name)
            self.assertNotIn("sourceMappingURL", text, name)

    def test_font_stylesheet_points_only_at_local_woff2_files_that_exist(self):
        css = (VENDOR / "fonts" / "fonts.css").read_text()
        urls = re.findall(r"url\(([^)]+)\)", css)
        self.assertEqual(len(urls), 40)
        families = set(re.findall(r"font-family: '([^']+)'", css))
        self.assertEqual(families, {"Inter", "JetBrains Mono"})
        for url in set(urls):
            self.assertRegex(url, r"^[a-z-]+\.woff2$")
            path = VENDOR / "fonts" / url
            self.assertTrue(path.is_file(), url)
            self.assertEqual(path.read_bytes()[:4], b"wOF2", url)
        # The CSS variables in app.css name exactly these families.
        app_css = (BASE_DIR / "static" / "css" / "app.css").read_text()
        self.assertIn('--font: "Inter"', app_css)
        self.assertIn('--mono: "JetBrains Mono"', app_css)

    def test_licenses_ship_with_the_vendored_files(self):
        for path in ["vega/LICENSE-vega.txt", "vega/LICENSE-vega-lite.txt", "vega/LICENSE-vega-embed.txt"]:
            text = (VENDOR / path).read_text()
            self.assertIn("University of Washington Interactive Data Lab", text, path)
            self.assertIn("Redistribution and use in source and binary forms", text, path)
        for path in ["fonts/OFL-inter.txt", "fonts/OFL-jetbrains-mono.txt"]:
            self.assertIn("SIL Open Font License", (VENDOR / path).read_text(), path)


class RenderedPagesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("owner")
        self.client.force_login(self.user)
        self.host = make_twin(self.ws)
        make_active_policy(self.ws, user=self.user)
        advance_host(self.host, 30)

    def assert_no_remote_loads(self, html, where):
        self.assertEqual(remote_loads(html), [], where)

    def test_chart_pages_render_with_local_vega_and_fonts_only(self):
        vm = self.host.vms.order_by("sim_index").first()
        pages = {
            "overview": reverse("fleet:dashboard"),
            "host": reverse("fleet:host_detail", args=[self.host.pk]),
            "vm": reverse("fleet:vm_detail", args=[vm.pk]),
            "why": reverse("why"),
        }
        for where, url in pages.items():
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, where)
            html = response.content.decode()
            self.assert_no_remote_loads(html, where)
            self.assertIn("/static/vendor/fonts/fonts.css", html, where)
            self.assertNotIn("fonts.googleapis.com", html, where)
            self.assertNotIn("cdn.jsdelivr.net", html, where)
        for where in ["overview", "host", "vm"]:
            html = self.client.get(pages[where]).content.decode()
            self.assertIn("/static/vendor/vega/vega-5.30.0.min.js", html, where)
            self.assertIn("/static/vendor/vega/vega-embed-6.26.0.min.js", html, where)

    def test_signed_out_pages_render_with_local_fonts_only(self):
        self.client.logout()
        for where, url in {"why": reverse("why"), "login": reverse("accounts:login")}.items():
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, where)
            html = response.content.decode()
            self.assert_no_remote_loads(html, where)
            self.assertIn("/static/vendor/fonts/fonts.css", html, where)
