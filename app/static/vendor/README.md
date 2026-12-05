# Vendored chart libraries

Served locally at `/static/vendor/<file>` (public, like `/fonts/`) by `vendor_asset` in
`app/main.py`, and loaded by the Data workbench (`app/dashboard.py`). Previously loaded from
jsDelivr with no version pin or SRI hash.

| File | Package | Version | Licence |
|---|---|---|---|
| `chart.umd.min.js` | [chart.js](https://www.npmjs.com/package/chart.js) (`dist/chart.umd.min.js`) | 4.6.2 | MIT, `LICENSE-chart.js.md` |
| `hammer.min.js` | [hammerjs](https://www.npmjs.com/package/hammerjs) (`hammer.min.js`) | 2.0.8 | MIT, `LICENSE-hammerjs.md` |
| `chartjs-plugin-zoom.min.js` | [chartjs-plugin-zoom](https://www.npmjs.com/package/chartjs-plugin-zoom) (`dist/chartjs-plugin-zoom.min.js`) | 2.2.0 | MIT, `LICENSE-chartjs-plugin-zoom.md` |

Chart.js 4.6.2 is the latest 4.x release; chartjs-plugin-zoom 2.2.0 declares `chart.js >=3.2.0`.

The files are byte-for-byte copies from the npm registry tarballs, each checked against the
registry's published `sha512` integrity, with their licence banners intact. The hammerjs 2.0.8
package ships a `hammer.min.js` whose banner says v2.0.7; that is upstream's own file.

To upgrade: download the new tarball from `registry.npmjs.org`, check its integrity, copy the
same `dist` file over, and update this table.
