"""The operations behind the page: list and read instances, start, step (next / back), edit variables, migrate 8.8 -> 8.9.

Every function checks its input (keys are digits, names are identifiers, the task must exist in the model) and talks only to
the two lab engines and the snapshot database. Reads that only keep the screen current run quiet (not in the call list).
Nothing here is generic: there is no way to send an arbitrary request to an engine.
"""
from __future__ import annotations

import glob
import json
import os
import random
import re
import time

import labcommon as c
import model
import rebuild
import snapshot

MODELS = model.load()
BPMN = os.path.join(model.ROOT, "bpmn")
KEY = re.compile(r"^[0-9]{1,20}$")
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")
SYSTEM = ("labMove_", "legacyProcessInstanceKey")
FINISHED_JOB = {"COMPLETED", "CANCELED", "ERROR_THROWN"}
WHICH = {"top": "lab-top", "a": "lab-child-a", "b": "lab-child-b", "c": "lab-child-c"}
MAX_VARIABLES_BYTES = 20000


def jv(text):
    try:
        return json.loads(text) if text is not None else None
    except (TypeError, ValueError):
        return text


def check_key(key) -> str:
    if not isinstance(key, str) or not KEY.match(key):
        c.die("bad instance key")
    return key


def check_version(version) -> str:
    if version not in ("8.8", "8.9"):
        c.die("version must be 8.8 or 8.9")
    return version


def health(version: str) -> dict:
    base = c.engine(check_version(version))
    with c.quiet():
        try:
            status, topo = c.http("GET", base + "/v2/topology", timeout=6)
        except OSError as error:
            return {"up": False, "error": str(error)}
    return {"up": status == 200, "version": (topo or {}).get("gatewayVersion") if status == 200 else None}


def own_variables(base: str, key: str) -> dict:
    """Variables of the process-instance scope itself (not of an element scope), JSON decoded."""
    return {v["name"]: jv(v["value"]) for v in c.search(base, "/v2/variables/search", {"processInstanceKey": key}) if v["scopeKey"] == key}


def active_jobs(base: str, key: str) -> dict:
    """elementId -> the job that waits there now."""
    out = {}
    for j in c.search(base, "/v2/jobs/search", {"processInstanceKey": key}):
        if j["state"] not in FINISHED_JOB:
            out[j["elementId"]] = {"key": j["jobKey"], "state": j["state"], "retries": j["retries"], "type": j["type"]}
    return out


def instance(base: str, key: str) -> dict:
    status, out = c.http("GET", f"{base}/v2/process-instances/{key}")
    if status != 200:
        c.die(f"instance {key}: HTTP {status}")
    return out


def root_of(base: str, key: str) -> str:
    inst = instance(base, key)
    while inst.get("parentProcessInstanceKey"):
        inst = instance(base, inst["parentProcessInstanceKey"])
    return inst["processInstanceKey"]


def pair_of(version: str, key: str) -> str | None:
    """The key of the 8.8 root instance this instance belongs to (for an 8.9 copy: the root's legacyProcessInstanceKey)."""
    base = c.engine(version)
    with c.quiet():
        root = root_of(base, key)
        return root if version == "8.8" else own_variables(base, root).get("legacyProcessInstanceKey")


def instances(version: str, which: str) -> list:
    """Active instances of one engine for the drop-down: the top-level workflow by default, or one child workflow, or all."""
    base = c.engine(check_version(version))
    with c.quiet():
        rows = c.search(base, "/v2/process-instances/search", {"state": "ACTIVE"})
        own = {}
        for name in ("businessId", "legacyProcessInstanceKey"):
            for v in c.search(base, "/v2/variables/search", {"name": name}):
                if v["scopeKey"] == v["processInstanceKey"]:
                    own.setdefault(v["processInstanceKey"], {})[name] = jv(v["value"])
    out = []
    for r in rows:
        k = r["processDefinitionId"]
        if which == "top" and r.get("parentProcessInstanceKey"):
            continue
        if which in ("a", "b", "c") and k != WHICH[which]:
            continue
        mine = own.get(r["processInstanceKey"], {})
        out.append({"key": r["processInstanceKey"], "def": k, "parent": r.get("parentProcessInstanceKey"),
                    "businessId": mine.get("businessId"), "legacy": mine.get("legacyProcessInstanceKey"), "start": r.get("startDate")})
    return sorted(out, key=lambda x: int(x["key"]), reverse=True)


