# Findings: experiment 02

F1 to F13 are from run `r3`, the first harness: four top-level instances, a parallel split **with** a join, a sub-process and
command-line scripts (`load`, `compare`, `proceed`, `clean`) that no longer exist. They are kept as the record of what was measured
then, on those models. F14 onwards were measured with the current page and models (2026-11-16).

Run `r3`, one lab session, Camunda 8.8.46 (Elasticsearch) as the source and 8.9.28 (relational secondary storage)
as the target. Everything below was read from the engines or the snapshot database; each line says how.

## Measured

| # | Finding | How it was read |
| --- | --- | --- |
| F1 | A job that is not activated can be completed by its key (`POST /v2/jobs/{key}/completion` answers 204). The loader needs no worker. | 8.8, loader |
| F2 | The 8.8 Operate v1 search API and the v2 search API return the same counts for the same run: instances 16/16, flow-node vs element instances 73/73, variables 194/194. | `snapshot.py` read-back |
| F3 | Elasticsearch trails the engine; the snapshot reads again until two consecutive reads are identical. | `snapshot.py` |
| F4 | Variables of a scope that has already ended (a finished sub-process, a finished task) are still returned by the 8.8 variable search, with the scope element in state `COMPLETED`. A snapshot that restores every local variable would restore state that no longer exists. Only scopes whose element is `ACTIVE` are live. | snapshot, run `r1` rebuild error |
| F5 | **Strategy A:** 15 of 15 active instances recreated with no unexpected difference (comparison output of that run, not published). Parent links kept; sub-process-local variable restored through `variableInstructions[].scopeId`; task-local variable rebuilt by the task's own input mapping. | `compare.py` |
| F6 | **Strategy B:** 11 parent links lost, 11 duplicate children below the recreated tops, sub-process-local variable absent on the recreated child. | `compare.py` |
| F7 | Job retries are not carried over: c3 was `FAILED` with 0 retries and an open incident on 8.8; on 8.9 it is `CREATED` with 7 (the model's value) and there is no incident. | `compare.py` |
| F8 | Re-entering a call activity copies the parent's variables **as the parent is when re-entered**, not as they were when the child first started. Instance 4: on 8.8 children B and C started before child A finished and never had A's eight result variables; on 8.9 they have them. The differences are inherited, not wrong, but they are differences. | `compare.py` |
| F9 | A top-level instance whose token had already reached the joining parallel gateway cannot be recreated as "waiting at the join": instance 4 is recreated with its two outstanding branches and, after they finish, stays `ACTIVE` with no active element. Same under A and B. | `proceed.py` |
| F10 | Instances 1 to 3 continue to `COMPLETED` on 8.9 under A. Under B the top-level instances also complete (through the duplicate children) while all 11 separately recreated children stay `ACTIVE` with nobody waiting for them: the same business transaction would run twice. | `proceed.py` |
| F11 | **On 8.9.28 with relational secondary storage, tags given together with `startInstructions` are echoed in the create response but are not stored**: reading the instance back (GET and search) returns an empty tag list, and so does the tag filter. The same tags on a create without `startInstructions` are stored and found. So a legacy key passed as a tag is lost on this path; a process variable is the carrier that survives. | create, GET, search; three shapes tried |
| F12 | The 8.9 process-instance search carries a `businessId` field and the create request accepts one; the 8.8 one does not. | 8.9 create/read |
| F13 | On 8.9.28 the variable search filtered by name and value returns every variable of that name: the value is not filtered (not tried on 8.8). | rebuild reset, compare |
| F14 | `PUT /v2/element-instances/{processInstanceKey}/variables` with `{"variables": {...}}` sets variables on the process-instance scope: 204 on 8.8.46 and 8.9.28, read back by the variable search (8.8 after the Elasticsearch lag). | page, both engines |
| F15 | A back step modelled as an exclusive gateway on `labMove_<task>` works on both versions; process variables (including ones edited in between) are still there at the earlier task. Going back from the task after a call activity into the call activity starts a **new** child instance; the earlier one stays `COMPLETED`. | page, both engines |
| F16 | With three parallel branches that each end in their own end event (no joining gateway), a top-level instance whose branches are at different points, including one whose child already finished, is rebuilt from the snapshot with no lost state. The join of the earlier models (F9) is what could not be rebuilt. | migration of instances at mixed positions |
| F17 | Right after a rebuild, a child's `legacyProcessInstanceKey` can still read as the parent's value on 8.9 (the copy made when the child started) for a short time before the modification's value shows: the relational exporter is not instantaneous. The page waits until every pair reads correctly. | migration, variable search |
| F18 | The rebuild leaves a `TERMINATED` element instance behind: the freshly started first element of each child. A visit count has to ignore terminated instances or a rebuilt child looks as if it had been stepped back. | element instance search on 8.9 |

| F19 | **Auto migration, first run (2026-11-29, 8.8.46 to 8.9.28):** seven active top-level instances, one at a time, 45.8 s in all. Six `lab-top` instances at different steps (1 or 4 instances each) came out identical (waiting tasks and instance variables), 5.9 to 8.3 s each; one process waiting at a timer was skipped with that reason and nothing was created for it. Of the calls still listed after the run, 462 went to 8.8 and all were reads. | auto run, `/api/calls` |

| F20 | **Templates (2026-11-29):** one process per structure with a stated expectation (`lab/templates.json`). Of 15 positions, 10 were rebuilt and came out identical (parallel call activities at three positions, a sequence at two, a sub-process with a local variable at two, a parallel split before its join, an unassigned user task, a message catch) and 5 were skipped with their reason (a token already at a join, a timer, a boundary timer, a multi-instance task, call activities two levels deep). 15 of 15 matched the expectation; 67.5 s for the run, 5.8 to 8.0 s per rebuilt instance. | auto run |
| F21 | A local variable of a sub-process that was changed at run time is not restored by the start instructions (the input mapping computes it again). It is set afterwards on the new element instance with `PUT /v2/element-instances/{key}/variables` and `local: true`; the copy then read the changed value. | `check-copies.py` |
| F22 | The comparison was checked against false "identical": a changed instance variable on one copy and a changed sub-process local variable on another were both reported. The copies of the message, user task, parallel join and sub-process templates then ran to their end on 8.9 (the message published to 8.9 found its new subscription). | `check-copies.py` |
| F23 | A copy that has finished on 8.9 must still count as the copy. Counting only running ones, a second run would have created the same business case again; corrected, and a second run after some copies had finished created nothing. | second auto run |

## Assumed or not tested

* F11 was observed on one version with one storage type. Whether it is the relational exporter or the
  start-instruction path that drops the tags was not separated (an 8.9 on Elasticsearch was not run).
* Timers, boundary events, multi-instance activities and event-based gateways are skipped, not rebuilt. User tasks
  were measured only unassigned (an assigned one is skipped; forms, due dates and candidate groups were not looked at).
  Message catch was measured with no message already buffered. Event sub-processes are skipped without having been
  tried.
* Element instance keys, start dates and the history of completed elements differ by construction and are not
  compared.
* One partition, one broker, tens of instances. Nothing here speaks to throughput or to a multi-partition cluster.

## Method notes

A run id used twice made the snapshot take the cancelled top-level instances of the first load as well (they keep their
`run:` tag); the rebuild then created those from the start event and waited for children that never came. Found
through the page, fixed: the snapshot takes only ACTIVE roots, and the rebuild refuses a root with no active element.

In the first harness (run `r3`) the comparison separated EXPECTED from UNEXPECTED differences in code (`compare.py`); an unexpected one made
the exit status 1. Two defects of the comparison itself were found and fixed during the run (F13 broke the
duplicate count and the reset on the 8.9 side; the local-scope rule had to follow F4). Both strategies were driven to the end on 8.9
(`proceed.py`), which consumed them. Both tools are gone.
