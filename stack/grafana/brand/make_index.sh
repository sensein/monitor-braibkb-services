#!/usr/bin/env bash
# Builds brand/index.html: Grafana's own page template plus a style rule that puts the
# full BrainKB logo in place of the Grafana icon and title at the top of the public status page, hides its
# refresh control, and adds a "Team sign-in" button at the end of its top toolbar.
# (That icon is compiled into Grafana's JavaScript, so replacing an image file can't change it.)
# Rerun after changing the Grafana image version in compose.yml:  bash grafana/brand/make_index.sh
set -euo pipefail
cd "$(dirname "$0")"
IMAGE=$(awk '/image: grafana\/grafana/ {print $2; exit}' ../../compose.yml)
docker run --rm --entrypoint cat "$IMAGE" /usr/share/grafana/public/views/index.html > index.html.tmp
STYLE='<style id="brainkb-brand">
  /* public status page: the full BrainKB logo, large, in place of the Grafana icon and the dashboard title */
  [data-testid="public-dashboard-scene-page"] > div:first-child > div:first-child > div:first-child > svg,
  [data-testid="public-dashboard-scene-page"] > div:first-child > div:first-child > span { display: none; }
  [data-testid="public-dashboard-scene-page"] > div:first-child > div:first-child > div:first-child {
    width: 240px; height: 64px; background: url("public/img/brainkb/logo-light.png") left center / contain no-repeat;
  }
  /* public status page: no refresh control (the page refreshes itself); sign-in button in its place */
  [data-testid="public-dashboard-scene-page"] .refresh-picker { display: none; }
  #brainkb-signin {
    display: inline-flex; align-items: center; height: 32px; padding: 0 14px; margin-left: 8px;
    border: 1px solid #257de0; border-radius: 4px; color: #257de0; font-weight: 500; text-decoration: none; white-space: nowrap;
  }
  #brainkb-signin:hover { background: rgba(37, 125, 224, .08); }
</style>
<script id="brainkb-brand-js">
  // Public status page: put a "Team sign-in" button at the end of the top toolbar.
  // target=_self makes it a real page load, so the browser goes to the sign-in page, not the public app shell.
  new MutationObserver(function () {
    var bar = document.querySelector("[data-testid=\"public-dashboard-scene-page\"] .refresh-picker");
    if (!bar || document.getElementById("brainkb-signin")) return;
    var a = document.createElement("a");
    a.id = "brainkb-signin"; a.href = "login"; a.target = "_self"; a.textContent = "Team sign-in";
    bar.parentNode.appendChild(a);
  }).observe(document.documentElement, { childList: true, subtree: true });
</script>'
python3 - "$STYLE" <<'PY'
import sys
s = open("index.html.tmp").read()
assert s.count("</head>") == 1, "unexpected Grafana index.html"
open("index.html", "w").write(s.replace("</head>", sys.argv[1] + "\n  </head>"))
PY
rm index.html.tmp
echo "wrote $(pwd)/index.html from $IMAGE"
