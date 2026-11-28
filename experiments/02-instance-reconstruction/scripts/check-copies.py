#!/usr/bin/env python3
"""Two checks on the result of an auto migration run (LAB_* variables set). Writes go to 8.9 only.

  1. Does the comparison notice a difference? On one copy an instance variable, on another a sub-process local variable is
     changed; the comparison must then report it (the value is put back afterwards).
  2. Do the copies go on? The copies of the message, user task, join and sub-process templates are driven to their end on
     8.9: the message is published, the user task completed, the jobs completed.

Exit 0 when everything holds. The copies of these templates are used up by check 2.
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lab"))
import auto  # noqa: E402
import flow  # noqa: E402
import labcommon as c  # noqa: E402

base88, base89 = c.engine("8.8"), c.engine("8.9")
failed = []


def say(ok: bool, text: str) -> None:
    print(("ok   " if ok else "FAIL ") + text)
    if not ok:
        failed.append(text)


def pairs() -> dict:
    """(template, position) -> (8.8 key, 8.9 key) for the samples that have a copy."""
    out, have = {}, auto.copies()
    for old, new in have.items():
        status, _ = c.http("GET", f"{base88}/v2/process-instances/{old}")
        if status == 200:
            own = flow.own_variables(base88, old)
            if own.get("labTemplate"):
                out[(own["labTemplate"], own.get("labPosition"))] = (old, new)
    return out


def mapping_of(old: str, new: str) -> dict:
    out = {old: {"new": new}}
    for child in c.search(base89, "/v2/process-instances/search", {"parentProcessInstanceKey": new, "state": "ACTIVE"}):
        legacy = str(flow.own_variables(base89, child["processInstanceKey"]).get("legacyProcessInstanceKey"))
        out[legacy] = {"new": child["processInstanceKey"]}
    return out


def noticed(label: str, old: str, new: str, target: str, name: str, local: bool) -> None:
    before = (flow.node(base89, flow.instance(base89, new))["locals" if local else "vars"])
    value = next((v for values in before.values() for k, v in values.items() if k == name), None) if local else before.get(name)

    def put(v):
        status, out = c.http("PUT", f"{base89}/v2/element-instances/{target}/variables", {"variables": {name: v}, "local": local})
        if status not in (200, 204):
            c.die(f"setting {name}: HTTP {status} {out}")
    put("changed-by-check")
    try:
        c.wait_until(f"{label}: the comparison to report the change", lambda: auto.compare(base88, base89, old, mapping_of(old, new))[0], seconds=40, every=2)
        say(True, f"{label}: the comparison reports {auto.compare(base88, base89, old, mapping_of(old, new))[0][0]!r}")
    except c.LabError:
        say(False, f"{label}: the change was not noticed")
    put(value)


def active(key: str) -> list:
    return sorted(e["elementId"] for e in c.search(base89, "/v2/element-instances/search", {"processInstanceKey": key, "state": "ACTIVE"}) if e["type"] != "PROCESS")


def complete_job(key: str, element: str) -> None:
    job = c.wait_until(f"the job at {element}", lambda: flow.active_jobs(base89, key).get(element), seconds=60, every=1)
    c.http("POST", f"{base89}/v2/jobs/{job['key']}/completion", {"variables": {}})


def ends(label: str, key: str) -> None:
    try:
        c.wait_until(f"{label} to end", lambda: flow.instance(base89, key)["state"] == "COMPLETED", seconds=60, every=2)
        say(True, f"{label}: the copy ran to its end")
    except c.LabError:
        say(False, f"{label}: the copy did not end, it waits at {active(key)}")


def main() -> int:
    found = pairs()

    old, new = found[("sequence", "first")]
    noticed("instance variable", old, new, new, "amount", False)
    old, new = found[("subprocess", "inside")]
    scope = next(e["elementInstanceKey"] for e in c.search(base89, "/v2/element-instances/search", {"processInstanceKey": new, "state": "ACTIVE"}) if e["elementId"] == "booking")
    noticed("sub-process local variable", old, new, scope, "slot", True)

    old, new = found[("message", "waiting-message")]
    business = flow.own_variables(base89, new)["businessId"]
    status, out = c.http("POST", base89 + "/v2/messages/publication", {"name": "lab.paid", "correlationKey": business, "timeToLive": 60000})
    say(status == 200, f"message: published to 8.9 (HTTP {status})")
    complete_job(new, "ship")
    ends("message", new)

    old, new = found[("user-task", "waiting-approval")]
    tasks = c.wait_until("the user task", lambda: c.search(base89, "/v2/user-tasks/search", {"processInstanceKey": new, "state": "CREATED"}), seconds=60, every=1)
    status, out = c.http("POST", f"{base89}/v2/user-tasks/{tasks[0]['userTaskKey']}/completion", {})
    say(status in (200, 204), f"user task: completed on 8.9 (HTTP {status})")
    complete_job(new, "file")
    ends("user task", new)

    old, new = found[("join", "both-open")]
    complete_job(new, "left")
    complete_job(new, "right")
    complete_job(new, "after")
    ends("parallel join", new)

    old, new = found[("subprocess", "local-changed")]
    slot = flow.node(base89, flow.instance(base89, new))["locals"].get("booking", {}).get("slot")
    say(slot == "slot-7", f"sub-process: the copy's local variable reads {slot!r} (changed on 8.8 to 'slot-7')")
    for element in active(new):
        if element.startswith("q"):
            complete_job(new, element)
    time.sleep(1)
    if "q2" in active(new) or flow.active_jobs(base89, new).get("q2"):
        complete_job(new, "q2")
    complete_job(new, "close")
    ends("sub-process", new)

    print(f"\n{len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
