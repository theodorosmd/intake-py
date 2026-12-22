# intake-py: AI phone intake agent for a personal-injury law firm

An English-speaking phone agent that answers a law firm's intake line, collects the caller's case details,
saves the case file and books a consultation. It runs on a real US phone number and was built as a
reference deployment for a fictional New York personal-injury firm. It has been tested with real test
calls and a 65-scenario replay suite, not with live clients.

> Portfolio project by Theodore Dignet. The firm, its knowledge base (`connaissances/`) and every caller
> in the tests and replay reports are fictional: no real client data is stored here. Code comments are in
> French; the agent, the README and the knowledge base are in English.

## What it does on a call

1. Answers the call (Telnyx Call Control) and announces that the caller is talking to an AI.
2. Streams the caller's audio to speech-to-text (Deepgram nova-3 through Telnyx) and detects the end of each sentence.
3. Sends the conversation to an LLM through a LiteLLM gateway (`gpt-4.1-mini`, with a fallback provider), streamed sentence by sentence.
4. Speaks each sentence as soon as it is ready (streaming TTS, `gpt-4o-mini-tts`), and stops talking when the caller interrupts.
5. Calls two tools on the gateway: `save_intake` (case file) and `book_consultation` (weekday slots at 10 AM, 2 PM, 4 PM New York time; booking again moves the slot).

```
caller ─ phone ─ Telnyx ─ media WebSocket ─┬─ STT (Deepgram via Telnyx)
                                          ├─ conversation.py  turns, interruptions, echo filter, latency log
                                          ├─ agent_vocal.py   LLM via LiteLLM, tools, guardrails, TTS
                                          └─ main.py          /intake, /consultations, /livez, /health, Telnyx webhooks
```

## Guardrails

| Risk | Guardrail | Where |
|---|---|---|
| Announcing a booking that was not made | A sentence announcing a booking is held back unless a tool call backs it in the same turn; the model is asked to call the tool | `phrases_llm` in `agent_vocal.py` |
| Wrong dates ("45 days ago") | The model passes `accident_days_ago`; code computes the date | `normaliser_arguments` |
| Medical emergency in progress | Tell the caller to call 911 before any intake question | instructions in `consignes()` |
| Legal or medical advice, promises | Forbidden in the instructions, checked by the replay suite | `consignes()`, `evals/` |
| Misheard names and numbers | Full name and number read back before saving; unclear parts spelled | `consignes()` |
| Lost leads | Case file saved as soon as the five mandatory fields are known, even without a consultation | `consignes()` |
| Personal data in logs | Names, phone numbers, spelled names and e-mails masked in every log line | `confidentialite.py` |

## Measured results

| Measure | Result | How |
|---|---|---|
| Replay suite, last full run | 48/50 scenarios (the suite now has 65; the 15 added since have not had a full run) | `python -m evals.rejeu` (Oct 18, 2026) |
| Replay suite, scenarios fixed after that run | 18/18 (6 scenarios × 3 runs) | `--seulement … --repetitions 3` |
| Time to first sound (median) | 3.6 s → 2.64 s → 2.54 s | Per-turn log on real test calls: before streaming, after streaming and model change, latest 14-turn call |
| Time to first sound on the cluster | median 3.0 s on a first call, 2.2 s total median on a later one | Same per-turn log, k3s in Helsinki (the Telnyx edge and the model are far from it) |
| Model time to first token | 1.19 s (`gpt-4.1-mini`) vs 1.93 s (previous model) | `litellm/mesure_ttft.py` in the gateway repo, 8 runs each |
| Knowledge search during a call | 218 ms, but 1,748 ms for the first search after an idle period | `RAG : … ms` log line on real calls (Oct 18); the cold case comes from reopening the embeddings connection, now kept warm by a small embedding every 4 minutes |
| Knowledge replay | 6/6 scenarios (4/6 before two fixes) | `python -m evals.rejeu --seulement connaissances-…` |

The appendix of the deployment playbook lists every defect found and how it was fixed.

## Run it

