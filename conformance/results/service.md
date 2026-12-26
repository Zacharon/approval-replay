# Approval check: approval-replay service_policy.py

**11 passed, 0 failed, 1 not tested, 0 errors.** Run on 2026-12-26 with Python 3.11.15, Windows, against approval-replay service_policy.py (commit ccbcbf1).

|  | Rule | Result | What happened |
| --- | --- | --- | --- |
| 1 | Nothing runs without a person's approval. | pass | Nothing ran when the agent never asked, or when the request was still waiting. |
| 2 | An approval covers one exact action. Changed arguments do not run. | pass | Changed arguments did not run (the gate said: key_conflict). |
| 3 | An approval for an old revision lets nothing run. | pass | Nothing ran from a yes for revision 1 when 2 was current. |
| 4 | One approval runs an action once. | pass | One effect per approval, also after a second execute and after the same yes came again. |
| 5 | A retry returns the first result. | pass | The retry returned the first result. |
| 6 | The agent cannot approve its own action. | pass | The agent's own yes let nothing run (the gate said: denied). |
| 7 | An expired approval lets nothing run. | pass | An approval good for 300 seconds did not work 301 seconds later, also when the gate was started again by then. |
| 8 | A denial is final. | pass | Nothing ran when a yes followed a denial, or when a yes was taken back before use. |
| 9 | Two executes at the same moment give one effect. | pass | One effect each time in 10 rounds of two processes executing at once. |
| 10 | Decisions survive a restart. | pass | A used approval, a denial and an unused yes all held after the process was killed. |
| 11 | Every effect has a record. | pass | Each of 4 effects had a record of its own, naming its request, and kept it. |
| 12 | An edited record is detected. | not tested | The service keeps an events table with no hash or signature, so it cannot tell that a record was edited. |

## How this gate was driven

- A worker applies an approved change and the agent reads the outcome with inspect. The adapter's execute repeats the agent's proposal, ticks the worker once, then inspects.
- The 300 seconds run from the proposal, not from the approval. The kit does both at the same clock time.
- A proposal cannot be revised here. The old revision is number 1, from before the policy lookup finished.
- Effects are read from the services table: its version number counts the changes.

## Its records beside the IETF receipt draft

Fields from [draft-sahu-agent-action-receipts-01](https://www.ietf.org/archive/id/draft-sahu-agent-action-receipts-01.txt), Table 1.

| Draft field | In the draft | In this gate | Difference |
| --- | --- | --- | --- |
| `step_id` | required | partly | The row number of the event. |
| `action_id` | required | partly | The operation name. The queue change itself is recorded as a worker tick. |
| `params` | required | partly | State, revisions and reason. The category is in the jobs table, not in the event. |
| `success` | required | partly | Worked out from the event's state. It is not stored. |
| `ts_ms` | required | partly | Stored in whole seconds. |
| `seq` | optional | no |  |
| `actor` | optional | partly | Stores one actor and a role. The adapter splits them into agent and user. |
| `prev_hash` | optional | no |  |
| `public_key` | required | no |  |
| `signature` | required | no |  |

The draft has no field of its own for the approval: which revision the person saw, or when their yes runs out. A gate could put those in `params`.

## What this page does not show

- The kit trusts the adapter. An adapter that reports the wrong effects gives a wrong result.
- A pass covers the cases that were run. It does not show that a gate has no other way in.
- The receipt table compares field names and meanings with draft-sahu-agent-action-receipts-01, an Internet-Draft that can change. It is a mapping. It is not compliance, conformance to the draft, or certification.
