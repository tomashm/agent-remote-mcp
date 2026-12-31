# Questions for an agent

Use `ask_session(session_id, question)` for information and `send_message(session_id, text)` for instructions. The tool you choose determines the intent. Punctuation and wording have no effect on routing.

| Example | What happens |
| --- | --- |
| Ask an idle agent “Where is the export format defined?” | `route: session` returns a delivery receipt. Use `wait_for_session` with the session ID and any message ID. Check `read_session` for a reply that already arrived. |
| Ask a busy builder “What would we lose by dropping CSV support?” | `route: fork` returns an answer from saved history or `unavailable`. Nothing goes into the builder's queue. |
| Assign “Could you remove CSV support?” | `send_message` uses the normal task delivery path, including queues where supported. |

For questions that require current code, ask an idle agent in the project to inspect it. If authorized, use `spawn_agent` for a separate review. A fork can only use what the conversation already contains.

## Busy and blocked sessions

When the session is working, blocked or unable to accept a question, the server tries a fork. An unconfirmed send stays on the original delivery path. Never submit a second copy to get a faster answer.

The server starts a disposable Claude Code or Codex process from the selected conversation's saved history. This works with native sessions, cmux and Herdr. An active turn may be only partly saved. The first turn of a managed job has to produce a conversation ID before a fork is possible. The CLI needs to support `--fork-session` or `codex exec fork`. Missing history, unsupported agents and timeouts return `unavailable`. The default fork timeout is 35 seconds, adjustable with `timeout_seconds` from 1 to 45.

Every fork result says `sent_to_builder: false`. The client keeps the decision. Only send it to the builder when explicitly asked. A failed fork never queues the question.

Forks use restricted CLI arguments independent of normal spawn settings. The chosen CLI can send conversation history and the question to its model provider. The server requests an ephemeral session and keeps no transcript of its own. Provider and client retention policies still apply. A matching prompt prefix may save input tokens. Tool and model differences can prevent reuse. When available, `cached_input_tokens` reports the CLI's count for the request.

## Optional coordinator

The coordinator is off by default. Control clients always have the same three tools for side questions and coordination. Refresh tools once after upgrading. Start a briefing with `what_needs_me` and check `chief_mode`.

| Mode | How to follow up |
| --- | --- |
| `off` | Follow sessions directly. Side questions still work. |
| `active` | Check `chief_today` for a digest. Ask `ask_chief` for advice or read `chief_log`. |
| `unavailable` | Check receipts and outstanding items directly before taking over. Check the private configuration, history and CLI sign-in. |

