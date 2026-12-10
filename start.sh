#!/bin/sh
set -u

# Start local bgutil PO Token HTTP server on 127.0.0.1:4416 (non-fatal if it fails)
if [ -d /opt/bgutil-pot/server/node_modules ]; then
  (
    cd /opt/bgutil-pot/server/node_modules && \
    deno run --no-prompt --allow-env --allow-net --allow-ffi --allow-read --allow-sys \
      ../src/main.ts --host 127.0.0.1 --port 4416
  ) &
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if curl -sf http://127.0.0.1:4416/ping >/dev/null 2>&1; then
      echo "[BOOT] bgutil PO Token server ready on 127.0.0.1:4416"
      break
    fi
    sleep 0.5
  done
fi

exec gunicorn --bind 0.0.0.0:8080 --workers 1 --threads 1 --timeout 540 main:app
