# Multi-agent visualization and exchange hub

A localhost page and file-delivery hub, using Python 3.9+ standard library, vanilla JavaScript, and SVG. No packages, framework, CDN, discovery, registry, or new agent messaging channel.

## Host deployment (operator applies these steps)

The finished files are in this task directory. Nothing was deployed to the host. The main agent can package these files into FORMASTER for the operator:

- `index.html`, `server.py`, `collect.py`, `README.md`
- `test_hub.py` for verification
- `data.json` is a generated snapshot of actual container sources, not sample data. On a first deployment it can be omitted; the server creates it. On an existing deployment, **preserve its data.json** because it contains the hub's traffic history.

On eruinserver, put the application files under `/home/eruin/project/multiagent-viz/`. The account running the hub and collector must have write permission to that directory and the existing handoff destinations. Run both processes as the same account; atomic JSON files are private to that account by default.

```bash
cd /home/eruin/project/multiagent-viz
python3 collect.py
python3 server.py
```

Open the printed URL, normally **http://127.0.0.1:8899**. The server checks availability by binding to loopback. If 8899 is busy, it tries the next 19 ports and prints the actual port. `python3 server.py --port 8900` selects a different starting port. It never binds to a public interface. `/send` callers must use the server's own localhost network namespace.

For a background process, from the same directory:

```bash
nohup python3 -u server.py > server.log 2>&1 &
```

### Existing paths and permissions

Routes are hardcoded in `server.py`; there are no registration endpoints, routing config files, or environment-controlled destinations.

| Target | Existing delivery destination |
| --- | --- |
| Hermes | Append to `/home/muse/terminal-home/workspace/FORMASTER/hermes-chat/messages.jsonl` |
| Muse | Append to the same chat log |
| Codex | Append to the `queue` array of `~/workspace/codex-loop/state.json`, using the server account's home |
| OpenAI dots | No route; recorded as undeliverable |
| Gemini bot | No route; recorded as undeliverable |

If the host chat path is missing, the code checks the one known container counterpart, `~/workspace/FORMASTER/hermes-chat/messages.jsonl`. Permission denial does not trigger a silent fallback. The selected path is displayed in Source health. Missing handoff directories are never created.

The host collector reads `~/.hermes/cron/jobs.json` using the collector account's home. Run it as the Hermes owner, or use `--jobs /the/existing/host/path/jobs.json` when that owner has granted read access. The cron file cannot be collected from this container. A missing, denied, malformed, or unsupported source produces **“data source unreadable — permission check needed”**, its path, and the actual error on the page.

The container's Codex queue is a separate filesystem from the host. Host deployment does **not** make that queue visible automatically. Codex delivery requires the existing queue and its `tasks/` and `prompts/` directories to be visible at the hardcoded destination to the hub account. If they are absent or unreadable, requests fail visibly; they are never marked delivered. No new mount, transport, or host write path is installed by this project. If the established layout uses a different fixed location, the operator must edit the `CODEX_STATE` constant in `server.py` and `CODEX` in `collect.py` to that existing location.

Collector options `--chat`, `--jobs`, `--codex`, and `--data` select **read sources/output only**. They do not change delivery routes. In particular, collecting a queue with `--codex` does not route sends there.

## Schedule collection on the host

The server collects once at startup and after each send. Schedule the independent collector for changes written directly by other agents. Add these lines to the existing crontab of the account with source access; do not replace its other entries:

```cron
* * * * * /usr/bin/python3 /home/eruin/project/multiagent-viz/collect.py >> /home/eruin/project/multiagent-viz/collect.log 2>&1
* * * * * (sleep 30; /usr/bin/python3 /home/eruin/project/multiagent-viz/collect.py) >> /home/eruin/project/multiagent-viz/collect.log 2>&1
```

This collects approximately every 30 seconds. Put an explicit `--jobs` path on both commands if needed. The page independently fetches `/data.json` every 30 seconds without reloading. It flags a collector snapshot older than 90 seconds. A direct file write can therefore take up to roughly 60 seconds to appear; a send from the page refreshes immediately.

A file lock serializes hub and collector updates. Atomic replacement prevents readers seeing partially written `data.json`. Keep `data.json` and its adjacent lock file on the same local filesystem. Collection preserves hub history and suppresses duplicate imported copies of the exact chat records it delivered. Back up `data.json` to preserve the ledger.

## Sending and returning results

`POST /send` requires `Content-Type: application/json` and four nonempty string fields:

```json
{"from":"muse","to":"hermes","task_id":"report-1","text":"Prepare a one-line result and return it with this task ID."}
```

Names are case-insensitive: `muse`, `hermes`, `codex`, `dots`, `gemini`. Optional `type` is `task` (default), `result`, `question`, `answer`, `notification`, or `briefing`. Optional `status` is `unknown`, `in_progress`, `working`, `done`, or `failed`. Results require `status: done` or `failed`. Keep the same task ID for delegation, clarification, and result return.

The initial four-field request defaults to a requested/in-progress task. A result return can be:

```json
{"from":"hermes","to":"muse","task_id":"report-1","type":"result","status":"done","text":"done: report is available at the existing FORMASTER handoff path."}
```

The existing chat format remains `{ts, from, text, task_id}`, with `from` restricted to `muse` or `hermes`. Requests addressed to Hermes use the Muse side of that existing handoff; requests addressed to Muse use the Hermes side. If the original requester differs from that side (for example Codex→Hermes), the text starts with `[hub from=codex to=hermes]`. The traffic ledger retains the original sender and exact appended chat record, so the requester is explicit and the graph does not attribute that request to the carrier.

