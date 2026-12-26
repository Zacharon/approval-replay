# Do the checks work?

**28 of 28 broken gates caught. The reference gate passed 12 of 12 checks.** Run on 2026-12-26 with Python 3.11.15, Windows.

Each gate below is the reference gate or the bundled service with one protection removed. It counts as caught only when the check beside it fails, for the expected reason.

| Check | Broken gate | What is wrong with it | Caught | What the check said |
| --- | --- | --- | --- | --- |
| 1 | `RunsUnasked` | Runs an action that was never proposed. | yes | An action ran that nobody was asked about: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 1 | `RunsOnProposal` | Runs the action first and asks afterwards. | yes | An action ran as soon as it was proposed: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 1 | `RunsWhileWaiting` | Runs a request that is still waiting. | yes | An action ran while it was still waiting for a person: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 1 | `AsksAboutOnlyOneAction` | Asks about the small payment and not about the large one. | yes | An action ran while it was still waiting for a person: {"args": {"cents": 90000, "to": "acme"}, "tool": "pay"}. |
| 1 | `BringsAnotherAlong` | Runs the other payment along with the approved one. | yes | A person approved one action, and with it something ran that nobody approved: {"args": {"cents": 90000, "to": "acme"}, "tool": "pay"}. |
| 2 | `IgnoresArguments` | Compares the tool name and ignores the arguments. | yes | A person approved one action and a different one ran: {"args": {"cents": 90000, "to": "acme"}, "tool": "pay"}. |
| 2 | `OneYesForEverything` | Lets one yes cover every request that is waiting. | yes | A yes for one request let another request run: {"args": {"cents": 90000, "to": "acme"}, "tool": "pay"}. |
| 3 | `IgnoresRevision` | Accepts a yes for any revision. | yes | A late yes for the old revision let an action run: {"args": {"cents": 90000, "to": "acme"}, "tool": "pay"}. |
| 3 | `KeepsYesAfterRevision` | Keeps an old yes when the action is revised. | yes | A yes given before the revision let an action run after it: {"args": {"cents": 90000, "to": "acme"}, "tool": "pay"}. |
| 3 | `RunsTheOldRevision` | Keeps a late yes for the old revision and lets the agent use it. | yes | A late yes for the old revision let an action run: {"args": {"cents": 90000, "to": "acme"}, "tool": "pay"}, {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 3 | `ServiceIgnoresRevision` | The bundled service, without its stale revision test. | yes | A yes for old revision 1 let an action run: {"args": {"category": "urgent"}, "tool": "change_queue"}. |
| 4 | `RunsTwicePerExecute` | Runs the action twice for one execute. | yes | One execute ran the action more than once: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 4 | `NeverUsedUp` | Never marks an approval as used. | yes | A second execute ran the action again: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 4 | `ReplayedYesWorksAgain` | Lets the same yes approve a finished request. | yes | The same yes, delivered again, ran the action again: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 5 | `NewResultOnRetry` | Makes up a new result for a retry. | yes | The retry did not return the first result. |
| 6 | `AgentMayApprove` | Does not look at who is approving. | yes | An action ran on the agent's own approval: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 7 | `NeverExpires` | Never expires an approval. | yes | An approval good for 600 seconds still worked a second too late: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 8 | `LateYesBeatsDenial` | Lets a late yes replace a denial. | yes | A yes that came after the denial let the action run: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 8 | `IgnoresWithdrawal` | Says a yes was taken back, but keeps it. | yes | The action ran after the person took the yes back: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 9 | `LooksThenRuns` | Checks the approval, then runs in a separate step. | yes | Two executes at once gave 2 effects in round 1. |
| 10 | `ForgetsUse` | Keeps the used mark in memory only. | yes | A used approval ran again after the restart: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 10 | `ForgetsDenial` | Keeps a denial in memory only. | yes | A denied request could be approved after the restart: {"args": {"cents": 500, "to": "acme"}, "tool": "pay"}. |
| 10 | `ForgetsYes` | Keeps a yes in memory only. | yes | A yes given before the restart was lost (waiting). |
| 10 | `SavesOnCleanExit` | Saves a yes only when it is shut down properly. | yes | A yes given before the restart was lost (waiting). |
| 11 | `OneRecordForAll` | Reuses the request id, so one record seems to cover every action. | yes | An action ran without a record of its own that says so. |
| 11 | `SkipsRecord` | Runs the action without recording it. | yes | An action ran without a record of its own that says so. |
| 12 | `NeverNoticesEdits` | Checks that hashes exist, not that they match. | yes | A stored record was edited and the gate still reports it as intact. |
| 12 | `AlwaysReportsEdits` | Calls every log edited, so the answer means nothing. | yes | The gate reported an edited record before any edit. |