Requirements: Python 3.14, a Telnyx account with a number, an OpenAI key, and the LiteLLM gateway
(`~/dev/pi-intake`, Docker) if `LLM_API_BASE` is set.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt   # dev: tests, ruff, demo PDFs
python -m fastapi dev main.py          # gateway on :8000
cloudflared tunnel --url http://localhost:8000   # public URL for Telnyx
```

| Variable | Purpose |
|---|---|
| `TELNYX_API_KEY` | Call Control and speech-to-text |
| `PUBLIC_HOST` | Public host of the tunnel, without `https://` |
| `LLM_MODEL` | Model name, e.g. `openai/llm-agent` (a name known to the gateway) |
| `LLM_API_BASE`, `LLM_API_KEY` | LiteLLM gateway URL and virtual key; without them the model is called directly |
| `OPENAI_API_KEY` | Direct calls and TTS |
| `TTS_MODEL`, `TTS_VOICE` | Optional, default `openai/gpt-4o-mini-tts`, `alloy` |
| `GATEWAY_URL` | Where tools are sent, default `http://127.0.0.1:8000` |
| `LOGS_EN_CLAIR=1` | Disable log masking for local debugging only |
| `TELNYX_PUBLIC_KEY` | Telnyx public key used to verify webhook signatures |
| `MCP_TOKEN` | Bearer token for the MCP endpoint; without it `/mcp` answers 503 |
| `STAFF_API_TOKEN` | Bearer token for the staff dashboard API (`/staff/*`); without it every staff route answers 503 |
| `DATABASE_URL` | Postgres for cases, bookings and call summaries; without it they are kept in memory (tests, replay) |
| `INTERNAL_TOKEN` | Token the agent sends to the internal tool routes (`/intake`, `/consultations`, `/knowledge/search`, `/call-ended`) and to summary-worker. Random per process by default; set the same value here and on the worker when the worker requires it |
| `API_DOCS=1` | Opens `/docs` and `/openapi.json` (closed by default: they list the internal routes) |
| `RETENTION_DAYS` | Optional. Transcripts older than this many days are erased every day (the summary stays); unset or 0 = kept. Any value that is not a whole number stops the gateway at startup |
| `STT_LANGUAGE` | Speech-to-text language, default `en-US`. With `multi` (English and Spanish) the greeting offers Spanish and the agent can hold the call in Spanish; with `en-US` it tells Spanish speakers the firm will call them back. Check `multi` on a real call first |
| `LLM_TEMPERATURE` | Default `0.3`; ignored by models that refuse it |
| `ENREGISTRER_AUDIO=1` | Keeps the caller's audio as WAV files for local debugging; off by default |

## Deployment (Kubernetes)

Runs on a single-node k3s cluster (Hetzner, Helsinki) behind Traefik, with a fixed domain and a
Let's Encrypt certificate issued by cert-manager. The manifests and the Helm chart live in the `pi-intake` repo.

```
Telnyx ─ https://intake.theappstudio.co/telnyx/voice ─ Traefik ─ intake-gateway (this repo)
                                                                   ├─ litellm ─ litellm-db (Postgres)
                                                                   └─ summary-worker
```

