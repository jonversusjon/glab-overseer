# Named routing profiles

A routing profile is a small JSON data file that maps each role to a model, a harness and an effort. It is opt-in per project and never the default for anything. Without a selection every command, record and digest is exactly what it was before profiles existed.

This is a separate mechanism from the `zf1-annot` code profile (`--routing-profile`, its own state directory). The names `zf1-annot` and `default` are refused as profile names.

## File format

```json
{
  "format": 1,
  "name": "astra-sol-neon",
  "description": "Astra orchestrates, Sol writes, Neon reviews",
  "roles": {
    "orchestrate": {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"},
    "code": {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high"},
    "review": {"harness": "agy", "model": "gemini-4-neon-high"}
  },
  "review_fallback": [
    {"harness": "agy", "model": "claude-sonnet-5-5-high"},
    {"harness": "claude", "model": "claude-sonnet-5-5", "effort": "high"}
  ],
  "allow_same_family_review": false
}
```

- `format` is the integer 1. `name` equals the file name without `.json` and matches `^[a-z0-9][a-z0-9-]{0,63}$`.
- `roles` has exactly `orchestrate`, `code` (every author and every fixer) and `review`.
- `review_fallback` is optional (default empty): the ordered chain tried after the review role.
- Unknown keys anywhere are errors.

## Locations and the collision rule

Shipped profiles live in `skills/glab-overseer/profiles/*.json`. A project's own profiles live in `<project>/.overseer/profiles/*.json`. A project profile whose name equals a shipped one is refused, and the message names both paths. It is never silently preferred.

## Validation

`models --profile NAME` validates live: it asks each harness what it offers and checks every role and every fallback entry. Every error is reported as `<path>:<line>: <message>`, naming the line of the offending key or value. A missing role names the line of the `roles` key.

| harness | model must be | effort |
|---|---|---|
| `codex` | a `gpt-*` slug listed with visibility `list` by `codex --no-daemon debug models --bundled` | required; one of that model's supported reasoning levels |
| `agy` | an id printed by `agy models` (`gemini-*` or `claude-*`) | encoded in the id; absent, or equal to the id's trailing `-low`, `-medium`, `-high` or `-xhigh` |
| `claude` | a Claude alias (`fable`, `opus`, `sonnet`, `haiku`) or a `claude-*` id | optional: `low`, `medium`, `high`, `xhigh` or `max` |

The claude CLI has no model-listing command, so validation for the claude harness is a name check only, and the output says so: `claude: no live listing; alias/pattern check`. The claude CLI rejects agy-only ids such as `claude-sonnet-5-5-high`, so under the claude harness the model is the CLI name (`claude-sonnet-5-5`) with the `effort` field. An agy-style effort suffix on a claude-harness model is refused with a message pointing to `effort`.

Families come from the model id: `gpt-*` is openai, `gemini-*` is google, `claude-*` and the aliases are anthropic.

## Same-family review

Selection is refused when the review role, or any `review_fallback` entry, is in the same family as the code role, unless the profile sets `allow_same_family_review` to true. When it does, every display (`models`, `status`, `plan approve` and the public report) carries the line `WARNING: same-family review (<family>) allowed by profile <name>`.

## Selecting and clearing

```
overseer.py models --profile NAME
overseer.py models --clear-profile
```

Selection validates and, only on success, records `routing_profile` in `.overseer/models.json`: the name, source (`shipped` or `project`), the relative path, the file's SHA-256, the resolved table and its digest, `allow_same_family_review`, the time, and the version and SHA-256 of each harness listing. On any error it prints every `path:line` error, exits 2 and writes nothing. A `models.json` with a selection need not carry a host. `models --host X [--refresh]` keeps an existing selection. `--clear-profile` removes it, prints `routing profile: default`, and resolution is the default path again.

## Approval and the digest

`plan approve` re-runs the live validation and refuses on any error. It stores a `routing` block (profile, file SHA-256, table digest, same-family flag) in `approval.json`, and the approval digest covers that block. A plan approved with no profile has exactly the digest it always had. After approval, selecting, clearing or switching the profile, or editing the profile file, makes `require_approval` refuse, and `next` prints a `stop` line naming the change, the same way it does for a changed plan digest. Re-run `plan approve` under the intended profile to continue.

## What each role does

- `orchestrate` is recorded, not launched. The supervisor never starts the orchestrator. A Codex CLI session can be the orchestrator: it runs the skill from its Codex skill root, `~/.codex/skills/glab-overseer`, and invokes `overseer.py` like any other host.
- `code` launches every author and fixer. For codex that is `codex -a never exec --json --skip-git-repo-check --model M -c 'model_reasoning_effort="E"' --sandbox workspace-write --add-dir <git common dir> -C <worktree> -`, with the usual task-file pointer on stdin. The git metadata of a worktree lives in the project's `.git`, outside the worktree, so that directory is added as writable. The child runs under the owner's logged-in subscription: no API-key variable is read, set or passed, and the codex login (`HOME`, `CODEX_HOME`) is kept. Status and the report show the route, for example `gpt-6.2-sol high via codex`.
- `review` launches the reviewer in an empty scratch directory through its harness (agy: `agy -p ... --model gemini-4-neon-high`).

## Review fallback

Under a profile the host-family fallbacks (`cli_fallback`, `same_family_fallback`) never run. Instead, when a review call fails with QUOTA, AUTH or a model that is not offered, not found or not accessible, the supervisor tries the next `review_fallback` entry in a fresh session, in order, within the same review round, with no owner stop. Other failures (timeout, transient service) do not advance the chain; use `review U --retry`, which resumes at the entry that failed. Each attempt is recorded in the round: profile, chain index (0 is the review role), family, harness, model, effort and failure class. The round's final reviewer is labelled `profile_primary` or `profile_fallback_<n>`. A chain with nothing left fails the round, labelled `profile_fallback_exhausted`. The public report shows family, harness, model and the label per round.

## `survey --probe-auth` and `probe-transport`

With a profile selected, `survey --probe-auth` makes one cheap call for each distinct harness and model of the `code` role, the `review` role and every fallback entry, and prints `auth <role> via <harness> (<model>): ok|failed (<class>)`. For codex it first checks that `codex --no-daemon login status` prints `Logged in using ChatGPT` (otherwise `failed (AUTH)`, with no call). The `orchestrate` role is not probed; it prints `orchestrate <model> via <harness>: recorded, not launched`. `probe-transport` reports codex as `stdin=True schema=False` without a model call, because `codex exec` reads its prompt from stdin and has `--output-schema` but no `--json-schema`.

## astra-sol-neon

| role | model | harness | effort |
|---|---|---|---|
| orchestrate | `gpt-6.2-astra` | codex | high |
| code | `gpt-6.2-sol` | codex | high |
| review | `gemini-4-neon-high` | agy | in the id |
| review fallback 1 | `claude-sonnet-5-5-high` | agy | in the id |
| review fallback 2 | `claude-sonnet-5-5` | claude CLI | high |
