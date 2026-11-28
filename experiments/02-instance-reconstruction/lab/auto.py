"""Auto migration: every ACTIVE top-level instance of Camunda 8.8, one at a time, recreated on 8.9.

Camunda 8.8 is only read. While a run is working, the thread is marked read-only (labcommon.read_only): a call to the 8.8
engine that is neither a GET nor a search stops the item before it is sent.

For each instance: pre-check (can it be rebuilt at all), snapshot into PostgreSQL, rebuild from the snapshot, verify the
copy against the live 8.8 instance. The result is one of

  identical  same waiting tasks and same variables (differences the method is known to leave are listed as notes)
  different  the copy exists but a waiting task or a variable differs
  failed     the rebuild stopped; whatever it had created on 8.9 was cancelled, so no half copy stays
  skipped    the instance holds something this method does not rebuild; nothing was created
  existing   an 8.9 copy was already there

Every result is also written to the table `auto_result`. The lab database lives on an emptyDir: the table does not outlive it.
"""
from __future__ import annotations

import json
import os
import threading
import time
import xml.etree.ElementTree as ET

import labcommon as c
import flow
import rebuild
import snapshot

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates.json"), encoding="utf-8") as _catalogue:
    TEMPLATES: list = json.load(_catalogue)

# What the token may be waiting at in an instance that is rebuilt (BPMN element names). A message catch event is allowed,
# a timer catch event is not; boundary events, event sub-processes, multi-instance bodies and a token already at a join
# are skipped with their reason.
SUPPORTED = {"serviceTask", "callActivity", "subProcess", "userTask", "intermediateCatchEvent"}
BPMN_NS = "{http://www.omg.org/spec/BPMN/20100524/MODEL}"
STATUSES = ("identical", "different", "failed", "skipped", "existing")

_LOCK = threading.Lock()
_STATE: dict = {"running": False, "batch": "", "items": [], "stop": False, "started": 0.0, "finished": 0.0, "error": ""}


def state() -> dict:
    with _LOCK:
        out = {k: v for k, v in _STATE.items() if k != "items"}
        out["items"] = [dict(i) for i in _STATE["items"]]
    out["counts"] = {s: sum(1 for i in out["items"] if i["status"] == s) for s in STATUSES + ("pending", "running")}
    return out


def running() -> bool:
    with _LOCK:
        return _STATE["running"]


def _set(item: dict, **values) -> None:
    with _LOCK:
        item.update(values)


def copies() -> dict:
    """8.8 root key -> the 8.9 instance that was built from it, running or finished (one pass over the pairing variable).
    A finished copy still counts: copying that instance again would run the same business case twice. Only a cancelled copy
    (a discarded half copy, or one removed by hand) frees the original."""
    base = c.engine("8.9")
    out: dict = {}
    with c.quiet():
        usable = {r["processInstanceKey"] for r in c.search(base, "/v2/process-instances/search", {}) if r["state"] in ("ACTIVE", "COMPLETED")}
        for v in c.search(base, "/v2/variables/search", {"name": "legacyProcessInstanceKey"}):
            if v["scopeKey"] == v["processInstanceKey"] and v["processInstanceKey"] in usable:
                out[str(flow.jv(v["value"]))] = v["processInstanceKey"]
    return out


def scan() -> list[dict]:
    """The queue: ACTIVE top-level instances of 8.8, oldest first, with the copy each one already has. Reads only."""
    with c.read_only():
        rows = [r for r in flow.instances("8.8", "all") if not r["parent"]]
    have = copies()
    rows.sort(key=lambda r: int(r["key"]))
    catalogue = {t["id"]: t for t in TEMPLATES}
    out = []
    with c.quiet():
        for r in rows:
            own = flow.own_variables(c.engine("8.8"), r["key"])
            template = catalogue.get(own.get("labTemplate"), {})
            position = next((p for p in template.get("positions", []) if p["id"] == own.get("labPosition")), {})
            out.append({"key": r["key"], "def": r["def"], "businessId": r["businessId"], "start": r["start"], "copy": have.get(r["key"]),
                        "template": template.get("title", ""), "position": position.get("id", ""), "expect": position.get("expect", ""),
                        "status": "existing" if r["key"] in have else "pending", "stage": "", "reason": "", "notes": [], "instances": 0, "ms": 0})
    return out