def node(base: str, inst: dict) -> dict:
    k = inst["processInstanceKey"]
    seen, waiting, scopes = {}, [], {}
    for e in c.search(base, "/v2/element-instances/search", {"processInstanceKey": k}):
        if e["type"] == "PROCESS":
            continue
        if e["state"] == "ACTIVE":
            waiting.append(e["elementId"])
            scopes[e["elementInstanceKey"]] = e["elementId"]
        row = seen.setdefault(e["elementId"], {"state": e["state"], "key": e["elementInstanceKey"], "visits": 0})
        if e["state"] != "TERMINATED":  # the rebuild terminates the freshly started first element: not a visit
            row["visits"] += 1
        if int(e["elementInstanceKey"]) > int(row["key"]) and (e["state"] != "TERMINATED" or row["state"] == "TERMINATED"):
            row["state"], row["key"] = e["state"], e["elementInstanceKey"]
    vars_, moves, own = {}, {}, own_variables(base, k)
    for name, value in own.items():
        if name.startswith("labMove_"):
            moves[name[len("labMove_"):]] = value
        elif name != "legacyProcessInstanceKey":
            vars_[name] = value
    locals_ = {}  # variables of element scopes that are still active (a sub-process, a task with an input mapping)
    for v in c.search(base, "/v2/variables/search", {"processInstanceKey": k}):
        if v["scopeKey"] in scopes and not v["name"].startswith("labMove_"):
            locals_.setdefault(scopes[v["scopeKey"]], {})[v["name"]] = jv(v["value"])
    return {"key": k, "def": inst["processDefinitionId"], "state": inst["state"], "parent": inst.get("parentProcessInstanceKey"),
            "elements": seen, "jobs": active_jobs(base, k), "waiting": sorted(waiting), "locals": locals_, "vars": vars_, "moves": moves,
            "legacy": own.get("legacyProcessInstanceKey")}


def detail(version: str, key: str) -> dict:
    """The selected instance and, below it, the newest child of each workflow (a step back through a call activity starts a new one)."""
    base = c.engine(check_version(version))
    check_key(key)
    with c.quiet():
        top = instance(base, key)
        nodes = [node(base, top)]
        newest = {}
        for r in c.search(base, "/v2/process-instances/search", {"parentProcessInstanceKey": key}):
            if r["processDefinitionId"] not in newest or int(r["processInstanceKey"]) > int(newest[r["processDefinitionId"]]["processInstanceKey"]):
                newest[r["processDefinitionId"]] = r
        for child in newest.values():
            nodes.append(node(base, child))
        pair = pair_of(version, key)
    return {"version": version, "key": key, "def": top["processDefinitionId"], "pair": pair, "nodes": nodes}


def deploy(base: str) -> None:
    files = {os.path.basename(f): open(f, "rb").read() for f in sorted(glob.glob(os.path.join(BPMN, "*.bpmn")))}
    c.deploy(base, files)


def start() -> dict:
    """A new top-level instance on 8.8 with a few variables of every kind (text, number, object, list, null)."""
    base = c.engine("8.8")
    deploy(base)
    business = "ORD-" + time.strftime("%H%M%S")
    variables = {"businessId": business, "customer": {"name": random.choice(["Aoi", "Ren", "Mio", "Haru", "Sora"]), "tier": random.choice(["gold", "silver", "bronze"])},
                 "amount": round(random.uniform(100, 9000), 2), "items": ["x", "y", random.randint(1, 9)], "note": None, "priority": random.randint(1, 5)}
    status, out = c.http("POST", base + "/v2/process-instances", {"processDefinitionId": "lab-top", "variables": variables})
    if status != 200:
        c.die(f"starting the workflow failed: HTTP {status} {out}")
    key = out["processInstanceKey"]
    c.wait_until("the first job", lambda: active_jobs(base, key))
    return {"key": key, "businessId": business}


def move(version: str, key: str, element: str, direction: str) -> dict:
    """Complete the job that waits at `element`. The model reads labMove_<element> ("next" or "back") after the task."""
    base = c.engine(check_version(version))
    check_key(key)
    if direction not in ("next", "back"):
        c.die("direction must be next or back")
    inst = instance(base, key)
    task = model.task_of(MODELS, inst["processDefinitionId"], element)
    if not task:
        c.die(f"{element} is not a service task of {inst['processDefinitionId']}")
    if direction == "back" and not task["back"]:
        c.die(f"{element} is the first task of its workflow: there is nothing to go back to inside it")
    job = active_jobs(base, key).get(element)
    if not job:
        c.die(f"no job waits at {element} yet (the screen may be a moment behind); try again")
    status, out = c.http("POST", f"{base}/v2/jobs/{job['key']}/completion", {"variables": {f"labMove_{element}": direction}})
    if status not in (200, 204):
        c.die(f"completing {element}: HTTP {status} {out}")

    def moved():
        if any(j["key"] == job["key"] for j in active_jobs(base, key).values()):
            return None
        now = instance(base, key)
        waiting = [e for e in c.search(base, "/v2/element-instances/search", {"processInstanceKey": key, "state": "ACTIVE"})]
        return True if (now["state"] != "ACTIVE" or waiting) else None
    c.wait_until(f"{element} to move on", moved, seconds=40, every=1)
    return {"moved": direction, "element": element}


