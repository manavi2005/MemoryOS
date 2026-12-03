# Vendored front-end files

The Console serves its chart library and its fonts itself, so every page, charts
included, works with no internet connection (a demo on venue Wi-Fi, a laptop on a
plane). Nothing in the templates or CSS loads from another host.

## Vega (charts)

| File | Package | Upstream file |
|---|---|---|
| `vega/vega-5.30.0.min.js` | vega 5.30.0 | `build/vega.min.js` |
| `vega/vega-lite-5.21.0.min.js` | vega-lite 5.21.0 | `build/vega-lite.min.js` |
| `vega/vega-embed-6.26.0.min.js` | vega-embed 6.26.0 | `build/vega-embed.min.js` |

Downloaded on 2 December 2026 from `https://cdn.jsdelivr.net/npm/<package>@<version>/<file>`
and checked byte for byte against the same paths on unpkg.com. The SHA-256 of each
upstream file:

```
e432c751a6363f4a61da62920cc7d7ebd13cf09d82949f8f486248f8071dc3ce  vega@5.30.0/build/vega.min.js
cd32314b1e76e7d879dc9f0534b62be714df03554486c7ca2381abfd0a92d2f4  vega-lite@5.21.0/build/vega-lite.min.js
072c054f2a6310725e038c38a71e00052705e31835632462c9717a23a384e895  vega-embed@6.26.0/build/vega-embed.min.js
```

One change from upstream: the last line of each file, `//# sourceMappingURL=<name>.min.js.map`,
is removed. The source maps are not shipped, and production's
`CompressedManifestStaticFilesStorage` fails `collectstatic` on a reference to a
missing file. To check a copy against upstream:

```
grep -v '^//# sourceMappingURL=' vega.min.js | cmp - vega/vega-5.30.0.min.js
```

All three packages are BSD-3-Clause, copyright the University of Washington
Interactive Data Lab: `vega/LICENSE-vega.txt`, `vega/LICENSE-vega-lite.txt`,
`vega/LICENSE-vega-embed.txt`.

## Fonts

`fonts/fonts.css` is the Google Fonts css2 response for
`family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap`
(fetched 2 December 2026 with a current Chrome user agent), with each `fonts.gstatic.com`
URL replaced by the local file beside it. Both are variable fonts, so one file per
script subset (latin, latin-ext, cyrillic, cyrillic-ext, greek, greek-ext for Inter
only, vietnamese) covers every weight. The browser downloads only the subsets a page
uses, which for these pages is latin.

Both fonts are under the SIL Open Font License 1.1: `fonts/OFL-inter.txt`,
`fonts/OFL-jetbrains-mono.txt`.

## Updating

Change the version in the file name, replace the file, update the table and the
hash above, remove the source-map line, and change `templates/partials/vega_scripts.html`.
`fleet/tests/test_offline_assets.py` fails if a template, stylesheet or one of our own
scripts points at another host again, or if a referenced vendor file is missing.