def tree(base: str, root: str) -> dict:
    """The root and its ACTIVE children as the page reads them: key -> node (waiting jobs, variables, parent)."""
    out = {root: flow.node(base, flow.instance(base, root))}
    for child in c.search(base, "/v2/process-instances/search", {"parentProcessInstanceKey": root, "state": "ACTIVE"}):
        out[child["processInstanceKey"]] = flow.node(base, flow.instance(base, child["processInstanceKey"]))
    return out


def definition(base: str, key: str, cache: dict):
    """The BPMN XML of the definition an instance runs, parsed."""
    definition_key = flow.instance(base, key)["processDefinitionKey"]
    if definition_key not in cache:
        status, xml = c.http("GET", f"{base}/v2/process-definitions/{definition_key}/xml", headers={"Accept": "application/xml, text/plain, */*"})
        if status != 200 or not isinstance(xml, str):
            c.die(f"definition {definition_key} XML: HTTP {status}")
        cache[definition_key] = ET.fromstring(xml)
    return cache[definition_key]


def why_not(root_xml, active: list[dict], completed: set) -> str:
    """Why an instance with these active elements and these completed ones cannot be rebuilt from its definition; "" if it can."""
    elements = {e.get("id"): e for e in root_xml.iter() if e.get("id")}
    tag = lambda e: e.tag.replace(BPMN_NS, "")
    if any(tag(e) == "subProcess" and e.get("triggeredByEvent") == "true" for e in elements.values()):
        return "the process has an event sub-process: not measured"
    waiting = {e["elementId"]: e["type"] for e in active}
    for element_id, kind in waiting.items():
        element = elements.get(element_id)
        if element is None:
            return f"{element_id} is not in the definition"
        if kind == "MULTI_INSTANCE_BODY" or element.find(BPMN_NS + "multiInstanceLoopCharacteristics") is not None:
            return f"{element_id} is a multi-instance activity: not rebuilt"
        if tag(element) not in SUPPORTED:
            return f"waits at {element_id} ({tag(element)}): not rebuilt by this method"
        if tag(element) == "intermediateCatchEvent" and element.find(BPMN_NS + "messageEventDefinition") is None:
            kind_of = "timer" if element.find(BPMN_NS + "timerEventDefinition") is not None else "event"
            return f"waits at the {kind_of} {element_id}: the time or event already waited for would be lost"
        for boundary in elements.values():
            if tag(boundary) == "boundaryEvent" and boundary.get("attachedToRef") == element_id:
                return f"{element_id} has a boundary event ({boundary.get('id')}): its timer or subscription would start again"
    incoming: dict = {}
    for flow_ in elements.values():
        if tag(flow_) == "sequenceFlow":
            incoming.setdefault(flow_.get("targetRef"), []).append(flow_.get("sourceRef"))
    for element_id, element in elements.items():
        if tag(element) in ("parallelGateway", "inclusiveGateway") and len(incoming.get(element_id, [])) > 1:
            arrived = [src for src in incoming[element_id] if src in completed]
            if arrived and len(arrived) < len(incoming[element_id]):
                return f"a token waits at the join {element_id} (arrived from {', '.join(arrived)}): no start instruction can put it there"
    return ""


def precheck(base: str, root: str) -> tuple[str, list[str]]:
    """("" or why this instance is skipped, notes about what will not survive). Reads 8.8 only."""
    children = c.search(base, "/v2/process-instances/search", {"parentProcessInstanceKey": root, "state": "ACTIVE"})
    keys = [root] + [x["processInstanceKey"] for x in children]
    names = [x["processDefinitionId"] for x in children]
    if len(names) != len(set(names)):
        return "two active children of the same process: the rebuild pairs children by process id", []
    for child in children:
        if c.search(base, "/v2/process-instances/search", {"parentProcessInstanceKey": child["processInstanceKey"], "state": "ACTIVE"}):
            return "call activities nested more than one level are not rebuilt", []
    notes, cache = [], {}
    for key in keys:
        elements = c.search(base, "/v2/element-instances/search", {"processInstanceKey": key})
        active = [e for e in elements if e["state"] == "ACTIVE" and e["type"] != "PROCESS"]
        why = why_not(definition(base, key, cache), active, {e["elementId"] for e in elements if e["state"] == "COMPLETED"})
        if why:
            return why, []
        if key == root and not active:
            return "no active element: the token waits where a start instruction cannot put it", []
        if any(e["type"] == "USER_TASK" for e in active):
            if any(t.get("assignee") for t in c.search(base, "/v2/user-tasks/search", {"processInstanceKey": key, "state": "CREATED"})):
                return "a user task is assigned: the assignment is not carried over", []
        if c.search(base, "/v2/incidents/search", {"processInstanceKey": key, "state": "ACTIVE"}):
            notes.append(f"{key}: the incident is not carried over")
        for job in flow.active_jobs(base, key).values():
            if job["state"] == "FAILED":
                notes.append(f"{key}: job {job['type']} had {job['retries']} retries left; the copy starts with the model's value")
    return "", notes


