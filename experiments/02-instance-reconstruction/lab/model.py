"""The four lab models as data for the page: tasks with their job parameters, call activities, and the way back of each task.

Read from bpmn/*.bpmn (written by scripts/gen-bpmn.py), so the page and the engines can never disagree about the structure.
"""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NS = {"b": "http://www.omg.org/spec/BPMN/20100524/MODEL", "z": "http://camunda.org/schema/zeebe/1.0"}
Z = "{http://camunda.org/schema/zeebe/1.0}"


def load() -> dict:
    out = {}
    folder = os.path.join(ROOT, "bpmn")
    for name in sorted(os.listdir(folder)):
        proc = ET.parse(os.path.join(folder, name)).getroot().find("b:process", NS)
        flows = [(f.get("sourceRef"), f.get("targetRef"), f.find("b:conditionExpression", NS) is not None) for f in proc.findall("b:sequenceFlow", NS)]
        gateways = {g.get("id") for g in proc.findall("b:exclusiveGateway", NS)}
        nxt = {}
        for src, dst, conditional in flows:
            nxt.setdefault(src, []).append((dst, conditional))

        def after(node):  # the node that follows `node`, looking through its back gateway
            for dst, _ in nxt.get(node, []):
                if dst in gateways:
                    return after(dst)
                return dst
            return None

        def back_of(task):
            for dst, _ in nxt.get(task, []):
                if dst in gateways:
                    return next((d for d, conditional in nxt.get(dst, []) if conditional), None)
            return None

        tasks, calls, nodes = [], [], []

        def listing(container, depth):  # the elements a token can wait at, in document order, sub-processes opened
            for el in container:
                tag = el.tag.split("}")[1]
                if tag in ("serviceTask", "userTask", "callActivity", "subProcess", "intermediateCatchEvent", "boundaryEvent", "parallelGateway"):
                    nodes.append({"id": el.get("id"), "name": el.get("name") or el.get("id"), "type": tag, "depth": depth})
                if tag == "subProcess":
                    listing(el, depth + 1)
        listing(proc, 0)
        for el in proc:
            tag = el.tag.split("}")[1]
            if tag == "serviceTask":
                td = el.find("b:extensionElements/z:taskDefinition", NS)
                headers = {h.get("key"): h.get("value") for h in el.findall("b:extensionElements/z:taskHeaders/z:header", NS)}
                tasks.append({"id": el.get("id"), "name": el.get("name"), "jobType": td.get("type"), "retries": td.get("retries"),
                              "headers": headers, "back": back_of(el.get("id"))})
            elif tag == "callActivity":
                called = el.find("b:extensionElements/z:calledElement", NS).get("processId")
                calls.append({"id": el.get("id"), "name": el.get("name"), "child": called, "after": after(el.get("id"))})
        out[proc.get("id")] = {"id": proc.get("id"), "name": proc.get("name"), "tasks": tasks, "calls": calls, "nodes": nodes}
    return out


def task_of(models: dict, process_id: str, element_id: str) -> dict | None:
    return next((t for t in models.get(process_id, {}).get("tasks", []) if t["id"] == element_id), None)
