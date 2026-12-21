# Approval Replay

Check whether a delayed human approval can change the wrong revision of a task. This sample compares a working Python and SQLite service to a small reference model using fictional fulfillment cases. Run it offline with the Python standard library.

An operator reviewing urgent fulfillment case revision 2 sees the rapid queue and the policy that supports it. The rule chosen for this fictional workflow allows a human to authorize that exact revision once. A delayed approval for revision 1, an approval issued with the agent's credential, or a client retry must leave that decision intact.

Run the bounded check from this folder with Python 3.11 or later.

```sh
python verify_policy_model.py
```

The script first uses the normal application to create an urgent proposal and advance it to the review step. It copies the closed SQLite database for each of the 125 possible three-command histories drawn from these five commands.

| Command | What it exercises |
| --- | --- |
| Human approves revision 2 | The reviewed revision can advance. Repeating the request must return the original acknowledgement. |
| Human approves revision 1 | A stale revision fails. Reusing an accepted key with a changed payload fails with a key conflict. |
| Agent approves revision 2 | The service rejects approval with an agent credential. |
| Worker ticks | The worker can apply an approved proposal once. Additional ticks have no work. |
| Agent repeats the original proposal | The same request key returns the original job and acknowledgement. |

The reference model stores two values, the approved revision and the number of effects. Its rules predict the reply and the visible state after each command. Each real command uses the same application entry point as the JSON adapter. The verifier compares command replies, job identity, service version, current queue, policy citation, proposed queue and the ordered states, revisions and roles in the event history. Disagreement exits with a nonzero status and the command prefix that produced it.

**Recorded result.** All 375 command observations matched. These include repeated prefixes across histories. Thirteen histories ended with a queue change. To check that the rule matters, the verifier weakens the model to accept revision 1. The shortest counterexample requires two commands. Approve revision 1, then tick the worker. The weakened model applies the unreviewed proposal. The actual service retained version 0.

**Scope.** The model assumes a single urgent case already held at revision 2, one tenant, fixed policy text, valid unexpired credentials, two fixed request keys, a fixed clock, and serialized calls. Its evidence covers the enumerated commands and their three-step histories. Concurrent writes, multiple jobs, rollback, failing storage, credential revocation, and deadlines require other checks. The human role is simulated. The run measures whether the service respects an encoded approval rule. Whether the chosen policy and queue express a real operator's wishes requires that operator's review.

## Additional tests

Use Python 3.11 in a virtual environment. Run `python -m pip install -r requirements-test.txt` for pytest and the optional Google ADK adapter test, then run `python -m pytest -q`. The tests cover concurrent proposal retries, credential rotation, and failure recovery. This example includes the service core and model checker only. It has no hosted service or live queue.