def compare(base88: str, base89: str, root: str, mapping: dict) -> tuple[list[str], list[str]]:
    """(differences, known differences) between the live 8.8 tree and the copy: waiting tasks and variables, instance by instance."""
    source = tree(base88, root)
    diffs, known = [], []
    for old, src in source.items():
        if old not in mapping:
            diffs.append(f"{src['def']} {old}: no copy")
            continue
        dst = flow.node(base89, flow.instance(base89, mapping[old]["new"]))
        here, there = src["waiting"], dst["waiting"]
        if here != there or sorted(src["jobs"]) != sorted(dst["jobs"]):
            diffs.append(f"{src['def']}: 8.8 waits at {', '.join(here) or 'nothing'}, 8.9 at {', '.join(there) or 'nothing'}")
        for element_id in sorted(set(src["locals"]) | set(dst["locals"])):
            if src["locals"].get(element_id, {}) != dst["locals"].get(element_id, {}):
                diffs.append(f"{src['def']}: local variables of {element_id} differ")
        parent = source.get(src["parent"] or "", {}).get("vars", {})
        for name in sorted(set(src["vars"]) | set(dst["vars"])):
            if name not in dst["vars"]:
                diffs.append(f"{src['def']}: variable {name} is missing on 8.9")
            elif name not in src["vars"]:
                if src["parent"] and name in parent and parent[name] == dst["vars"][name]:
                    known.append(f"{src['def']}: {name} was inherited from the parent when the call activity was re-entered")
                else:
                    diffs.append(f"{src['def']}: variable {name} exists only on 8.9")
            elif src["vars"][name] != dst["vars"][name]:
                diffs.append(f"{src['def']}: variable {name} differs")
    return diffs, known


def discard(base89: str, created: list[str]) -> str:
    """Cancel what a stopped rebuild had created on 8.9 (never anything on 8.8), so that no half copy passes for a copy."""
    said = ""
    for key in created:
        status, _ = c.http("POST", f"{base89}/v2/process-instances/{key}/cancellation", {})
        if status in (200, 204, 404):
            said += f"; the partial copy {key} was cancelled"
        else:
            said += f"; the partial copy {key} could NOT be cancelled (HTTP {status}): remove it by hand"
    return said


def migrate_one(item: dict) -> None:
    base88, base89 = c.engine("8.8"), c.engine("8.9")
    root, started = item["key"], time.time()
    created: list[str] = []
    try:
        with c.read_only():
            _set(item, status="running", stage="check")
            why, notes = precheck(base88, root)
            if why:
                _set(item, status="skipped", reason=why)
                return
            _set(item, stage="snapshot", notes=notes)
            run_id = snapshot.store(base88, root)
            _set(item, stage="rebuild")
            mapping = rebuild.rebuild(base89, run_id, created=created)
            _set(item, stage="verify", copy=mapping[root]["new"], instances=len(mapping))

            def settled():
                if not all(flow.own_variables(base89, m["new"]).get("legacyProcessInstanceKey") == old for old, m in mapping.items()):
                    return None
                return True if not compare(base88, base89, root, mapping)[0] else None
            try:
                c.wait_until("the copy to read like the original", settled, seconds=40, every=2)
            except c.LabError:
                pass  # the comparison below says what still differs
            diffs, known = compare(base88, base89, root, mapping)
        _set(item, status="different" if diffs else "identical", reason="; ".join(diffs), notes=notes + known)
    except (c.LabError, Exception) as error:  # noqa: BLE001  (LabError is a SystemExit)
        reason = error.message if isinstance(error, c.LabError) else f"{type(error).__name__}: {error}"
        try:
            reason += discard(base89, created)
        except Exception as again:  # noqa: BLE001
            reason += f"; cancelling the partial copy also failed: {again}"
        _set(item, status="failed", reason=reason, copy=None)
    finally:
        _set(item, ms=int((time.time() - started) * 1000), stage="")


def record(batch: str, item: dict) -> None:
    c.pg("INSERT INTO auto_result (batch, root_key, status, reason, notes, copy_key, instances, ms) VALUES (%s, %s, %s, %s, %s, %s, %s, %s);" % (
        c.lit(batch), c.lit(item["key"]), c.lit(item["status"]), c.lit(item["reason"]), c.lit(item["notes"]), c.lit(item["copy"]),
        c.lit(item["instances"]), c.lit(item["ms"])), role="snapshot_rw")


