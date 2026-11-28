"""Copy every runtime fact of ONE instance tree from Camunda 8.8 into the PostgreSQL database `snapshot`.

The page's Migration button calls store(base, root_key). Scope: the top-level instance with that key and, by the parent
links, every child instance below it. For each instance the primary read is the Operate v1 API (it reads Elasticsearch):
instances, flow-node instances, variables. The v2 search API is read next to it for what v1 does not carry (parent links,
tags, jobs, incidents, definition XML) and as the cross-check; both go into the same tables, told apart by the `api`
column. Every response is also stored unchanged in `raw`. The snapshot waits until Elasticsearch has caught up with the
engine: it reads again until two consecutive reads agree.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import labcommon as c  # noqa: E402

HERE = os.path.dirname(__file__)


def v1_search(base: str, path: str, filt: dict, raw: list, *, size: int = 1000) -> list[dict]:
    status, out = c.http("POST", base + path, {"filter": filt, "size": size})
    if status != 200:
        c.die(f"{path} answered HTTP {status}: {out}")
    raw.append(("v1", path, filt, out))
    if out.get("total", 0) > len(out.get("items", [])):
        c.die(f"{path}: {out['total']} rows but only {len(out['items'])} returned; raise the size")
    return out.get("items", [])


def v2_search(base: str, path: str, filt: dict, raw: list) -> list[dict]:
    items = c.search(base, path, filt)
    raw.append(("v2", path, filt, {"items": items}))
    return items


def tree(base: str, root_key: str, raw: list) -> list[dict]:
    """v2 instances: the root with this key (it must be ACTIVE) plus everything below it through parentProcessInstanceKey."""
    found = {r["processInstanceKey"]: r for r in v2_search(base, "/v2/process-instances/search", {"processInstanceKey": root_key, "state": "ACTIVE"}, raw)}
    if not found:
        c.die(f"instance {root_key} is not an active instance on 8.8")
    frontier = list(found)
    while frontier:
        nxt = []
        for key in frontier:
            for child in v2_search(base, "/v2/process-instances/search", {"parentProcessInstanceKey": key}, raw):
                if child["processInstanceKey"] not in found:
                    found[child["processInstanceKey"]] = child
                    nxt.append(child["processInstanceKey"])
        frontier = nxt
    return list(found.values())


def read_all(base: str, root_key: str) -> dict:
    raw: list = []
    insts = tree(base, root_key, raw)
    keys = [i["processInstanceKey"] for i in insts]
    roots = {}
    for i in insts:
        node = i
        while node.get("parentProcessInstanceKey"):
            node = next(x for x in insts if x["processInstanceKey"] == node["parentProcessInstanceKey"])
        roots[i["processInstanceKey"]] = node["processInstanceKey"]
    data = {"raw": raw, "v2_instances": insts, "roots": roots, "v1_instances": [], "v1_elements": [], "v1_variables": [],
            "v2_elements": [], "v2_variables": [], "jobs": [], "incidents": [], "definitions": {}}
    v1_all = {str(i["key"]): i for i in v1_search(base, "/v1/process-instances/search", {}, raw)}
    for key in keys:
        if key in v1_all:
            data["v1_instances"].append(v1_all[key])
        data["v1_elements"] += v1_search(base, "/v1/flownode-instances/search", {"processInstanceKey": int(key)}, raw)
        data["v1_variables"] += v1_search(base, "/v1/variables/search", {"processInstanceKey": int(key)}, raw)
        data["v2_elements"] += v2_search(base, "/v2/element-instances/search", {"processInstanceKey": key}, raw)
        data["v2_variables"] += v2_search(base, "/v2/variables/search", {"processInstanceKey": key}, raw)
        data["jobs"] += v2_search(base, "/v2/jobs/search", {"processInstanceKey": key}, raw)
        data["incidents"] += v2_search(base, "/v2/incidents/search", {"processInstanceKey": key}, raw)
    for definition_key in sorted({i["processDefinitionKey"] for i in insts}):
        status, xml = c.http("GET", f"{base}/v2/process-definitions/{definition_key}/xml", headers={"Accept": "application/xml, text/plain, */*"})
        if status != 200 or not isinstance(xml, str):
            c.die(f"definition {definition_key} XML: HTTP {status}")
        data["definitions"][definition_key] = xml
    return data


def fingerprint(data: dict) -> tuple:
    return (len(data["v2_instances"]), len(data["v1_instances"]), len(data["v1_elements"]), len(data["v2_elements"]),
            len(data["v1_variables"]), len(data["v2_variables"]), len(data["jobs"]), len(data["incidents"]))


def stable(base: str, root_key: str) -> dict:
    last = {"v": None}

    def step():
        data = read_all(base, root_key)
        same = fingerprint(data) == last["v"] and data["v2_instances"]
        last["v"] = fingerprint(data)
        return data if same else None
    return c.wait_until("two identical reads (Elasticsearch caught up)", step, seconds=120, every=3, log_calls=True)


def statements(run_id: str, data: dict, version: str) -> str:
    q = c.lit
    out = [f"DELETE FROM run WHERE run_id = {q(run_id)};"]
    for table in ("definition", "instance", "element_instance", "variable", "job", "incident", "raw"):
        out.append(f"DELETE FROM {table} WHERE run_id = {q(run_id)};")
    out.append(f"INSERT INTO run (run_id, source_version, note) VALUES ({q(run_id)}, {q(version)}, 'read through the 8.8 v1 and v2 APIs');")
    for key, xml in data["definitions"].items():
        inst = next(i for i in data["v2_instances"] if i["processDefinitionKey"] == key)
        out.append("INSERT INTO definition VALUES (%s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(key), q(inst["processDefinitionId"]), inst["processDefinitionVersion"], q(inst.get("processDefinitionName")), q(xml)))
    for i in data["v2_instances"]:
        out.append("INSERT INTO instance VALUES (%s, 'v2', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(i["processInstanceKey"]), q(i["processDefinitionKey"]), q(i["processDefinitionId"]), i["processDefinitionVersion"],
            q(i["state"]), q(i.get("hasIncident")), q(i.get("parentProcessInstanceKey")), q(i.get("parentElementInstanceKey")),
            q(data["roots"][i["processInstanceKey"]]), q(i.get("tags") or []), q(i.get("startDate"))))
    for i in data["v1_instances"]:
        out.append("INSERT INTO instance (run_id, api, instance_key, definition_key, bpmn_process_id, version, state, has_incident, start_date) "
                   "VALUES (%s, 'v1', %s, %s, %s, %s, %s, %s, %s);" % (
                       q(run_id), q(str(i["key"])), q(str(i["processDefinitionKey"])), q(i["bpmnProcessId"]), i["processVersion"],
                       q(i["state"]), q(i.get("incident")), q(i.get("startDate"))))
    for e in data["v1_elements"]:
        out.append("INSERT INTO element_instance VALUES (%s, 'v1', %s, %s, %s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(str(e["key"])), q(str(e["processInstanceKey"])), q(e["flowNodeId"]), q(e.get("type")), q(e["state"]),
            q(e.get("incident")), q(e.get("startDate")), q(e.get("endDate"))))
    for e in data["v2_elements"]:
        out.append("INSERT INTO element_instance VALUES (%s, 'v2', %s, %s, %s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(e["elementInstanceKey"]), q(e["processInstanceKey"]), q(e["elementId"]), q(e.get("type")), q(e["state"]),
            q(e.get("hasIncident")), q(e.get("startDate")), q(e.get("endDate"))))
    for v in data["v1_variables"]:
        out.append("INSERT INTO variable VALUES (%s, 'v1', %s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(str(v["key"])), q(str(v["processInstanceKey"])), q(str(v.get("scopeKey"))), q(v["name"]), q(v.get("value")), q(v.get("truncated"))))
    for v in data["v2_variables"]:
        out.append("INSERT INTO variable VALUES (%s, 'v2', %s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(v["variableKey"]), q(v["processInstanceKey"]), q(v.get("scopeKey")), q(v["name"]), q(v.get("value")), q(v.get("isTruncated"))))
    for j in data["jobs"]:
        out.append("INSERT INTO job VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(j["jobKey"]), q(j["processInstanceKey"]), q(j.get("elementInstanceKey")), q(j.get("elementId")), q(j.get("type")),
            q(j.get("state")), j.get("retries"), q(j.get("errorMessage")), q(j.get("worker"))))
    for n in data["incidents"]:
        out.append("INSERT INTO incident VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);" % (
            q(run_id), q(n["incidentKey"]), q(n["processInstanceKey"]), q(n.get("elementInstanceKey")), q(n.get("elementId")), q(n.get("jobKey")),
            q(n.get("errorType")), q(n.get("errorMessage")), q(n.get("state"))))
    for api, endpoint, request, response in data["raw"]:
        out.append("INSERT INTO raw (run_id, api, endpoint, request, response) VALUES (%s, %s, %s, %s, %s);" % (
            q(run_id), q(api), q(endpoint), q(json.dumps(request, sort_keys=True)), q(json.dumps(response, sort_keys=True))))
    return "BEGIN;\n" + "\n".join(out) + "\nCOMMIT;\n"


def store(base: str, root_key: str) -> str:
    """Read the tree of one root from 8.8 and keep it in the snapshot database as run `i<root key>`; returns that run id."""
    run_id = f"i{root_key}"
    status, topo = c.http("GET", base + "/v2/topology")
    version = (topo or {}).get("gatewayVersion", "unknown")
    c.pg(open(os.path.join(HERE, "schema.sql")).read(), role="snapshot_rw")
    data = stable(base, root_key)
    c.pg(statements(run_id, data, version), role="snapshot_rw")
    return run_id
