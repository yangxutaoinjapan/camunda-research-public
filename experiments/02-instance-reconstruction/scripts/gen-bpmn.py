#!/usr/bin/env python3
"""Write the four lab models into bpmn/ (run from anywhere: python3 scripts/gen-bpmn.py).

The models are small on purpose and built for stepping and for going back:

  * lab-child-a|b|c : three service tasks in a line (x1, x2, x3). After x2 and x3 an exclusive gateway reads the variable
    `labMove_<task>` that the page sets when it completes the job: "back" leads to the previous task, anything else
    (the page sends "next") leads on. x1 has no way back inside its own process.
  * lab-top         : intake, then a parallel split into three branches that each end in their own end event. There is
    NO joining gateway: a parallel join keeps the arrived tokens inside the engine, which a reconstruction from a
    snapshot cannot restore (the earlier models stalled exactly there). Each branch is call activity callX (a real child
    instance, parent link kept) followed by service task signX; going back from signX runs the child again.

Every service task carries a job type, a retry count and two task headers; the page shows them as the task's parameters.
All data lives in process variables, so a step back brings the current values along without any copying.
"""
import os

HEAD = ('<?xml version="1.0" encoding="UTF-8"?>\n'
        '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" xmlns:zeebe="http://camunda.org/schema/zeebe/1.0" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" id="defs_{pid}" targetNamespace="http://example.org/lab">\n'
        '<bpmn:process id="{pid}" name="{name}" isExecutable="true">\n')
TAIL = '\n</bpmn:process>\n</bpmn:definitions>\n'
TEAMS = {"a": "intake desk", "b": "risk desk", "c": "payments desk", "t": "front office"}


def task(tid, name, jtype, team, sla):
    return (f'<bpmn:serviceTask id="{tid}" name="{name}"><bpmn:extensionElements><zeebe:taskDefinition type="{jtype}" retries="3"/>'
            f'<zeebe:taskHeaders><zeebe:header key="owner" value="{team}"/><zeebe:header key="sla" value="{sla}"/></zeebe:taskHeaders>'
            f'</bpmn:extensionElements></bpmn:serviceTask>')


def flow(src, dst, cond=None):
    fid = f"f_{src}_{dst}"
    if cond is None:
        return f'<bpmn:sequenceFlow id="{fid}" sourceRef="{src}" targetRef="{dst}"/>'
    return (f'<bpmn:sequenceFlow id="{fid}" sourceRef="{src}" targetRef="{dst}"><bpmn:conditionExpression xsi:type="bpmn:tFormalExpression">'
            f'={cond} = &quot;back&quot;</bpmn:conditionExpression></bpmn:sequenceFlow>')


def gateway(gid, forward, back_target, source):
    """Exclusive gateway after `source`: back when labMove_<source> = "back", otherwise forward (the default flow)."""
    return (f'<bpmn:exclusiveGateway id="{gid}" default="f_{gid}_{forward}"/>', [
        flow(source, gid), flow(gid, back_target, f"labMove_{source}"), f'<bpmn:sequenceFlow id="f_{gid}_{forward}" sourceRef="{gid}" targetRef="{forward}"/>'])


def child(x):
    pid, t = f"lab-child-{x}", [f"{x}1", f"{x}2", f"{x}3"]
    nodes = [f'<bpmn:startEvent id="{x}_start"/>'] + [task(t[i], f"{x.upper()} step {i + 1}", f"lab.{x}.{i + 1}", TEAMS[x], ["30 min", "2 h", "1 day"][i]) for i in range(3)]
    flows = [flow(f"{x}_start", t[0]), flow(t[0], t[1])]
    g2, f2 = gateway(f"g{x}2", t[2], t[0], t[1])
    g3, f3 = gateway(f"g{x}3", f"{x}_end", t[1], t[2])
    nodes += [g2, g3, f'<bpmn:endEvent id="{x}_end"/>']
    return pid, f"Lab child {x.upper()}", "\n".join(nodes + flows + f2 + f3)


def top():
    nodes = ['<bpmn:startEvent id="t_start"/>', task("intake", "Intake", "lab.t.intake", TEAMS["t"], "15 min"), '<bpmn:parallelGateway id="fork"/>']
    flows = [flow("t_start", "intake"), flow("intake", "fork")]
    for x in "abc":
        X = x.upper()
        nodes += [f'<bpmn:callActivity id="call{X}" name="Run child {X}"><bpmn:extensionElements><zeebe:calledElement processId="lab-child-{x}" '
                  f'propagateAllChildVariables="true" propagateAllParentVariables="true"/></bpmn:extensionElements></bpmn:callActivity>',
                  task(f"sign{X}", f"Sign-off {X}", f"lab.t.sign{x}", TEAMS["t"], "1 day")]
        g, gf = gateway(f"gs{X}", f"end{X}", f"call{X}", f"sign{X}")
        nodes += [g, f'<bpmn:endEvent id="end{X}"/>']
        flows += [flow("fork", f"call{X}"), flow(f"call{X}", f"sign{X}")] + gf
    return "lab-top", "Lab top-level workflow", "\n".join(nodes + flows)


# ---------- templates for auto migration: one small process per structure; lab/templates.json lists the expected outcome ----------
def plain(src, dst):
    return f'<bpmn:sequenceFlow id="f_{src}_{dst}" sourceRef="{src}" targetRef="{dst}"/>'


def line(*ids):
    return [plain(a, b) for a, b in zip(ids, ids[1:])]


def job(tid, name):
    return task(tid, name, f"lab.tpl.{tid}", "template desk", "1 day")