def prepare() -> dict:
    """Scan and keep the queue for a run. Refused while a run is working."""
    items = scan()
    with _LOCK:
        if _STATE["running"]:
            c.die("auto migration is running")
        _STATE.update(items=items, batch="", stop=False, started=0.0, finished=0.0, error="")
    return state()


def start(done) -> None:
    """Run the queue in a background thread. `done` is called when it ends (the server releases its write lock there)."""
    items = scan()
    todo = [i for i in items if i["status"] == "pending"]
    if not todo:
        with _LOCK:
            _STATE.update(items=items)
        c.die("nothing to migrate: no active 8.8 instance without a copy")
    batch = time.strftime("b%Y%m%d-%H%M%S")
    with _LOCK:
        _STATE.update(running=True, items=items, batch=batch, stop=False, started=time.time(), finished=0.0, error="")

    def work():
        try:
            with open(os.path.join(os.path.dirname(__file__), "schema.sql"), encoding="utf-8") as schema:
                c.pg(schema.read(), role="snapshot_rw")
            for item in todo:
                with _LOCK:
                    if _STATE["stop"]:
                        break
                with c.collect() as seqs:
                    try:
                        migrate_one(item)
                        record(batch, item)
                    finally:
                        c.tag(seqs, item["key"])
        except (c.LabError, Exception) as error:  # noqa: BLE001
            with _LOCK:
                _STATE["error"] = error.message if isinstance(error, c.LabError) else f"{type(error).__name__}: {error}"
        finally:
            with _LOCK:
                _STATE.update(running=False, finished=time.time())
            done()

    threading.Thread(target=work, name="auto-migration", daemon=True).start()


def stop() -> dict:
    """Stop after the instance being worked on."""
    with _LOCK:
        _STATE["stop"] = True
    return state()


def advance(base: str, key: str, step) -> None:
    """Complete the job that waits at the step's element, anywhere in the instance tree, with the step's variables."""
    element, variables = (step, {}) if isinstance(step, str) else (step["element"], step.get("variables", {}))

    def waiting():
        for node in tree(base, key).values():
            if element in node["jobs"]:
                return node["jobs"][element]["key"]
        return None
    job = c.wait_until(f"a job at {element} in {key}", waiting, seconds=40, every=1)
    status, out = c.http("POST", f"{base}/v2/jobs/{job}/completion", {"variables": {f"labMove_{element}": "next", **variables}})
    if status not in (200, 204):
        c.die(f"completing {element}: HTTP {status} {out}")
    c.wait_until(f"{element} to be done", lambda: waiting() != job, seconds=40, every=1)


def samples(template_id: str = "") -> dict:
    """New 8.8 instances at the positions listed in lab/templates.json (all templates, or one). Not part of a migration run."""
    if running():
        c.die("auto migration is running")
    chosen = [t for t in TEMPLATES if not template_id or t["id"] == template_id]
    if not chosen:
        c.die("unknown template")
    base = c.engine("8.8")
    flow.deploy(base)
    made = []
    for template in chosen:
        for position in template["positions"]:
            variables = {"businessId": f"{template['id']}-{position['id']}-{time.strftime('%H%M%S')}", "labTemplate": template["id"],
                         "labPosition": position["id"], "customer": {"name": "Aoi", "tier": "gold"}, "amount": 1200.5, "items": ["x", 2], "note": None}
            status, out = c.http("POST", base + "/v2/process-instances", {"processDefinitionId": template["process"], "variables": variables})
            if status != 200:
                c.die(f"starting {template['process']} failed: HTTP {status} {out}")
            key = out["processInstanceKey"]
            # (the secondary storage trails the engine: a search says when the instance and its first element are readable)
            c.wait_until(f"{key} to reach its first element", lambda: c.search(base, "/v2/process-instances/search", {"processInstanceKey": key}) and [
                e for e in c.search(base, "/v2/element-instances/search", {"processInstanceKey": key, "state": "ACTIVE"}) if e["type"] != "PROCESS"], seconds=60, every=1)
            c.wait_until(f"{key} to be readable", lambda: c.http("GET", f"{base}/v2/process-instances/{key}")[0] == 200, seconds=60, every=1)
            for step in position["steps"]:
                advance(base, key, step)
            made.append(key)
    return {"started": made}