The coordinator records status changes, watches new work and flags blockers for review. By default it only records and advises. A separate [private rule file](#delegated-answers) lets it answer routine inbox questions. [Automatic follow-up](#automatic-follow-up) can also help agents collect missed messages. The model cannot issue commands, sign in, pay or grant local approvals. Treat model advice and event text as untrusted.

To enable it, create `~/.config/agent-remote-mcp/chief.toml` outside your projects with permissions `600`. Restart the control server after changing the file.

```toml
enabled = true
proactive = false
agent = "claude"
model = "sonnet"
effort = "high"
include_replies = false
private_projects = []
adaptive_cache = true
```

Choose `claude` or `codex`. Both `model` and `effort` are optional. Omit either to keep the isolated CLI's default for that setting. Use a model ID or alias that your CLI accepts. Choose a supported effort level from `low`, `medium`, `high`, `xhigh` or `max`. Codex also accepts `ultra` and `persistent` on compatible models. These settings apply to the coordinator's automatic briefings, answers and cache renewals. Builders and side questions keep their own settings.

Enabling the coordinator allows its CLI to send project names, session IDs and event types to the model provider. Put project names in `private_projects` to exclude them from coordination. Keep private details out of questions sent to `ask_chief`.

Set `include_replies = true` for short local summaries of observed completions. The server recognizes a fixed vocabulary in English and Norwegian. For example, a reply about editing an endpoint and passing tests can yield “edits, tests passed, API”. These are reported topics. Check the builder for exact results. Unknown topics, terminal output, one-shot helpers, disposable forks, truncated replies and replies marked private are skipped. Routine advice calls omit raw replies, inbox questions, file names and message bodies.

If two sessions in the same project report edits mentioning the same relative file path within 30 minutes, the coordinator flags possible overlap for review. This is a hint. The server compares paths in memory and forgets them on restart. It never changes either session.

Routine completions, new messages and delivery receipts cost no model calls. A project with a failure, blocker, decision, overdue delivery or possible overlap gets one automatic advice request per batch with up to four recent work summaries. A fast external turn between scans can go unseen. Overlapping servers share an event cursor. A failed request leaves the record intact. Existing [notification settings](notifications.md) control pushes.

Ask “What needed review today?” The tool `chief_log(day, project, offset)` defaults to today in server local time and all configured projects. It returns totals, up to three recent highlights and 25 records per page, newest first. With reply summaries enabled the digest includes the twelve most frequent topic combinations and twelve recent session summaries. Each entry identifies the session, event, decision, reason and action. Batch advice appears on the last entry that needed review. For another day use `YYYY-MM-DD`. The optional `ask_chief(question, project)` sends today's digest and latest 25 records to the chosen model on demand.

The private log shares `decisions.sqlite3` and the [attention history settings](notifications.md#find-the-source-of-an-alert). Retention defaults to seven days. Setting `retention_days = 0` disables coordination. With `include_summary = false`, the worker keeps only structured records and skips automatic model calls. Turning the coordinator off leaves unexpired records readable.

## Automatic follow-up

Set `proactive = true` in `chief.toml` and restart the control server. The background monitor checks active projects outside `private_projects`. It runs even without a phone notifier. Asking for a briefing never sends a reminder.

- If a cmux message is still queued, the monitor checks the original sender and recipient before [waking the agent](notifications.md#automatic-updates). It never repeats the task.
- If an answer has gone uncollected for a minute, the local HTTP server can remind the original idle cmux agent once in the first day. The reminder gives the pickup command without the answer or token. It skips local decisions, drafts, blocked prompts and answers already retrieved.
- The monitor clears stale attention markers after observing the blocker is gone. Decisions need an acknowledgement and launches need a confirmed submission. A missing session proves neither.

Set `auto_wake = false` in the notification settings to stop both types of reminder. The monitor gives a reminder one minute for pickup before escalating a missing receipt. Unresolved items stay visible in `what_needs_me`. The five latest actions and reasons appear under `chief_today.follow_ups`. Check `chief_log` for the day's attempts and separate delivery receipts.

## Delegated answers

The chief uses the same [working rules](spawn.md#working-rules) as new agents. The optional `autonomy` setting can limit which questions it answers. Only `chief.md` grants permission.

To opt in, enable the coordinator and create `~/.config/agent-remote-mcp/chief.md` with mode `600`. Put each standing delegation on one line. For example, “Agents may run the offline test suite after editing.” Removing the file stops new automatic answers. No restart is needed for rule changes.

For each eligible [inbox question](decisions.md), the chief reads that file and the project root's `AGENTS.md` and `CLAUDE.md` when present. At least one project file is required. Project instructions can narrow the user's delegation. All files must be user-owned regular UTF-8 files of at most 32 KiB each, without links or group or public write access.

The isolated CLI can send these files and the full request, including options, recommendation and details, to its model provider. Keep secrets out of them. Private projects and servers with summaries or retention disabled skip delegation. A review may use model quota and takes up to 25 seconds.

The chief can select one explicit “Yes” or “Ja” option, including a labelled choice like “Yes, run tests”. With no options it can return a plain yes to a direct question such as “Can I run the tests?” The model must cite a matching line from the user's file and explain why it covers every action. A recommendation cannot grant permission. Uncertainty, conflicting rules, risk, cost, irreversible changes, authentication, local approvals, physical steps and review failures leave the question with the user.

Ask “What did the chief answer today?” The briefing includes the five latest answers and reasons under `chief_today.answers`, even after pickup. Use `chief_log` for the full day and [answer_decision](decisions.md#correct-a-chief-answer) to withdraw or change one.

## Cache use

The coordinator lets an idle cache expire. Closely spaced events can reuse a warm cache on their own. For Claude, a reported five-minute cache and a measured cache hit allow one short renewal 4½ minutes after a real event. At least two gaps in the past half hour, including the latest, must be between 5 and 9½ minutes. Estimated savings must exceed twice the renewal cost. A missed renewal disables further attempts for that process.

The local estimates use configurable `read_weight = 0.1` and `write_weight = 1.25` relative to fresh input. These are planning assumptions. Subscription quota savings are unknown. Hour-long caches, unknown lifetimes and Codex skip renewal. Set `adaptive_cache = false` to rule out renewal calls.
