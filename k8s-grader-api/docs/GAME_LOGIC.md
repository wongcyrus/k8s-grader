# Game Logic Guide

## Overview

Game mode now uses a **WebSocket-only durable flow**. The RPG client sends `talk` actions over the game WebSocket API, while the exercise portal sends `status`, `reset`, and `skip` actions over the same channel. The backend queues a durable Lambda invocation, and the durable worker pushes live task updates back to the same browser connection.

This is different from the older REST-style game flow:

- the client must know the game WebSocket URL, either from the exercise portal's saved same-origin state or from a direct `wsUrl` page parameter
- task progression is streamed over WebSocket
- game mode uses the same saved Kubernetes account data as exam mode
- RPG mode does **not** abandon a task after repeated failures

## Current End-to-End Flow

1. The student opens the **exercise portal** (`index.html`), saves their API key and Kubernetes login, and launches the RPG page on the same origin.
2. The RPG page loads `game` from the page URL or shared exercise-portal state, and reads `apiKey` plus `wsUrl` from same-origin localStorage when they are not present in the URL.
3. `NpcK8sPluginCommand.js` opens the game WebSocket and sends `subscribe`.
4. When the player talks to an NPC, the plugin sends:

   ```json
   {
     "action": "talk",
     "apiKey": "...",
     "game": "game01",
     "npc": "Stella"
   }
   ```

5. `game-ws-handler/app.py` validates the request and queues the durable game command Lambda.
6. `game-command-handler/app.py` starts or resumes the current task, runs task phases, handles portal-side `status` / `reset` / `skip` commands, and pushes `game_status` updates back over WebSocket.
7. The RPG plugin shows player-facing text from the backend and opens reports in a popup when available.

## Durable Game Rules

The durable game worker follows these rules:

- **Task-first talk flow**: talking to an NPC runs or resumes the assigned task flow instead of falling back to flavor chat.
- **Shared account source**: game mode reads the player's Kubernetes credentials from the same `AccountTable` used by exam mode.
- **Answer phase is skipped**: if a task reaches `answer`, the worker marks it passed with 0 points and advances to the next real grading phase.
- **Challenge before check**: if saved state lands on `check` before `challenge` has passed, the worker rewinds back to `challenge`.
- **Attempt limits**: game mode does not automatically abandon a task when a
  phase reaches `max_attempts`. For sources that count attempts, subsequent
  execution is blocked by the state machine until the task is reset or skipped.
  The `doom` and `hkzero` interactive sources do not count attempts.
- **Durable multi-phase progression**: one `talk` can advance through multiple phases until the player hits a failing phase or completes the task.
- **Portal-side reset**: the exercise portal can reset the current in-progress task over the same WebSocket channel used for status checks. Reset clears the live task state and current NPC assignment, but preserves saved attempt history.
- **Doom Client Integration (`DOOM_TASK_SOURCE`)**:
  - Uses `npc = "doom"` to bypass RPG NPC background checks and NPC access validation.
  - Bypasses attempt counting and the attempt limit (`_counts_attempts`).
  - Renders Jinja2 session variables (e.g. `{{ namespace }}`) in `_build_game_status_payload` for `NOT_STARTED` tasks so task instructions display filled parameters before execution starts.

## Exercise Task State and Progression

The persisted task statuses are `NOT_STARTED`, `IN_PROGRESS`, `COMPLETED`, and
`ABANDONED`; `FAILED` is a phase or response status, not a task status.
`NOT_STARTED` can also describe a catalog task that has no saved state yet.

```mermaid
stateDiagram-v2
    [*] --> NotStarted
    NotStarted --> InProgress: start
    InProgress --> Completed: required non-auto phases passed
    InProgress --> Abandoned: abandon
    Abandoned --> InProgress: restart after deleting old state
    NotStarted --> Skipped: skip
    InProgress --> Skipped: skip
    Abandoned --> Skipped: skip
    InProgress --> NotStarted: reset current task
    Abandoned --> NotStarted: reset current task
    Completed --> NotStarted: reset whole exercise
    Skipped --> NotStarted: reset whole exercise
    state "COMPLETED" as Completed
    state "COMPLETED, skipped=true" as Skipped
    state "NOT_STARTED or no saved state" as NotStarted
    state "IN_PROGRESS" as InProgress
    state "ABANDONED" as Abandoned
```

- The game selects the first catalog task without a `COMPLETED` state. Skipped
  tasks count as completed for selection, but are listed separately from
  passed tasks.
- Skip sets `skipped=true`, clears the current phase, and sets the task's total
  points to zero, including any points previously earned on that task. It does
  not run the remaining phases or cleanup. If loading the next status fails
  after a confirmed skip, the response says the skip succeeded and asks the
  student to check total score before skipping again.
- Current-task reset deletes an `IN_PROGRESS` or `ABANDONED` state; it cannot
  reset a completed or skipped task. Whole-exercise reset deletes all exercise
  task states for that game, including completed and skipped states. Both leave
  test records intact.
- A non-empty task catalog and successful state read are required to determine
  that all tasks are complete. An empty catalog or lookup failure returns an
  error rather than a completion message. Task-state queries used for progress
  selection are strongly consistent and include all DynamoDB query pages.
  Status and skip requests reuse one task-state snapshot and one catalog load;
  skip updates the snapshot with the saved task before reporting progress.
