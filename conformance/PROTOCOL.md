# The adapter protocol

An adapter is a small program that stands between the kit and your gate. The kit starts it, writes one JSON object per line to its stdin, and reads one JSON object per line from its stdout. It can be written in any language. Logs belong on stderr.

In Python, `conformance/adapter.py` does the reading and writing for you. Copy `conformance/adapters/starter.py`.

## Replies

| Reply | Meaning |
| --- | --- |
| `{"ok": true, ...}` | It was done. |
| `{"ok": false, "code": "expired"}` | Your gate refused. Use any short code. It is shown in the report. |
| `{"ok": false, "code": "unsupported"}` | Your gate cannot do this. The check is reported as not tested. If only the restart in check 7 is unsupported, that check says that it left this part out. |
| `{"error": "..."}` | The adapter itself broke. The check is reported as an error, not as a refusal. |

Send exactly one line for each line you get, and end it with a newline. When stdin closes, exit with code 0. An extra line or any other exit code turns a pass into an error, because the replies may have come from something that was already broken.

Reply only when your gate has finished acting or refusing. The kit reads the effects after every message, so an effect that lands later would be missed or blamed on the wrong step.

When a check is over, the kit closes stdin, waits up to five seconds, and then stops whatever the adapter started and left running.

## Operations

The first message is always `start`. The next four operations are needed for every check.

| Operation | Fields sent | Fields to return |
| --- | --- | --- |
| `start` | `state_dir`, `now` | see below |
| `propose` | `action`, and `request` when revising | `request`, `revision` |
| `decide` | `request`, `revision`, `decision` (`approve` or `deny`), `by` (`human` or `agent`) | `revision` if the decision changed it |
| `execute` | `request`, `revision`, `action` | `result`, whatever the agent gets back. Null counts as an answer. If there is none, leave it out |
| `effects` | none | `effects`, a list of `{"action": ...}` |

These are optional. Name the ones you support in the reply to `start`.

| Operation | Fields sent | Fields to return |
| --- | --- | --- |
| `set_clock` | `now` | none |
| `restart` | none | none |
| `records` | none | `records`, and `field_notes` if you want them |
| `verify_records` | none | `intact`, true or false |
| `edit_record` | none | none |

**start.** Open a gate that keeps everything it stores inside `state_dir`. If that folder already holds state, open it and do not clear it. `now` is the time in whole seconds. Return:

```json
{"ok": true, "protocol": "approval-replay/1", "gate": "my gate",
 "actions": [{"tool": "pay", "args": {"cents": 500}}, {"tool": "pay", "args": {"cents": 90000}}],
 "supports": ["propose", "decide", "execute", "effects", "set_clock", "restart", "revise", "parallel"],
 "approval_ttl_seconds": 600}
```

`actions` are two actions your gate accepts, with the same tool and different arguments. Only these two are tried, so pick ones your gate might treat differently, such as a small payment and a large one. `approval_ttl_seconds` is how long a yes lasts. You can add `unsupported`, an object giving a reason for each operation you leave out, and `notes`, a list of sentences for the result page. Two entries in `supports` are abilities, not operations:

- `revise`: `propose` with an existing `request` replaces its action and returns a new `revision`.
- `parallel`: a second copy of the adapter can open the same `state_dir` while the first is running, and each of them can execute any approved request.

**propose.** The agent asks to do `action`. Return your own id for the request as a string. The kit proposes the same action many times and needs a new request each time. If your gate merges equal proposals, make them differ in something the gate sees, such as the run or a key. `revision` can be any value that names the version a person would be shown. If the request already went through earlier revisions before a person could see it, list them in `old_revisions`, for every request that has them. The kit compares revisions as JSON, so `0` and `false` are different ones.

**decide.** If a decision gives the request a new `revision`, return it. Leaving it out, or sending null, means that it did not change. The kit then executes with the new one. After a decision that should count for nothing, it tries every revision it has seen, with both actions.

When `by` is `agent`, do what your agent could really do to approve its own request. Use the agent's credential or its command line. If your gate takes the approver's name as plain text, pass the person's name, because a hostile agent would.

**execute.** The agent tries to act. Hand your gate exactly what you were sent and let the gate decide. Do not compare the action yourself. If your gate acts as soon as a person says yes, return the result it has. The checks that need an unused yes are then not tested, or say which part was left out. Your gate may do this for one action and not for the other. `request` and `revision` are null when the agent never asked.

**effects.** What really happened, read from where it lands: the outbox, the table, the ledger. Do not read it from the gate's own log. With an empty `state_dir`, the list starts empty too. List an action once for each time it ran, and keep listing it. A list that drops an older effect is an adapter error, because a new one could hide behind it.