def copy_of(key88: str) -> str | None:
    """The 8.9 instance that was built from this 8.8 instance, found through the variable legacyProcessInstanceKey (checked here: the
    8.9 variable search ignores a value filter)."""
    base = c.engine("8.9")
    with c.quiet():
        for v in c.search(base, "/v2/variables/search", {"name": "legacyProcessInstanceKey"}):
            if v["scopeKey"] == v["processInstanceKey"] and jv(v["value"]) == key88:
                if instance(base, v["processInstanceKey"])["state"] in ("ACTIVE", "COMPLETED"):  # a finished copy is still the copy
                    return v["processInstanceKey"]
    return None


def check_changes(changes) -> dict:
    if not isinstance(changes, dict) or not changes:
        c.die("no variables to save")
    for name in changes:
        if not isinstance(name, str) or not NAME.match(name) or name.startswith(SYSTEM):
            c.die(f"variable name {name!r} is not allowed (letters, digits, underscore; not a lab-internal name)")
    if len(json.dumps(changes)) > MAX_VARIABLES_BYTES:
        c.die("variables too large for the lab")
    return changes


def put_variables(base: str, key: str, changes: dict) -> None:
    status, out = c.http("PUT", f"{base}/v2/element-instances/{key}/variables", {"variables": changes})
    if status not in (200, 204):
        c.die(f"saving variables on {key}: HTTP {status} {out}")
    c.wait_until("the saved values", lambda: all(own_variables(base, key).get(n) == v for n, v in changes.items()), seconds=40, every=1)


def set_variables(version: str, key: str, changes: dict) -> dict:
    """Save variables on the instance's own scope. On 8.8 the same values go to the 8.9 copy when it waits at the same service
    task(s); an edit on 8.9 never goes back to 8.8."""
    base = c.engine(check_version(version))
    check_key(key)
    check_changes(changes)
    put_variables(base, key, changes)
    result = {"saved": sorted(changes), "synced": False, "reason": "edit on 8.9 stays on 8.9" if version == "8.9" else "no 8.9 copy"}
    if version == "8.8":
        copy = copy_of(key)
        if copy:
            base89 = c.engine("8.9")
            with c.quiet():
                here, there = set(active_jobs(base, key)), set(active_jobs(base89, copy))
            if here and here == there:
                put_variables(base89, copy, changes)
                result.update(synced=True, reason=f"8.9 copy {copy} waits at {', '.join(sorted(there))} too", copy=copy)
            else:
                names = lambda tasks: ", ".join(sorted(tasks)) or "no service task (a call activity or a gateway)"
                result["reason"] = f"not updated: 8.8 waits at {names(here)}, the 8.9 copy {copy} waits at {names(there)}; values go to 8.9 only when both wait at the same service task"
    return result


def migrate(key: str) -> dict:
    """8.8 -> PostgreSQL -> 8.9 for the whole tree of the instance's root. The rebuild reads the snapshot only."""
    check_key(key)
    base88, base89 = c.engine("8.8"), c.engine("8.9")
    with c.quiet():
        root = root_of(base88, key)
    if copy_of(root):
        c.die(f"8.8 instance {root} already has a copy on 8.9")
    run_id = snapshot.store(base88, root)
    stored = c.pg("SELECT (SELECT count(*) FROM instance WHERE run_id=%s AND api='v2'), (SELECT count(*) FROM element_instance WHERE run_id=%s AND api='v1'), "
                  "(SELECT count(*) FROM variable WHERE run_id=%s AND api='v1');" % ((c.lit(run_id),) * 3), role="snapshot_ro").strip().split("|")
    mapping = rebuild.rebuild(base89, run_id)
    c.wait_until("the pairing variables of the copy", lambda: all(own_variables(base89, m["new"]).get("legacyProcessInstanceKey") == old for old, m in mapping.items()), seconds=40, every=1)
    return {"root": root, "copy": mapping[root]["new"], "instances": len(mapping), "run": run_id,
            "stored": {"instances": stored[0], "elements": stored[1], "variables": stored[2]}}


def cancel_workflow(version: str, key: str) -> dict:
    """Cancel the whole workflow (the root of the given instance and, with it, every child) on one engine."""
    base = c.engine(check_version(version))
    check_key(key)
    with c.quiet():
        root = root_of(base, key)
        if instance(base, root)["state"] != "ACTIVE":
            c.die(f"instance {root} is not active any more")
    status, out = c.http("POST", f"{base}/v2/process-instances/{root}/cancellation", {})
    if status not in (200, 204):
        c.die(f"cancelling {root}: HTTP {status} {out}")
    c.wait_until("the workflow to stop", lambda: instance(base, root)["state"] != "ACTIVE", seconds=40, every=1)
    return {"cancelled": root, "version": version}