def begin(sid="start"):
    return f'<bpmn:startEvent id="{sid}"/>'


def end(eid="end"):
    return f'<bpmn:endEvent id="{eid}"/>'


def call(cid, process):
    return (f'<bpmn:callActivity id="{cid}" name="Call {process}"><bpmn:extensionElements><zeebe:calledElement processId="{process}" '
            'propagateAllChildVariables="true" propagateAllParentVariables="true"/></bpmn:extensionElements></bpmn:callActivity>')


def timer(tid):
    return f'<bpmn:timerEventDefinition id="{tid}"><bpmn:timeDuration xsi:type="bpmn:tFormalExpression">P30D</bpmn:timeDuration></bpmn:timerEventDefinition>'


def templates():
    """(definitions-level XML before the process, process id, name, elements and flows)"""
    yield "", "tpl-sequence", "Sequence", [begin(), job("s1", "Receive"), job("s2", "Check"), job("s3", "Archive"), end()] + line("start", "s1", "s2", "s3", "end")

    booking = "".join(['<bpmn:subProcess id="booking" name="Booking"><bpmn:extensionElements><zeebe:ioMapping>'
                       '<zeebe:input source="=&quot;slot-open&quot;" target="slot"/></zeebe:ioMapping></bpmn:extensionElements>',
                       begin("in_start"), job("q1", "Reserve"), job("q2", "Confirm"), end("in_end")] + line("in_start", "q1", "q2", "in_end") + ["</bpmn:subProcess>"])
    yield "", "tpl-subprocess", "Sub-process with a local variable", [begin(), job("prepare", "Prepare"), booking, job("close", "Close"), end()] + line("start", "prepare", "booking", "close", "end")

    yield "", "tpl-join", "Parallel split and join", ([begin(), '<bpmn:parallelGateway id="split"/>', job("left", "Left branch"), job("right", "Right branch"),
        '<bpmn:parallelGateway id="join"/>', job("after", "After the join"), end()] + line("start", "split") + line("split", "left", "join")
        + line("split", "right", "join") + line("join", "after", "end"))

    yield "", "tpl-user-task", "User task", [begin(), job("draft", "Draft"),
        '<bpmn:userTask id="approve" name="Approve"><bpmn:extensionElements><zeebe:userTask/></bpmn:extensionElements></bpmn:userTask>',
        job("file", "File"), end()] + line("start", "draft", "approve", "file", "end")

    yield ('<bpmn:message id="msg_paid" name="lab.paid"><bpmn:extensionElements><zeebe:subscription correlationKey="=businessId"/>'
           '</bpmn:extensionElements></bpmn:message>'), "tpl-message", "Waits for a message", [begin(), job("invoice", "Invoice"),
        '<bpmn:intermediateCatchEvent id="await_payment" name="Await payment"><bpmn:messageEventDefinition id="med" messageRef="msg_paid"/></bpmn:intermediateCatchEvent>',
        job("ship", "Ship"), end()] + line("start", "invoice", "await_payment", "ship", "end")

    yield "", "tpl-timer", "Waits at a timer", [begin(), f'<bpmn:intermediateCatchEvent id="cooling_off" name="Cooling off">{timer("t_cool")}</bpmn:intermediateCatchEvent>',
        job("resume", "Resume"), end()] + line("start", "cooling_off", "resume", "end")

    yield "", "tpl-boundary-timer", "Task with a boundary timer", ([begin(), job("work", "Work"),
        f'<bpmn:boundaryEvent id="overdue" name="Overdue" attachedToRef="work">{timer("t_over")}</bpmn:boundaryEvent>',
        job("chase", "Chase"), end(), end("end_late")] + line("start", "work", "end") + line("overdue", "chase", "end_late"))

    yield "", "tpl-multi-instance", "Multi-instance task", [begin(),
        '<bpmn:serviceTask id="each" name="Each item"><bpmn:extensionElements><zeebe:taskDefinition type="lab.tpl.each" retries="3"/></bpmn:extensionElements>'
        '<bpmn:multiInstanceLoopCharacteristics><bpmn:extensionElements><zeebe:loopCharacteristics inputCollection="=[1,2,3]" inputElement="item"/>'
        '</bpmn:extensionElements></bpmn:multiInstanceLoopCharacteristics></bpmn:serviceTask>', end()] + line("start", "each", "end")

    yield "", "tpl-nested", "Call activity two levels deep", [begin(), call("outer", "tpl-nested-mid"), end()] + line("start", "outer", "end")
    yield "", "tpl-nested-mid", "Middle level", [begin(), call("inner", "tpl-nested-leaf"), end()] + line("start", "inner", "end")
    yield "", "tpl-nested-leaf", "Leaf level", [begin(), job("leaf", "Leaf work"), end()] + line("start", "leaf", "end")


def main():
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bpmn")
    for pid, name, body in [top()] + [child(x) for x in "abc"]:
        with open(os.path.join(out, f"{pid}.bpmn"), "w", encoding="utf-8") as fh:
            fh.write(HEAD.format(pid=pid, name=name) + body + TAIL)
        print("wrote", pid)
    for before, pid, name, body in templates():
        head = HEAD.format(pid=pid, name=name).replace("<bpmn:process ", before + "<bpmn:process ", 1)
        with open(os.path.join(out, f"{pid}.bpmn"), "w", encoding="utf-8") as fh:
            fh.write(head + "\n".join(body) + TAIL)
        print("wrote", pid)


if __name__ == "__main__":
    main()
