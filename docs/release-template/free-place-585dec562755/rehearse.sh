#!/bin/sh
set -eu
umask 077
folder=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
tag=${folder##*/}
base=personal-test-3c1c7ce594df
cd /opt/buff-bots
exec 9>/opt/buff-bots/sales-deploy.lock
flock -x -w 10 9
test "$(docker compose ps sales --format '{{.Image}}')" = "buff-sales:$base"
docker compose exec -T -w /app sales sha256sum --status -c - < "$folder/before.sha256"
docker build --network none -t "buff-sales:$tag" "$folder" > "$folder/build.log" 2>&1
docker run -i --rm --network none --entrypoint sh "buff-sales:$tag" -c 'cd /app && sha256sum --status -c -' < "$folder/after.sha256"
check=$(mktemp -d "$folder/check-XXXXXXXX")
trap 'rm -rf -- "$check"' EXIT
mkdir "$check/data"
python3 - "$check/data" <<'PY'
import sqlite3,sys,shutil
from pathlib import Path
dst=Path(sys.argv[1]); src=Path('sales/data')
with sqlite3.connect('file:sales/data/app.db?mode=ro',uri=True) as db, sqlite3.connect(dst/'app.db') as copy:
    db.backup(copy)
    assert copy.execute('pragma integrity_check').fetchone()==('ok',)
for name in ('kb','kb_versions'):shutil.copytree(src/name,dst/name)
PY
chown -R 10001:10001 "$check"
docker run --init --rm --network none --read-only --tmpfs /tmp -e PYTHONPATH=/app -e LLM_PROVIDER=mock \
  -v "$check/data:/app/data" -v "$folder/smoke.py:/smoke.py:ro" --entrypoint python "buff-sales:$tag" /smoke.py
touch "$folder/rehearsal.ok"
