"""Recreate one snapshot tree's in-flight instances on Camunda 8.9, using ONLY the PostgreSQL snapshot.

The page's Migration button calls rebuild(base, run_id). The only database role used is `snapshot_ro` (it can read the
snapshot database and open nothing else) and the only engine address is the 8.9 one: Camunda 8.8 is not contacted, so the
rebuild cannot lean on it.

Parent kept: create the top-level instance with one start instruction per active element (a call activity or a service
task of the top-level process), so every child starts fresh AND linked to it; then move each child to the element it waited
at, in one modification request that activates the snapshot element (its variables restored, including element-scope ones
through `scopeId`) and terminates the freshly started first element. Every new instance carries the variable
`legacyProcessInstanceKey` (the 8.8 key): the page pairs the two engines with it. The parent-less alternative (every child
created on its own) is what the documentation describes and what loses the parent link; see docs/findings.md.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import labcommon as c  # noqa: E402

CONTAINERS = {"SUB_PROCESS", "EVENT_SUB_PROCESS", "MULTI_INSTANCE_BODY"}


def snapshot(run_id: str) -> dict:
    """Everything the rebuild needs, read as snapshot_ro. v1 rows are the primary source, v2 supplies parents and tags."""
    q = lambda sql: [json.loads(line) for line in c.pg(sql, role="snapshot_ro").splitlines() if line.strip()]
    r = c.lit(run_id)
    return {
        "definitions": q(f"SELECT row_to_json(d)::text FROM (SELECT definition_key, bpmn_process_id, version, xml FROM definition WHERE run_id={r}) d"),
        "instances": q(f"SELECT row_to_json(i)::text FROM (SELECT instance_key, definition_key, bpmn_process_id, version, state, parent_instance_key, "
                       f"parent_element_instance_key, root_instance_key, tags FROM instance WHERE run_id={r} AND api='v2' ORDER BY instance_key) i"),
        "elements": q(f"SELECT row_to_json(e)::text FROM (SELECT element_instance_key, instance_key, element_id, element_type, state FROM element_instance "
                      f"WHERE run_id={r} AND api='v1' ORDER BY element_instance_key) e"),
        "variables": q(f"SELECT row_to_json(v)::text FROM (SELECT DISTINCT instance_key, scope_key, name, value FROM variable WHERE run_id={r} AND api='v1') v"),
    }


def active_leaves(snap: dict, instance_key: str) -> list[dict]:
    rows = [e for e in snap["elements"] if e["instance_key"] == instance_key and e["state"] == "ACTIVE" and e["element_type"] not in CONTAINERS]
    return sorted(rows, key=lambda e: int(e["element_instance_key"]))


def scope_element(snap: dict, scope_key: str) -> dict | None:
    return next((e for e in snap["elements"] if e["element_instance_key"] == scope_key), None)


def variable_groups(snap: dict, instance_key: str) -> tuple[dict, dict]:
    """(process-scope variables, {scope element id: variables of that element scope}) with JSON values decoded."""
    top, local = {}, {}
    for v in snap["variables"]:
        if v["instance_key"] != instance_key:
            continue
        value = json.loads(v["value"]) if v["value"] is not None else None
        if v["scope_key"] == instance_key:
            top[v["name"]] = value
        else:
            # Elasticsearch keeps the local variables of scopes that already ended (a finished sub-process, a finished
            # task). Only a scope that is still ACTIVE at the snapshot is live state worth restoring.
            owner = scope_element(snap, v["scope_key"])
            if owner and owner["state"] == "ACTIVE":
                local.setdefault(owner["element_id"], {})[v["name"]] = value
    return top, local


def deploy_definitions(base: str, snap: dict) -> None:
    files = {f"{d['bpmn_process_id']}.bpmn": d["xml"].encode() for d in snap["definitions"]}
    out = c.deploy(base, files)
    got = {(d.get("processDefinition") or {}).get("processDefinitionId"): (d.get("processDefinition") or {}).get("processDefinitionVersion")
           for d in out.get("deployments", [])}
    for d in snap["definitions"]:
        if got.get(d["bpmn_process_id"]) != d["version"]:
            print(f"note: {d['bpmn_process_id']} is version {got.get(d['bpmn_process_id'])} on 8.9, version {d['version']} on 8.8 (pin follows 8.9)")


def create(base: str, inst: dict, variables: dict, starts: list[str], extra_tags: list[str]) -> dict:
    tags = [t for t in (inst.get("tags") or []) if not t.startswith("run:")] + extra_tags
    # The 8.8 key is carried as a variable AND as tags. Observed on 8.9.28 with RDBMS storage: tags given together with
    # startInstructions are echoed in the create response but are not stored, so the variable is the carrier.
    variables = {**variables, "legacyProcessInstanceKey": inst["instance_key"]}
    body = {"processDefinitionId": inst["bpmn_process_id"], "processDefinitionVersion": -1, "variables": variables,
            "tags": tags, "startInstructions": [{"elementId": e} for e in starts]}
    status, out = c.http("POST", base + "/v2/process-instances", body)
    if status != 200:
        c.die(f"creating {inst['bpmn_process_id']} (legacy {inst['instance_key']}) failed: HTTP {status} {out}")
    return out


def active_elements(base: str, instance_key: str) -> list[dict]:
    return [e for e in c.search(base, "/v2/element-instances/search", {"processInstanceKey": instance_key, "state": "ACTIVE"})
            if e["type"] not in CONTAINERS]


def move_child(base: str, snap: dict, child: dict, new_key: str) -> dict:
    """Strategy A: the fresh child sits at its first element; activate the snapshot element and terminate that one."""
    want = active_leaves(snap, child["instance_key"])
    top, local = variable_groups(snap, child["instance_key"])
    fresh = c.wait_until(f"fresh element of {new_key}", lambda: active_elements(base, new_key))
    instructions = []
    for index, leaf in enumerate(want):
        step = {"elementId": leaf["element_id"], "variableInstructions": []}
        if index == 0:
            step["variableInstructions"].append({"variables": {**top, "legacyProcessInstanceKey": child["instance_key"]}})
        for scope_id, values in local.items():
            if scope_id != leaf["element_id"] and index == 0:  # the activated task builds its own scope from its input mapping
                step["variableInstructions"].append({"variables": values, "scopeId": scope_id})
        instructions.append(step)
    body = {"activateInstructions": instructions, "terminateInstructions": [{"elementInstanceKey": e["elementInstanceKey"]} for e in fresh]}
    status, out = c.http("POST", f"{base}/v2/process-instances/{new_key}/modification", body)
    if status not in (200, 204):
        c.die(f"modifying {new_key} (legacy {child['instance_key']}) failed: HTTP {status} {out}")
    return {"fresh": [e["elementId"] for e in fresh], "activated": [w["element_id"] for w in want]}


def restore_locals(base: str, snap: dict, old_key: str, new_key: str) -> None:
    """The top-level instance is created with its instance variables only. Variables of an element scope that is still active
    (a sub-process the token is inside, a task's own scope) are set afterwards on the new element instance, locally."""
    _, local = variable_groups(snap, old_key)
    for element_id, values in local.items():
        found = c.wait_until(f"the element {element_id} of {new_key}", lambda: [
            e for e in c.search(base, "/v2/element-instances/search", {"processInstanceKey": new_key, "state": "ACTIVE"}) if e["elementId"] == element_id])
        status, out = c.http("PUT", f"{base}/v2/element-instances/{found[0]['elementInstanceKey']}/variables", {"variables": values, "local": True})
        if status not in (200, 204):
            c.die(f"setting the local variables of {element_id} on {new_key} failed: HTTP {status} {out}")


def rebuild(base: str, run_id: str, created: list | None = None) -> dict:
    """Recreate every active root of the run on 8.9; returns {8.8 key: {"new": 8.9 key, "role": ...}}. Each new top-level
    instance is also appended to `created` as soon as it exists, so a caller can cancel a rebuild that stops half way."""
    snap = snapshot(run_id)
    if not snap["instances"]:
        c.die(f"the snapshot holds no instances for run {run_id}")
    deploy_definitions(base, snap)
    mapping = {}
    for root in [i for i in snap["instances"] if not i["parent_instance_key"] and i["state"] == "ACTIVE"]:
        top_vars, _ = variable_groups(snap, root["instance_key"])
        starts = [e["element_id"] for e in active_leaves(snap, root["instance_key"])]
        if not starts:  # without a start instruction the instance would begin at its start event: not a reconstruction
            c.die(f"the snapshot shows no active element for {root['bpmn_process_id']} (legacy {root['instance_key']}); it would start from the beginning")
        new = create(base, root, top_vars, starts, ["migrated:from-8.8", f"legacyKey:{root['instance_key']}"])
        if created is not None:
            created.append(new["processInstanceKey"])
        mapping[root["instance_key"]] = {"new": new["processInstanceKey"], "role": "root"}
        restore_locals(base, snap, root["instance_key"], new["processInstanceKey"])
        kids =[i for i in snap["instances"] if i["parent_instance_key"] == root["instance_key"] and i["state"] == "ACTIVE"]  # a finished child has nothing to recreate
        def children():
            rows = c.search(base, "/v2/process-instances/search", {"parentProcessInstanceKey": new["processInstanceKey"], "state": "ACTIVE"})
            return {r["processDefinitionId"]: r["processInstanceKey"] for r in rows} if len(rows) >= len(kids) else None
        fresh = c.wait_until(f"children of {new['processInstanceKey']}", children) if kids else {}  # no active child: only the top-level tasks wait
        for kid in kids:
            moved = move_child(base, snap, kid, fresh[kid["bpmn_process_id"]])
            mapping[kid["instance_key"]] = {"new": fresh[kid["bpmn_process_id"]], "role": "child-linked", **moved}
    return mapping
