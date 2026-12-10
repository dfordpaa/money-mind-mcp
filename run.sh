#!/usr/bin/env bash
# Local data MCP: a scratch Postgres plus a read-only MCP server over the saved files. Run inside WSL.
#   bash run.sh up        start Postgres (own network, no published port), build, load the files
#   bash run.sh test      talk to the MCP server over stdio and print a few answers
#   bash run.sh serve     the MCP server on stdio (this is what Claude launches)
#   bash run.sh load      reload the tables from data/raw
#   bash run.sh test-pit  checks on the point-in-time layer (as_of, insert-only, admission)
#   bash run.sh collect ...  fetch public files (resumable);  update = collect daily + load + checks;  refresh = weekly re-fetch
#   bash run.sh psql      a psql shell as the owner
#   bash run.sh down      stop Postgres (data kept)    |   bash run.sh wipe   remove container, volume, network, image
#
# Safety settings, all deliberate:
#   - network `mm-local` is --internal: no container on it can reach the internet
#   - Postgres publishes no port, so it cannot clash with another Postgres (e.g. aaiq-postgres) and
#     nothing outside Docker can reach it
#   - the saved files are mounted read-only; the MCP server logs in as `mm_reader` (SELECT only,
#     read-only transactions) and exposes fixed parameterised queries, no free SQL
#   - passwords live in .env (git-ignored) and reach containers by variable name, never on a command line
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$HERE"
RAW="${RAW_DIR:-$ROOT/data/raw}"   # saved public files; see README
ENVF="${ENV_FILE:-$ROOT/.env}"
NET=mm-local; PG=mm-postgres; VOL=mm-local-pgdata; IMG="${IMG:-mm-local-data-mcp:1}"; PGIMG=postgres:17

secrets() {
  touch "$ENVF"
  for v in MM_PG_ADMIN_PASSWORD MM_PG_READER_PASSWORD MM_PG_BUILDER_PASSWORD; do
    grep -q "^${v}=" "$ENVF" || printf '%s=%s\n' "$v" "$(openssl rand -hex 20)" >> "$ENVF"
  done
  set -a; . "$ENVF"; set +a          # exported by name only; values are never printed
}

client_env=(-e MM_PG_READER_PASSWORD -e PGHOST="$PG" -e PGDATABASE=mm_local)
mounts=(-v "$RAW:/data:ro")

case "${1:-up}" in
  up)
    secrets
    docker network inspect $NET >/dev/null 2>&1 || docker network create --internal $NET >/dev/null
    docker volume create $VOL >/dev/null
    if ! docker ps --format '{{.Names}}' | grep -qx $PG; then
      docker rm -f $PG >/dev/null 2>&1 || true
      docker run -d --name $PG --network $NET --security-opt no-new-privileges \
        -e POSTGRES_PASSWORD="$MM_PG_ADMIN_PASSWORD" -e POSTGRES_DB=mm_local \
        -v $VOL:/var/lib/postgresql/data $PGIMG >/dev/null
    fi
    for _ in $(seq 1 40); do docker exec $PG pg_isready -U postgres -d mm_local >/dev/null 2>&1 && break; sleep 1; done
    docker exec $PG pg_isready -U postgres -d mm_local
    docker build -q -t $IMG "$HERE" >/dev/null
    bash "$0" load
    ;;
  load)
    secrets
    docker run --rm --network $NET "${mounts[@]}" -e MM_PG_ADMIN_PASSWORD -e MM_PG_READER_PASSWORD -e MM_PG_BUILDER_PASSWORD \
      -e PGHOST=$PG -e PGDATABASE=mm_local $IMG python /app/loader.py
    ;;
  serve)
    secrets
    exec docker run -i --rm --network $NET "${mounts[@]}" "${client_env[@]}" $IMG
    ;;
  test)
    secrets
    {
      echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}'
      echo '{"jsonrpc":"2.0","method":"notifications/initialized"}'
      echo '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
      echo '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"nse_quote","arguments":{"symbol":"RELIANCE"}}}'
      echo '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"nse_quote","arguments":{"symbol":"TCS","trade_date":"2024-01-02"}}}'
      echo '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"nse_quote","arguments":{"symbol":"INFY","trade_date":"2025-05-05"}}}'
      echo '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"sec_filings","arguments":{"cik":320193,"form":"10-K","limit":2}}}'
      echo '{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"sec_facts","arguments":{"cik":320193,"concept":"Assets","limit":2}}}'
      sleep 6
    } | docker run -i --rm --network $NET "${mounts[@]}" "${client_env[@]}" $IMG
    ;;
  collect)   # fetch public files into data/raw (needs internet; resumable): bash run.sh collect nse-bhav --from 2018-01-01
    shift
    docker run --rm -v "$RAW:/data" -v "$HERE/collect:/collect:ro" python:3.12-slim python -u /collect/collect.py "$@"
    ;;
  update)    # daily pipeline: collect new files -> rebuild tables -> checks; every step is logged in ops.pipeline_run
    secrets
    logrun() { printf "INSERT INTO ops.pipeline_run(step,status,detail,finished_at) VALUES (:'s',:'t',:'d',now());\n" |
      docker exec -i -e PGPASSWORD="$MM_PG_ADMIN_PASSWORD" $PG psql -U postgres -d mm_local -q -v s="$1" -v t="$2" -v d="$3" >/dev/null 2>&1 || true; }
    for step in "collect daily" "collect news" "load" "test-pit"; do
      if out=$(bash "$0" ${step// / } 2>&1); then logrun "$step" ok "$(echo "$out" | tail -n 2 | tr '\n' ' ')"
      else logrun "$step" failed "$(echo "$out" | tail -n 3 | tr '\n' ' ')"; echo "$out" | tail -n 20; exit 1; fi
    done
    echo "update finished"
    ;;
  refresh)   # weekly: re-fetch Yahoo history and SEC facts for tracked symbols, then rebuild
    bash "$0" collect refresh && bash "$0" load && bash "$0" test-pit
    ;;
  graph)     # rebuild schema graph (sectors, companies, supply links) from saved files and the two optional CSVs
    secrets
    docker run --rm --network $NET "${mounts[@]}" -e MM_PG_ADMIN_PASSWORD -e PGHOST=$PG -e PGDATABASE=mm_local $IMG python /app/graph_loader.py
    ;;
  eval)      # evaluation of the risk and graph tools on a fixed basket of US and Indian stocks
    secrets
    docker run --rm --network $NET -v "$HERE/tests:/tests:ro" "${client_env[@]}" -e MM_PG_READER_PASSWORD $IMG python /tests/eval_stocks.py
    ;;
  test-quant)
    docker run --rm -v "$HERE/tests:/tests:ro" $IMG python /tests/test_quant.py
    ;;
  test-pit)
    secrets
    docker run --rm --network $NET -v "$HERE/tests:/tests:ro" "${mounts[@]}" "${client_env[@]}" $IMG python /tests/test_pit.py
    ;;
  psql)  secrets; docker exec -it $PG psql -U postgres -d mm_local ;;
  down)  docker stop $PG ;;
  wipe)
    docker rm -f $PG >/dev/null 2>&1 || true
    docker volume rm $VOL >/dev/null 2>&1 || true
    docker network rm $NET >/dev/null 2>&1 || true
    docker rmi $IMG >/dev/null 2>&1 || true
    echo "removed container, volume, network and image"
    ;;
  *) echo "usage: bash run.sh {up|test|serve|load|psql|down|wipe}" >&2; exit 2 ;;
esac
