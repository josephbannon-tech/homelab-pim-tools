#!/usr/bin/env bash
# Run tests/test_live_caldav.py against a throwaway Radicale on loopback.
#
# The in-memory store proves the logic; this proves the CalDAV writes (ETags,
# the properties a phone reads, a tick written the way a phone writes it)
# against the same server the deployment talks to. Needs `radicale` on PATH
# beside the dev dependencies: pip install -e ".[dev]" radicale==3.8.1
set -euo pipefail

PORT="${RADICALE_TEST_PORT:-5299}"
DATA="$(mktemp -d)"
python -m radicale \
  --server-hosts "127.0.0.1:${PORT}" \
  --auth-type none \
  --storage-filesystem-folder "${DATA}" \
  --logging-level warning &
PID=$!
trap 'kill "${PID}" 2>/dev/null || true; rm -rf "${DATA}"' EXIT

export RADICALE_URL="http://127.0.0.1:${PORT}/"
export RADICALE_USER=test RADICALE_PASSWORD=test
export RADICALE_CALENDAR=personal RADICALE_TEST_LIST=pim-tools-test

python - <<'PY'
import os
import time

import caldav

for _ in range(50):
    try:
        client = caldav.DAVClient(
            url=os.environ["RADICALE_URL"],
            username=os.environ["RADICALE_USER"],
            password=os.environ["RADICALE_PASSWORD"],
        )
        principal = client.principal()
        break
    except Exception:
        time.sleep(0.2)
else:
    raise SystemExit("Radicale did not answer on loopback")

principal.make_calendar(
    name="personal", cal_id="personal", supported_calendar_component_set=["VEVENT"]
)
principal.make_calendar(
    name="pim-tools-test", cal_id="pim-tools-test", supported_calendar_component_set=["VTODO"]
)
PY

# -rs prints skips; a skipped live test is a failed run.
OUT="$(mktemp)"
pytest -q -rs tests/test_live_caldav.py | tee "${OUT}"
if grep -q "SKIPPED" "${OUT}"; then
  echo "a live test was skipped" >&2
  exit 1
fi
