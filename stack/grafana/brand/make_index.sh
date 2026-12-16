#!/usr/bin/env bash
# Builds brand/index.html: Grafana's own page template plus a style rule that puts the
# BrainKB mark in place of the Grafana icon at the top left of the public status page.
# (That icon is compiled into Grafana's JavaScript, so replacing an image file can't change it.)
# Rerun after changing the Grafana image version in compose.yml:  bash grafana/brand/make_index.sh
set -euo pipefail
cd "$(dirname "$0")"
IMAGE=$(awk '/image: grafana\/grafana/ {print $2; exit}' ../../compose.yml)
docker run --rm --entrypoint cat "$IMAGE" /usr/share/grafana/public/views/index.html > index.html.tmp
STYLE='<style id="brainkb-brand">
  /* public status page: BrainKB mark instead of the Grafana icon */
  [data-testid="public-dashboard-scene-page"] > div:first-child > div:first-child > div:first-child > svg { display: none; }
  [data-testid="public-dashboard-scene-page"] > div:first-child > div:first-child > div:first-child {
    width: 32px; height: 32px; background: url("public/img/brainkb/grafana_icon.svg") center / contain no-repeat;
  }
</style>'
python3 - "$STYLE" <<'PY'
import sys
s = open("index.html.tmp").read()
assert s.count("</head>") == 1, "unexpected Grafana index.html"
open("index.html", "w").write(s.replace("</head>", sys.argv[1] + "\n  </head>"))
PY
rm index.html.tmp
echo "wrote $(pwd)/index.html from $IMAGE"
