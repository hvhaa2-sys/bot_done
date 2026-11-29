#!/bin/sh
set -eu
umask 077
folder=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
tag=${folder##*/}
before=personal-test-3c1c7ce594df
cd /opt/buff-bots
exec 9>/opt/buff-bots/sales-deploy.lock
flock -x -w 10 9
test -f "$folder/rehearsal.ok"
test ! -e "$folder/compose.before.yml"
test "$(docker compose ps sales --format '{{.Image}}')" = "buff-sales:$before"
cp -p compose.yml "$folder/compose.before.yml"
python3 - "$folder" "$before" <<'PY'
import sys,re,sqlite3,shutil
from pathlib import Path
p=Path(sys.argv[1]); before=sys.argv[2]
src=(p/'compose.before.yml').read_text()
part=re.search(r'^  sales:\n.*?(?=^  [\w-]+:\s*$|^\S|\Z)',src,re.M|re.S)
assert part
sales=part[0]
for prefix in ('image: buff-sales:', 'context: ./sales/'):
    assert sales.count(prefix+before)==1
    sales=sales.replace(prefix+before,prefix+p.name)
(p/'compose.next.yml').write_text(src[:part.start()]+sales+src[part.end():])
shutil.copymode(p/'compose.before.yml',p/'compose.next.yml')
def modes(db):
    return list(db.execute("SELECT id,mode,enabled,approved FROM connections ORDER BY id"))
with sqlite3.connect('file:sales/data/app.db?mode=ro',uri=True) as src, sqlite3.connect(p/'sales-before.db') as dst:
    src.backup(dst)
    assert dst.execute('pragma quick_check').fetchone()==('ok',)
    assert modes(dst)==modes(src)
PY
docker compose --project-directory /opt/buff-bots -f "$folder/compose.next.yml" config -q
docker tag "buff-sales:$before" "buff-sales:rollback-before-$tag"
# Только раздел sales. Остальные сервисы Compose и их данные остаются на своих версиях.
cmp -s compose.yml "$folder/compose.before.yml"
cp -p "$folder/compose.next.yml" ".compose-$tag.tmp"
mv ".compose-$tag.tmp" compose.yml
rollback_on_error() {
  if cmp -s compose.yml "$folder/compose.next.yml"; then
    cp -p "$folder/compose.before.yml" ".compose-$tag.rollback"
    mv ".compose-$tag.rollback" compose.yml
    docker compose up -d --no-deps --no-build --wait --wait-timeout 90 sales
  fi
}
trap rollback_on_error EXIT
docker compose up -d --no-deps --no-build --wait --wait-timeout 90 sales
curl -fsS -o /dev/null http://127.0.0.1:8000/health
docker compose exec -T sales python - < "$folder/live_check.py"
python3 - "$folder/sales-before.db" <<'PY'
import sys,sqlite3
query="SELECT id,mode,enabled,approved FROM connections ORDER BY id"
with sqlite3.connect(sys.argv[1]) as before, sqlite3.connect('file:sales/data/app.db?mode=ro',uri=True) as now:
    baseline=before.execute(query).fetchall()
    live=now.execute(query).fetchall()
    assert baseline==live, 'Режимы рабочего бота изменились'
    print('Режимы и подключения совпадают со снимком')
PY
trap - EXIT
docker compose ps sales registry-reader --format 'table {{.Service}}\t{{.Image}}\t{{.Status}}'