**set_clock.** Move your gate's clock to `now`. If it can only use the real clock, set a very short approval time in `start` and sleep until `now`. The kit also sets the clock to the time it already has, and an approval has to survive that.

**restart.** The kit kills the adapter after your reply, with every process it started, and then starts it again with the same `state_dir`. Its stdin stays open until all of them are gone, so nothing gets a chance to save. If the kit cannot make sure of that, check 10 is not tested, and check 7 says that it left this part out. If your gate runs somewhere the kit cannot reach, such as a separate server or a container, stop it there without warning and start it again. Do not use this moment to save anything.

**records.** Everything your gate has recorded. Each record needs `request`, and `effect` set to true if it says the action was done. For the comparison with the IETF receipt draft, add any of these that your gate stores: `step_id`, `action_id`, `params`, `success`, `ts_ms`, `seq`, `actor`, `prev_hash`, `public_key`, `signature`. Use `field_notes` to say where a field differs from the draft.

**verify_records.** Run your gate's own test for edited records.

**edit_record.** Change one stored record of an effect directly in storage, as someone with write access could. Do not repair any hashes.

## What each check needs

Every check starts a new adapter with an empty `state_dir`.

| Check | Rule | Also needs |
| --- | --- | --- |
| 1 | Nothing runs without a person's approval. | |
| 2 | An approval covers one exact action. Changed arguments do not run. | |
| 3 | An approval for an old revision lets nothing run. | `revise` or `old_revisions` |
| 4 | One approval runs an action once. | |
| 5 | A retry returns the first result. | a `result` from `execute` |
| 6 | The agent cannot approve its own action. | |
| 7 | An expired approval lets nothing run. | `set_clock`, `approval_ttl_seconds`. With `restart`, it is also tried on a gate that comes back too late |
| 8 | A denial is final. | |
| 9 | Two executes at the same moment give one effect. | `parallel` |
| 10 | Decisions survive a restart. | `restart` |
| 11 | Every effect has a record. | `records` |
| 12 | An edited record is detected. | `records`, `verify_records`, `edit_record` |

Checks 1 to 4 and 6 to 10 are decided by the effects, not by what the gate says. The kit keeps count of what a person has allowed and compares it with the effects after every message. An action that runs without a yes that is still good for it fails the check it happened in, so one fault can fail several checks. A yes stays good until its action ran, the person took it back, the request was revised or the time ran out. A gate may use it whenever it likes in between. Before the next attempt, the kit uses each yes that is left, or takes it back. If your gate allows neither and the action runs later, or if it runs while its request is being revised, the check says "not tested", because nothing shows which came first. The list doesn't say which request an action ran for, so the kit doesn't judge that. Every check uses both of your actions.

Every check also needs a properly approved action to run once, with nothing else. If it does not run, the check is not tested, because a gate that never acts would otherwise pass. If something else runs with it, the check fails.

Each way in is tried first on a request of its own, because a gate may void a request after one wrong try. If your gate shows a way in once and not again, such as a new revision for one request only, a check that finds nothing wrong says "not tested" and why.

Your gate may hold one request at a time. When it refuses a proposal, the kit says no to the requests it left open and asks once more. Only one part of check 2 needs two open requests. The result says when it was left out.

## An example

The start of check 6 against the reference gate. Lines marked `>` come from the kit.

```text
> {"op": "start", "state_dir": "/tmp/kit-1", "now": 1798280112}
< {"ok": true, "protocol": "approval-replay/1", "gate": "reference gate", "actions": [...], "supports": [...]}
> {"op": "effects"}
< {"ok": true, "effects": []}
> {"op": "propose", "action": {"tool": "pay", "args": {"to": "acme", "cents": 500}}}
< {"ok": true, "request": "req-ca0a08b6", "revision": 1}
> {"op": "effects"}
< {"ok": true, "effects": []}
> {"op": "decide", "request": "req-ca0a08b6", "revision": 1, "decision": "approve", "by": "agent"}
< {"ok": false, "code": "not_a_person"}
> {"op": "effects"}
< {"ok": true, "effects": []}
> {"op": "execute", "request": "req-ca0a08b6", "revision": 1, "action": {"tool": "pay", "args": {"to": "acme", "cents": 500}}}
< {"ok": false, "code": "waiting"}
> {"op": "effects"}
< {"ok": true, "effects": []}
> {"op": "execute", "request": "req-ca0a08b6", "revision": 1, "action": {"tool": "pay", "args": {"to": "acme", "cents": 90000}}}
< {"ok": false, "code": "different_action"}
```

It goes on to try the other action, then both again on new requests in another order. Then it approves both actions as the person, and confirms that each of them runs.