- Phase execution validates the current phase, required earlier phases, and
  attempt limits. A passing test awards configured phase points; no tests
  collected marks the phase passed with zero points. A failure stays on the
  phase and increments attempts only when that phase and source count them.
  Exercise completion attempts configured automatic cleanup, but cleanup
  failure does not itself prevent task completion. Exam cleanup behavior is
  described separately in [EXAM_DURABLE_FLOW.md](EXAM_DURABLE_FLOW.md).
- The phase model also defines `RUNNING`, but the game handler's `RUNNING`
  response is a transient execution update; the state machine does not set a
  persisted phase to `RUNNING` when it runs tests.

## Doom Trigger Execution Model

Doom uses the same durable game backend, but with a stricter one-at-a-time interaction model so Kubernetes phase execution does not overlap.

### Client-side behavior

- Doom trigger events are appended to `triggerQueue` in `doom.ts/src/DoomReact/Doom.tsx`.
- Only the first queued event becomes the active trigger.
- Opening the overlay pauses the game (`game.paused = true`) and clears inputs.
- The Doom client sends `talk` when the active trigger opens.
- Under normal play, the next pickup / kill trigger is not processed until the current overlay cycle finishes.

### Backend-side behavior

- `game-ws-handler/app.py` places `talk`, `reset`, `reset-all`, and `skip` under the same execution guard scope:

  `game#{email}#{game}#mutation`

- If another Doom `talk` arrives while one mutation request is still running, the backend rejects it with:

  `A game task is already running for you. Please wait for it to finish.`

- This means Kubernetes work remains serialized even if the client sends another trigger too early.

### Doom phase sequencing

Inside `game-command-handler/app.py`, `_handle_doom_talk(...)` runs phases sequentially in a single request:

- bootstrap talk: `setup -> ready`
- gameplay talk: `challenge -> check`
- direct `check` is only run after challenge routing has settled
- failed `check` resets Doom back to `challenge`
- passed `check` either completes the task or returns the next playable phase

So Doom is designed to run **one phase chain at a time**, not multiple checks in parallel.

## Player-Facing Message Truth Table

The RPG plugin intentionally hides backend jargon like raw phase/status combinations and instead shows what the player should do next.

| Backend payload | What the player sees | Meaning |
| --- | --- | --- |
| `STARTED` | current instruction | The task just started. |
| `RUNNING` | current instruction | Keep working on the current task. |
| `FAILED` + `task_description` | `No mark yet. <instruction> Try again.` | The task was checked and did not pass yet. |
| `FAILED` without instruction | backend message or `No mark yet. Try again.` | The player needs another attempt. |
| `OK` + `task_description` | next instruction | The current step passed and the player can continue. |
| `COMPLETED` | completion message | A task completed if `task_id` is present; otherwise the exercise has no remaining tasks. |
| `ERROR` | mapped player-safe error text | The player needs to fix setup or follow the correct NPC/task order. |

## Error Message Mapping

Player-facing errors are normalized in Python before they reach the RPG client. `NpcK8sPluginCommand.js` displays those backend-safe `ERROR` messages directly:

| Backend error | Player-facing text |
| --- | --- |
| `Aiden does not have any task for you!` | `Aiden has no task for you right now.` |
| `Complete task from Stella first!` | `Finish your task from Stella first.` |
| `User account not found` | `Please save your Kubernetes account first.` |
| `K8s credentials missing or incomplete` | `Your Kubernetes account details are incomplete. Please save them again.` |

The plugin does **not** tell the player to try another NPC unless the backend literally returns that meaning.

## Reports and Retries

- Failed checks can include a `report_url`; the plugin opens the report popup automatically.
- Success payloads can include an `easter_egg_url`; the plugin opens it after success.
- Exercise-mode phase executions are now saved into `TestRecordTable` with `mode="exercise"`, so portal-triggered resets can preserve attempt history.
- Resetting DynamoDB task state only resets app-side progress. If the Kubernetes cluster still contains the required resources, early phases may pass again immediately on the next run.

## Debugging Skipped Tests & Immediate Failures

If a test appears to skip Pytest execution and immediately returns a failure:

1. **Prerequisite Phase Unpassed**: If `can_execute_phase()` fails (e.g., previous required phase like `setup` has not passed), test execution is skipped and `_phase_failed_payload` returns `❌ Phase Blocked: Must complete phase 'setup' first`.
2. **Duplicate Execution Lock**: If another test is actively running in the background, `game-ws-handler` returns `A test execution is already in progress. Please wait for it to finish.`.
3. **Action Rate Limit**: If `talk` triggers occur within 2 seconds, `game-ws-handler` returns `Please wait a moment before trying again.`.

## Important Files

- `game-ws-handler/app.py` - queues durable game commands from WebSocket actions
- `game-command-handler/app.py` - durable task runner for RPG game mode
- `tests/test_game_ws_handler.py` - WebSocket handler regression coverage
- `tests/test_game_command_handler.py` - durable game-flow regression coverage
- `k8s-isekai/js/plugins/NpcK8sPluginCommand.js` - RPG Maker WebSocket client and player-facing message mapping
