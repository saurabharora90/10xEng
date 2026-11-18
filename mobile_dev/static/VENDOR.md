# Dashboard Markdown dependencies

These browser bundles are vendored from official npm packages. They are served locally under
the dashboard's existing `script-src 'self'` policy; browsers do not fetch code from a CDN.

| File | Package | Upstream source | License |
| --- | --- | --- | --- |
| `marked.umd.js` | `marked@18.2.1` (`lib/marked.umd.js`) | https://github.com/markedjs/marked | `marked.LICENSE.md` |
| `purify.min.js` | `dompurify@3.4.18` (`dist/purify.min.js`) | https://github.com/cure53/DOMPurify | `dompurify.LICENSE.md` (Apache-2.0 option) |

Package integrity (SHA-512, npm tarballs):

```text
marked@18.2.1: sha512-ii4bxCTCqqwpT86XZWgJNs+ZnAIZksmLGYMViWA7PDIXYIeNo1x6cDdX3JOip9NM/cI6p8z57FxliACboTruMA==
dompurify@3.4.18: sha512-ofe3wI/uNm68HInABYFJYqQxRw1EaKAjNdrFVKqjUY+UZurvNd2L/HuQe097s/4RivWiZyP6tT7aoT8atjfhwg==
```

To update, download the exact packages with `npm pack marked@VERSION dompurify@VERSION
--ignore-scripts`, verify the package integrity, and replace only the bundles and licenses listed
above. Update this manifest and run the dashboard rendering/security test. Marked parses Markdown;
DOMPurify sanitizes its output before insertion. The application allows only Markdown presentation
tags and attributes, excluding executable HTML, forms, embedded media, and image fetches.