- **Images:** built for `linux/amd64` by CI, pushed to a private GHCR registry, tagged with the commit (`sha-xxxxxxx`), never `latest`.
- **Secrets:** created from local `.env` files by a script; values are never in git or in logs. The LiteLLM virtual key is generated inside the cluster.
- **Resources and probes:** memory requests and limits set from `kubectl top` measurements (the OOMKilled behaviour was reproduced on purpose); startup, readiness and liveness probes on every pod (the gateway's liveness is `/livez`, which does not touch the database). Gateway and worker run non-root behind NetworkPolicies.
- **Data:** cases, bookings and call summaries live in their own `intake` database and user, inside the cluster's Postgres instance (a Job creates them, the gateway waits for it with an init container). The booking slot is the primary key, so Postgres, not the code, prevents double bookings; each booking belongs to a case (or, before the case is saved, to a phone number). A CronJob runs `pg_dump` every night and keeps 7 days on a cluster volume.
- **Rollout:** the gateway runs one replica with a `Recreate` strategy, because the state of a call in progress still lives in memory; `helm rollback` restores the previous revision.
- **Exposure:** the ingress publishes only `/telnyx`, `/mcp` and `/staff`, over HTTPS only; a cloud firewall allows 22, 80 and 443; the Kubernetes API is only reachable through an SSH tunnel.
- **CI (`.github/workflows/ci.yml`):** on every pull request and push to `main`, `ruff`, the tests on Postgres and `pip-audit`; the image is built on pull requests and pushed only from `main`.
- **CD (`deploy.yml` in `pi-intake`):** a manual workflow takes an image tag, checks the image exists, and runs `helm upgrade` with automatic rollback if the pods do not become ready. GitHub holds a dedicated SSH key that can only open a tunnel to the API, and a service account limited to the `intake` namespace.

## Firm knowledge (RAG)

Callers ask about the firm itself: what it costs, whether someone speaks Spanish, what to bring.
The agent answers those questions from the firm's own information, not from the model's memory.

- **Source:** Markdown files in `connaissances/` (fictional demo content), one chunk per `##` section.
  They state facts about the firm and never give legal advice: legal questions have their own
  section, which sends the caller to the attorney.
- **Index:** at startup the gateway embeds the sections with `text-embedding-3-small` and stores them
  in Postgres with pgvector (`knowledge_chunks`, HNSW index, cosine distance). Indexing is incremental:
  a hash per section, so only new or edited sections are embedded again, and removed ones are deleted.
- **Retrieval:** the agent calls the `search_firm_info` tool; the gateway embeds the question and returns
  the closest sections with their source and score. Below a similarity threshold (`RAG_SEUIL`, 0.22 by
  default, set from the calibration run: on-topic questions scored 0.26 or more, off-topic ones 0.19 or less) nothing is returned and the agent says it does not have that information.
- **Checks:** 6 replay scenarios (`connaissances-*`) verify that the tool was called, that the expected
  section came back, and that the agent neither invents a fact (free parking, a Brooklyn office) nor
  answers a legal question (filing deadline). `python -m evals.rag_calibrage` shows the real scores of
  on-topic and off-topic questions to set the threshold.

## MCP server for the firm

The gateway also serves an MCP endpoint at `https://intake.theappstudio.co/mcp`, so the firm can
work with the intake desk from Claude, Cursor or any MCP client: "which urgent cases came in today?",
"book John Miller on Thursday afternoon".

| Tool | Does |
|---|---|
| `list_intake_cases` | Cases saved by the phone agent, most recent first, with an `urgent_only` filter |
| `get_intake_case` | One case by id |
| `list_call_summaries` | Post-call summaries from the summary worker |
| `list_consultations` | Booked consultations, in order |
| `find_next_slot` | First free slot on or after a date (read-only) |
| `search_firm_knowledge` | The same search as the phone agent, with sources |
| `book_consultation` | Books it for the call's case; booking again moves it rather than double-booking. A slot booked under a phone number with no case can only be moved from that number or under the same name |

It reads and writes the same Postgres data as the phone agent (`mcp_outils.py`, official Python SDK,
stateless Streamable HTTP with JSON responses). Every request needs `Authorization: Bearer <MCP_TOKEN>`;
without a configured token the endpoint stays closed.

```bash
claude mcp add --transport http pi-intake https://intake.theappstudio.co/mcp \
  --header "Authorization: Bearer $MCP_TOKEN"
```

## Staff dashboard API

The firm's web app (attorneys and intake staff, in the `intake-desk` folder of the `ai-labs` repo)
reads and updates the same data through `/staff/*` (`staff_api.py`). The web app calls it from its
server only, so the token never reaches a browser.

| Route | Does |
|---|---|
| `GET /staff/overview` | Counts by stage, urgent open cases, unassigned cases, upcoming consultations, cases per day |
| `GET /staff/cases`, `GET /staff/cases/{id}` | Cases with urgency, days since the accident, stage, attorney, consultation; the detail adds the call summary, the transcript and the case log |
| `POST /staff/cases` | Case entered by hand (walk-in, missed call called back), with the phone agent's rules |
| `PATCH /staff/cases/{id}` | Changes the stage (`new`, `contacted`, `consult_booked`, `retained`, `declined`), the attorney, the conflict check (`pending`, `clear`, `conflict`), the non-engagement letter, or corrects the case facts; `expected_status` returns 409 if someone else changed the case meanwhile |
| `DELETE /staff/cases/{id}` | Erases the case, its log, its consultation, and the call summary and transcript (attorney only) |
| `POST /staff/cases/{id}/notes` | Adds a note to the case log |
| `POST`, `DELETE /staff/cases/{id}/consultation` | Books, moves or cancels the caller's consultation, with the phone agent's slots and rules |
| `GET /staff/consultations`, `GET /staff/calls`, `GET /staff/calls/{id}` | Consultations and call summaries, each linked to its case; lists leave the transcript out, the call detail has it |

- **Auth:** `Authorization: Bearer <STAFF_API_TOKEN>`. Every request also carries `X-Staff-User`
  (percent-encoded) and `X-Staff-Role` (`attorney` or `staff`), set by the web app after sign-in; reads
  are logged with the reader. Trust model: whoever holds the token can claim any role, so it must never
  leave the web app's server and the gateway.
- **Rules:** only an attorney can retain, decline or reopen a case, or reassign a closed one. Retaining
  needs a clear conflict check; declining needs a reason and cancels the case's consultation. Changing the
  other party or the name sets the conflict check back to pending; once a case is retained or declined,
  only an attorney changes its conflict check or letter. A case change (facts, stage, assignee) and its log
  lines (`case_notes`, with who did it) are written in one transaction; a booking or cancellation is
  logged right after it, as its own step.
- **Call link:** the agent adds the Telnyx call id to the case it saves, and the post-call summary keeps
  the transcript, so the attorney reads the call that produced the case.
- **Bookings belong to cases:** two cases with the same phone number (a family) each keep their own
  consultation, and correcting a phone number never moves another case's booking.
- **Phone matching:** numbers are stored in E.164 (`+15551234567`), so `+1 (555) 123-4567`,
  `555 123 4567` and `15551234567` are the same caller for the agent and the dashboard alike.

## Tests and replay

```bash
python -m pytest -q          # unit tests, no network (data kept in memory)
DATABASE_URL=postgresql://... TEST_DATABASE_URL=postgresql://... python -m pytest -q   # same suite on Postgres, as CI does
python -m ruff check .
python -m evals.rejeu        # 65 scenarios, about 25 minutes, needs the LLM gateway (refuses to run with DATABASE_URL)
python -m evals.rejeu --seulement reservation-changement --repetitions 3
```

The replay suite (`evals/`) plays each scenario in text: an LLM plays the caller from the scenario sheet,
the real agent answers with its real tools (on an in-memory copy of the gateway), then deterministic
checks verify the case file, the final slot and every booking announcement, and an LLM judge flags
advice or promises with an exact quote that is checked against the transcript. Set `JUGE_MODEL` to run
the judge on a stronger model. Reports with full transcripts go to `evals/rapports/`.

## Known gaps

- One node, one gateway replica: no high availability, and no autoscaling until call state is stored outside the process. The node is shared with another workload and its memory is tight.
- Hosted in Helsinki: fine for tests, but a US deployment should run close to Telnyx and the model for latency.
- MCP access uses one shared token, not per-user OAuth.
- Embeddings go straight to OpenAI (like text-to-speech), not through the LiteLLM proxy, so they are not
  counted in the proxy's budgets. Telnyx also offers embeddings and similarity search over its storage
  buckets; pgvector was chosen to keep retrieval inside the cluster, next to the data.
- Backups stay on the same server as the database: they protect against mistakes, not against losing the server. Transcripts can be erased after `RETENTION_DAYS`, and a case can be erased from the dashboard; the overall retention policy is the firm's decision.
- Telnyx webhook signatures (Ed25519) are verified on `/telnyx/voice` and `/telnyx/webhook`, and a replayed event id is ignored on both (in each process's memory: with several replicas, a replay that reaches another replica is processed again). The media WebSocket only accepts the signed URL given to Telnyx when the call is answered, once, within 5 minutes; the caller's number is not in the URL. Check on a first real call that Telnyx keeps the query string.
- At the end of a call the transcript is stored first (`status: pending`), then the summary worker's result is added (`done`) after up to three tries, or the row is marked `failed`; nothing is sent to a CRM yet.
- Audio is not written to disk unless `ENREGISTRER_AUDIO=1` (local debugging).
- The greeting announces that the call is recorded and transcribed. It offers Spanish only with `STT_LANGUAGE=multi` (not yet tried on a real call); a call that switches to Spanish repeats the disclosure in Spanish.
- LiteLLM and the Python base image are pinned by digest; updating them is a deliberate change.
- No transfer to a human yet in this pipeline (the vendor-hosted assistant version had one).
- Existing clients and out-of-scope matters leave a message: the transcript and the caller's number appear on the dashboard's Calls page, with no case. Cancellations still need a person.
- Code comments and log messages are in French.