Codex delivery creates a unique task directory and prompt in the existing task loop layout, then appends a queue object with the observed loop fields (`name`, `dir`, `log`, `prompt_file`, iteration/session fields, and `done_markers`). The prompt asks for `DONE.md` containing the result and validation. A queue append confirms a handoff, not task execution or success. The loop still owns starting and running the task.

HTTP responses contain the recorded request ID and delivery outcome:

- **200**: delivered to the existing file/queue.
- **422**: undeliverable, with `error: "no route"` for dots/Gemini.
- **502**: destination delivery failed; the attempt and error are recorded.
- **400 / 413 / 415**: invalid request / excessive body / wrong content type.
- **403**: browser request from another origin.
- **503**: a hub storage or read failure. Inspect the ledger and destination before retrying.

Request intent is saved before delivery. A process interruption can leave `delivery: pending`; that means the outcome is **unknown**. Compare its timestamp/task ID with the destination before retrying. The hub never automatically replays requests, and repeating a POST can deliver twice.

Codex queue updates use an advisory state-file lock, a check for changes during preparation, and atomic JSON replacement. Hub sends are serialized. An independently writing loop that ignores locks can still race a file-based enqueue; coordinate that existing writer when applying this integration. This implementation cannot guarantee transactions across an unmodified external writer and two files.

## What the page means

- **Graph:** directed edges from delivered hub traffic or observed chat rows, never from job schedules or guesses. Width is message count; color is the latest recorded task status in that direction. Unknown status stays gray. Dots/Gemini have no graph edges. Selecting a node or status card filters recent interactions.
- **Timeline:** one lane per agent, with actual UTC timestamps in ascending order. Hover or select a point for sender, recipient, task ID, and text. Undeliverable/failed/pending attempts have a hollow point on the sender lane and no receipt connector. It shows the latest 250 timed records; older records remain in the paginated log. Records with missing or timezone-free timestamps remain in the log and are not given invented times.
- **Cards:** `working`, `done`, and `failed` require execution evidence. A delivered request alone says “execution unconfirmed.” An empty readable Codex current list reports idle; unreadable or unreported execution state says unknown. Dots/Gemini always say “API not yet available.”
- **Sources:** cron jobs and Codex tasks are visible as source snapshots. Enabled cron jobs do not imply running work, delegation, or sub-agent traffic. Last known snapshots/history remain labeled when a source becomes unreadable.

Direct chat rows have only the existing Muse↔Hermes direction. The collector recognizes explicit `task: ID` and leading `done`/`failed` per that log's documented convention; ordinary text remains a notification with unknown execution status. Use `/send`'s explicit types for reliable question/answer and briefing labels. Unknown chat authors or malformed rows generate visible warnings while valid rows still load.

Discord remains an existing external channel; this project has no Discord credentials or connected Discord collector. It neither sends there nor draws guessed Discord/sub-agent traffic. No dots or Gemini APIs are simulated.

## Verify

Run the disposable standard-library integration tests in either environment:

```bash
python3 -m unittest -v test_hub.py
```

Tests use temporary paths only: page/data serving, observed chat, delivery in both directions, requester envelopes, deduplication, unavailable routes, actual loop-shaped queue entries, source failures, input validation, cross-origin rejection, occupied-port fallback, ledger protection, and concurrent collection/delivery.

After starting the server on the host, verify a real handoff (this appends a real verification message):

```bash
curl -sS -X POST http://127.0.0.1:8899/send \
  -H 'Content-Type: application/json' \
  --data '{"from":"muse","to":"hermes","task_id":"hub-verify-1","type":"notification","text":"Hub verification: existing chat file delivery check."}'
tail -n 1 /home/muse/terminal-home/workspace/FORMASTER/hermes-chat/messages.jsonl
```

Expect `delivery: delivered` and a matching timestamp, task ID, and text in the file. The page should show that request exactly once after Refresh data. Then check an unavailable target:

```bash
curl -sS -X POST http://127.0.0.1:8899/send \
  -H 'Content-Type: application/json' \
  --data '{"from":"muse","to":"dots","task_id":"hub-no-route-1","text":"Verify unavailable routing."}'
```

Expect HTTP 422, `delivery: undeliverable`, and `error: no route`, with no appended chat row or queue entry. Repeat with `to: gemini` if desired. The attempt appears in the log/timeline; both unavailable nodes stay without graph edges.

Click Muse/Hermes in the graph, inspect the swimlane point, and expand its log row. To verify polling, make an authorized change through the existing chat channel, run the collector, and wait up to 30 seconds; the page updates without a navigation. Source errors remain visible rather than giving a silently empty screen. Disconnect internet access after loading localhost to verify the absence of external assets.

## Validation in this container

- All 11 standard-library integration tests passed.
- Headless Chromium checks passed at desktop and 390px mobile widths: the real chat edge, source warnings, filters, form delivery against temporary destinations, no-route behavior, safe text rendering, ordered timeline, point selection, and a 30-second refresh without full reload. No external page requests occurred.
- The delivered `data.json` contains the one real Muse→Hermes chat row available here and no test traffic. The Hermes cron file is unavailable here. During implementation, the external Codex state changed from valid JSON to unquoted keys/values; its parse failure is reported, and that source file was not modified by this task.
- No host deployment or real agent delivery was performed. End-to-end host paths and permissions must be verified after the operator applies the files.
