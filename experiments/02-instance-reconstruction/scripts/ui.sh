#!/usr/bin/env bash
# Start the experiment page: two kubectl port-forwards (one per engine), then the local server. Stops all on Ctrl-C.
# There are no defaults on purpose; name the lab you mean:
#   LAB_NAMESPACE=<namespace> LAB_SVC_88=<8.8 service> LAB_SVC_89=<8.9 service> LAB_PG_DEPLOY=<postgres deployment> scripts/ui.sh
set -euo pipefail
: "${LAB_NAMESPACE:?set LAB_NAMESPACE}" "${LAB_SVC_88:?set LAB_SVC_88}" "${LAB_SVC_89:?set LAB_SVC_89}" "${LAB_PG_DEPLOY:?set LAB_PG_DEPLOY}"
here=$(cd "$(dirname "$0")/.." && pwd)
p88=${LAB_PORT_88:-18088}; p89=${LAB_PORT_89:-18089}; page=${LAB_PAGE_PORT:-8099}
pids=()
cleanup() { for p in "${pids[@]:-}"; do [[ -n $p ]] && kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT INT TERM
kubectl -n "$LAB_NAMESPACE" port-forward "svc/$LAB_SVC_88" "$p88:8080" >/dev/null & pids+=($!)
kubectl -n "$LAB_NAMESPACE" port-forward "svc/$LAB_SVC_89" "$p89:8080" >/dev/null & pids+=($!)
for _ in $(seq 1 30); do
  curl -fsS -m 2 "http://127.0.0.1:$p88/v2/topology" >/dev/null 2>&1 && curl -fsS -m 2 "http://127.0.0.1:$p89/v2/topology" >/dev/null 2>&1 && break
  sleep 1
done
export LAB_ENGINE_88="http://127.0.0.1:$p88" LAB_ENGINE_89="http://127.0.0.1:$p89"
export LAB_PG_EXEC="kubectl -n $LAB_NAMESPACE exec -i deploy/$LAB_PG_DEPLOY --"
python3 "$here/lab/serve.py" --port "$page"
