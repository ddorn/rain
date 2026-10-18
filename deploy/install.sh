#!/usr/bin/env bash
# Install or update rain on your server. Safe to re-run.
set -euo pipefail

ROOT=/opt/rain
UV=${UV:-/root/.local/bin/uv}
SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

echo "==> installing rain from $SRC into $ROOT"

mkdir -p "$ROOT" "$ROOT/data" "$ROOT/data/content" "$ROOT/data/logs" "$ROOT/data/work"

# --- python environment -----------------------------------------------------
if [ ! -x "$ROOT/.venv/bin/python" ]; then
  echo "==> creating virtualenv"
  "$UV" venv --python 3.12 "$ROOT/.venv"
fi
echo "==> installing dependencies"
VIRTUAL_ENV="$ROOT/.venv" "$UV" pip install --quiet \
  "fastapi>=0.115" "uvicorn[standard]>=0.30" "jinja2>=3.1" \
  "itsdangerous>=2.2" "python-multipart>=0.0.9"

# --- fonts ------------------------------------------------------------------
FONTS="$SRC/rain/static/fonts"
mkdir -p "$FONTS"
UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

fetch_font() {
  local out="$FONTS/$1" spec="$2"
  [ -s "$out" ] && return 0
  echo "==> font $1"
  # The last woff2 in the css2 response is the latin subset.
  local url
  url=$(curl -sS -A "$UA" "https://fonts.googleapis.com/css2?family=${spec}&display=swap" \
        | grep -o 'https://fonts.gstatic.com/[^)]*\.woff2' | tail -1)
  if [ -z "$url" ]; then
    echo "    !! could not resolve $1 — the page will fall back to a system font"
    return 0
  fi
  curl -sS -o "$out" "$url"
}

fetch_font biorhyme-700.woff2      "BioRhyme:wght@700"
fetch_font biorhyme-400.woff2      "BioRhyme:wght@400"
fetch_font cabin-400.woff2         "Cabin:wght@400"
fetch_font cabin-600.woff2         "Cabin:wght@600"
fetch_font cabin-400-italic.woff2  "Cabin:ital,wght@1,400"

# --- code -------------------------------------------------------------------
echo "==> syncing code"
rsync -a --delete \
  --exclude '__pycache__' --exclude '*.pyc' \
  "$SRC/rain/" "$ROOT/rain/"
cp "$SRC/pyproject.toml" "$ROOT/pyproject.toml"
# Personal values stay out of git; copy them over when they sit next to the code.
for f in private.env profile.md; do
  [ -f "$SRC/$f" ] && install -m 600 "$SRC/$f" "$ROOT/$f"
done

# A convenience wrapper so `rain <cmd>` works from any shell.
cat > /usr/local/bin/rain <<'WRAP'
#!/usr/bin/env bash
export RAIN_ROOT=/opt/rain
cd /opt/rain && exec /opt/rain/.venv/bin/python -m rain.cli "$@"
WRAP
chmod +x /usr/local/bin/rain

# --- database ---------------------------------------------------------------
echo "==> initialising database"
RAIN_ROOT=$ROOT "$ROOT/.venv/bin/python" -c "
import sys; sys.path.insert(0, '$ROOT')
from rain import config, db
config.ensure_dirs()
conn = db.connect(); db.init(conn); conn.close()
print('   ok')
"

# --- systemd ----------------------------------------------------------------
echo "==> installing systemd units"
cp "$SRC/deploy/rain-web.service"   /etc/systemd/system/
cp "$SRC/deploy/rain-daily.service" /etc/systemd/system/
cp "$SRC/deploy/rain-daily.timer"   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now rain-web.service
systemctl enable --now rain-daily.timer
systemctl restart rain-web.service

echo
echo "==> rain-web:   $(systemctl is-active rain-web.service)"
echo "==> rain-daily: $(systemctl is-active rain-daily.timer) (next: $(systemctl show rain-daily.timer -p NextElapseUSecRealtime --value))"
echo
echo "Next steps:"
echo "  1. rain passwd            # set the website password"
echo "  2. add a Caddy block for your domain (RAIN_SITE in private.env), then: systemctl reload caddy"
echo "  3. rain run --kind backfill --days 30"
