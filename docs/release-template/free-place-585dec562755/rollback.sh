#!/bin/sh
set -eu
folder=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
tag=${folder##*/}
cd /opt/buff-bots
exec 9>/opt/buff-bots/sales-deploy.lock
flock -x -w 10 9
test "$(docker compose ps sales --format '{{.Image}}')" = "buff-sales:$tag"
cmp -s compose.yml "$folder/compose.next.yml"
docker compose --project-directory /opt/buff-bots -f "$folder/compose.before.yml" config -q
cp -p "$folder/compose.before.yml" ".compose-$tag.rollback"
mv ".compose-$tag.rollback" compose.yml
docker compose up -d --no-deps --no-build --wait --wait-timeout 90 sales
curl -fsS -o /dev/null http://127.0.0.1:8000/health

