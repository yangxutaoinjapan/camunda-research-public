# Experiment 02: Recreating in-flight instances on another Camunda version

> **The question.** When Camunda 8.8 keeps its history in Elasticsearch and 8.9 keeps it in a relational
> database, can the *running* process instances of the first be recreated, element for element, on the second,
> using only the public API and a copy of what the first one knew? And exactly what does not survive?

If Camunda is new to you, read the [background in the root README](../../README.md#background-in-five-minutes)
first. This page adds two ideas.

**Start instructions.** The create-process-instance call accepts `startInstructions`: "begin before this element
instead of at the start event". It is documented as an advanced feature, mainly for testing. It re-enters an
element; it does not restore what the element had. A modification (`/process-instances/{key}/modification`) can
activate and terminate elements of a running instance. Both come with the limits of process-instance
modification, and neither checks that the result equals the original: that is the caller's job.

**A snapshot.** Camunda's own APIs are the only place the state of a running instance can be read. This experiment
reads one instance tree completely from 8.8 into a PostgreSQL database, and rebuilds from that copy alone.

## How it works: two lanes, one step at a time

On this tab Camunda 8.8 is the left lane and Camunda 8.9 the right one (stacked on a narrow screen), and nothing runs by itself.

* **8.8 lane.** *Workflow* chooses which workflows the instance list shows (top-level by default, or one child
  workflow, or all). *Instance* picks a running instance. With none selected the lane offers **Start instance**;
  with one selected it offers **Next** and **Back**.
* **8.9 lane.** With an 8.8 instance selected, **Migration** copies that instance (its whole tree) to 8.9. The
  button is inactive once a copy exists; the lane then shows the copy, with its own **Next** and **Back**. A line
  above the diagram says whether the copy has the same step and the same variables as the 8.8 instance.
  **Remove copy** cancels the copy so it can be migrated again.
* **Tasks.** Every service task is a button. A click shows its parameters (job type, retries, headers, where Back
  goes) and the variables of its instance. At a waiting task the values can be edited (JSON) and saved. An edit
  on 8.8 is also written to the 8.9 copy if the copy waits at the same task; an edit on 8.9 never goes back.
  **Next** and **Back** save pending edits first and act on the selected waiting task (otherwise the first one).
* **API calls.** The list at the bottom shows the calls your actions make, as they happen: engine calls on both
  versions and the PostgreSQL statements of the snapshot. Click a row for its request and response. The screen's
  own refreshes are not listed.

```sh
LAB_NAMESPACE=<namespace> LAB_SVC_88=<8.8 service> LAB_SVC_89=<8.9 service> LAB_PG_DEPLOY=<postgres deployment> scripts/ui.sh
# then open http://127.0.0.1:8099/
```

`scripts/ui.sh` opens one port-forward per engine and starts `lab/serve.py`. The server runs fixed operations
only (`lab/flow.py`): keys are digits, variable names are identifiers, writes need the header `X-Lab`, one write
at a time, and there is no way to send an arbitrary request to an engine. There is no default engine address
(`LAB_ENGINE_88`, `LAB_ENGINE_89`: loopback, or a host named in `LAB_ALLOW_HOSTS` inside a cluster) and no default
database command (`LAB_PG_EXEC` or `LAB_PG_HOST`).

![Auto migration: every sample with its expected and actual outcome](docs/images/auto-migration.png)

![How it works: one instance on 8.8 and its copy on 8.9](docs/images/how-it-works.png)

## Running it

Meant for a throwaway lab: neither the engines nor the page ask for a login, so keep them on loopback.

* Camunda **8.8** with Elasticsearch as secondary storage and Camunda **8.9** with a relational one (measured: 8.8.46 with
  Elasticsearch 8.19, 8.9.28 with PostgreSQL 17, one broker and one partition each). Check the licence terms of the
  versions you run.
* A PostgreSQL for the snapshot with the roles and databases of [setup/postgres-roles.sh](setup/postgres-roles.sh).
* Python 3.11 or later; no packages.

```sh
export LAB_ENGINE_88=http://127.0.0.1:8088 LAB_ENGINE_89=http://127.0.0.1:8089   # the two orchestration REST APIs
export LAB_PG_HOST=127.0.0.1:5432          # or LAB_PG_EXEC="<command that runs psql next to the database>"
python3 lab/serve.py                       # http://127.0.0.1:8099/
```

If the engines run in Kubernetes, `scripts/ui.sh` opens the port-forwards and starts the server.

## The models

Written by `scripts/gen-bpmn.py` into `bpmn/`, all service tasks, no worker (the page completes the jobs):

```
lab-top:    intake → fork ┬ [call child A] → sign-off A ┐  each branch ends in its own end event;
                          ├ [call child B] → sign-off B ┤  there is NO joining gateway (see F16)
                          └ [call child C] → sign-off C ┘
lab-child-a|b|c:  x1 → x2 → x3
```

**Back is part of the model.** After a task, an exclusive gateway reads the variable `labMove_<task>` that the page
sets when it completes the job: `back` leads to the previous task, anything else leads on. The first task of a
workflow has no way back inside it (a sequence flow cannot cross into another process). Back from a sign-off
runs the child again, as a new child instance. Because all data is in process variables, a step back keeps the
current values without copying anything.

## The migration

`lab/snapshot.py` reads the root with the given key and everything below it (v1 and v2 search APIs, waits until
Elasticsearch has caught up) into PostgreSQL as run `i<root key>`. `lab/rebuild.py` then reads **only** that
snapshot (role `snapshot_ro`) and never contacts 8.8: it creates the top-level instance with one start
instruction per waiting element, so the children start fresh and linked, and moves each child to where it waited
with one modification (activate the snapshot element with its variables, terminate the freshly started one).
Every new instance carries `legacyProcessInstanceKey`, which is how the page pairs the two engines.

## Results

The measured facts are in [docs/findings.md](docs/findings.md). The first harness (run `r3`, F1 to F13) used
other models and a command-line toolset that is gone; its results are kept as the record, with the models they
were measured on.

## Auto migration

The second tab takes every active top-level instance of 8.8, oldest first, one at a time: pre-check, snapshot, rebuild on
8.9, compare. 8.8 is only read: during a run, any call that is neither a GET nor a search and is not clearly meant for 8.9
is refused before it is sent (`scripts/check-read-only.py` shows it). The originals keep running.

Each instance ends as **identical** (same waiting elements, instance variables and element-scope variables), **different**,
**failed** (what had been created on 8.9 is cancelled), **skipped** (with the reason; nothing created) or **already
copied** (a running or finished copy exists; only a cancelled one is made again). Results are kept in `auto_result`.

### Templates

`lab/templates.json` lists one process per structure, the positions its sample instances are driven to and the expected
outcome of each; "Add sample instances" creates them, and the run shows expected against actual.
`scripts/gen-bpmn.py` writes the models. `scripts/check-copies.py` checks that the comparison notices a difference and
that the copies go on to their end.

| Template | Outcome |
| --- | --- |
| Parallel call activities, sequence, sub-process with a local variable, parallel split before the join, unassigned user task, message catch | rebuilt, identical |
| A token already at a join, timer, boundary timer, multi-instance, call activities two levels deep | skipped |

## What this does not show

Timers, boundary events, multi-instance activities, event-based gateways and event sub-processes are skipped, not
rebuilt; user tasks only unassigned. Incidents and remaining job retries are not carried over. After a run both the original
and the copy are live: the switch-over (stopping the old cluster's workers, cancelling the originals) is left to you.
Definitions are deployed to 8.9 as they are, so a timer or message start event in one would start firing there too; this
was not checked. The 8.9 side
uses the relational secondary storage; whether an 8.9 on Elasticsearch behaves the same was not measured. One
engine per version, one partition, a few dozen instances: nothing here is a statement about scale or performance.
