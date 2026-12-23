---
name: tiktok-videos-scraper-api
description: >-
  Scrape public TikTok videos through the Datapal MCP server. Fetch videos from
  profiles, hashtags or topic keywords, or get details for specific video links
  or IDs. The skill discovers the live endpoint and its valid options from MCP
  on every run, so it keeps working when the API catalog changes. Use when the
  user asks to scrape, list, export or look up public TikTok videos, creator
  uploads, hashtag feeds or popular videos.
---

# TikTok Videos Scraper

Fetch structured public TikTok video data through Datapal's hosted MCP server.
The script discovers the right endpoint and its option rules from the live MCP
catalog on every run. No endpoint IDs, REST paths, option names or option
values are hardcoded, so catalog changes on the server do not break the skill.

It is a thin MCP wrapper: it makes one `scrape` call per run and prints the MCP
response unchanged. It does not poll, split inputs, retry, or post-process
results.

Python 3.9+ standard library only. No HTML scraping.

## Setup

- `DATAPAL_API_KEY` must be exported in the shell. If it is missing, ask the user to export it (create one at https://datapal.dev/dashboard/keys). Never ask for the key in chat, and never print or log it.
- `DATAPAL_MCP_URL` overrides the MCP server URL (default `https://datapal.dev/authed/mcp`).
- `DATAPAL_MCP_TIMEOUT` overrides the per-request HTTP timeout (seconds, default 180).

## Workflow

1. **Pick a mode from the user's request.** Keep the user's order and pass each input as its own argument.

   | Mode | Use for | Inputs |
   |---|---|---|
   | `profile` (default) | videos from TikTok profiles | handles, `@handles`, profile links |
   | `hashtag` | videos from TikTok hashtags | `#tags` or hashtag links |
   | `keywords` | popular videos matching a topic | keywords or phrases |
   | `video` | details for specific videos | video IDs or video links |

2. **Run the script** with `$SKILL_DIR` set to this skill's folder:
   ```bash
   export DATAPAL_API_KEY=...
   python3 "$SKILL_DIR/scripts/tiktok_videos.py" @khaby.lame @charlidamelio
   python3 "$SKILL_DIR/scripts/tiktok_videos.py" --mode hashtag '#coffee' '#tea'
   python3 "$SKILL_DIR/scripts/tiktok_videos.py" --mode keywords 'coffee brewing'
   python3 "$SKILL_DIR/scripts/tiktok_videos.py" --mode video https://www.tiktok.com/@creator/video/123
   python3 "$SKILL_DIR/scripts/tiktok_videos.py" --mode profile examples/profiles.txt
   python3 "$SKILL_DIR/scripts/tiktok_videos.py" --get-batch BATCH_ID
   ```
   Inputs can also come from a one-per-line file or `-` for stdin. Lines starting with `# ` are comments; `#tag` is kept as an input.
   - Preview endpoint resolution and validated options without a key or credits: add `--dry-run`.
   - Inspect the live catalog: `--list` (all endpoints for the platform) or `--describe <endpoint-id>` (inputs and option values for one endpoint). Both work without a key.
   - If mode resolution picks the wrong endpoint or reports a tie, choose an endpoint from `--list` and pass `--endpoint <endpoint-id>`. The script still calls `describe_endpoint`, validates options and uses `scrape` through MCP.

3. **Options.** Only pass options that `--list` / `--describe` show for the selected endpoint, using `--option NAME=VALUE` (repeatable). Do not guess option names or values: `describe_endpoint` validates them before any credit is spent. Use `--dry-run` to confirm the planned call.

4. **Read the result.** The script makes one `scrape` call per run and writes the MCP text response to stdout unchanged; informational notes go to stderr. `--output FILE` also saves the same text to a file.
   - One input returns one ItemResult `{input,status,data,meta}`.
   - Two or more inputs (up to MCP's limit of 20) return a BatchResponse `{batch_id,endpoint,status,summary,items}`.
   - Nothing is automatic. If a batch response has status `queued` or `running`, wait and fetch it yourself with `--get-batch BATCH_ID` (or MCP `get_batch`). Never re-submit `scrape` for the same batch.
   - If MCP rejects more than 20 inputs, split the inputs into smaller runs yourself.
   - The response is passed through verbatim, including any `[truncated: ...]` marker or item errors. Inspect it directly.

5. **Reply briefly.** Summarize the number of inputs and videos, the top items by plays/likes, and any item errors (`items[].error`). Mention failed inputs. Do not paste huge raw output unless the user asks for it.

6. **Respect truncation.** The MCP server may truncate a large tool response. The script does not alter or annotate raw output, so check stdout for a `[truncated: ... more characters...]` marker. If present, tell the user the output is partial and narrow the request (fewer inputs or pages) before relying on the data. Do not retry the same request unchanged.

## How it uses MCP

The script is a thin MCP client. It performs `initialize`, then calls the hosted tools through JSON-RPC 2.0 at `DATAPAL_MCP_URL`, sending `Authorization: Bearer <DATAPAL_API_KEY>` only on data tools.

1. `list_endpoints(platform="tiktok")` — reads the live catalog; the mode is matched semantically against endpoint descriptions and ID words.
2. `describe_endpoint(endpoint)` — reads the input field and option types/choices from the live response.
3. `scrape(endpoint, inputs, options)` — makes exactly one data call; the server forwards the key to Datapal and the response is printed unchanged.
4. `get_batch(batch_id)` — called only when you explicitly pass `--get-batch BATCH_ID`. It is never called automatically.

If the user's MCP client already has Datapal connected, the same tools are available directly. The bundled script only adds live endpoint resolution, option validation, input-file expansion and secret redaction.

## Errors

| Symptom | What to do |
|---|---|
| Missing `DATAPAL_API_KEY` (exit 2) | Ask the user to export it in their shell. Never ask for the key in chat. |
| `tool_error` / `Invalid API key` (exit 1) | The key was rejected. Ask the user to check it. Do not retry automatically. |
| Invalid option/value or endpoint does not accept options (exit 2) | Fix `--option` using the valid names/values from `--describe`. No credits were spent. |
| No endpoint matched or tie (exit 2) | Run `--list`/`--describe`, then pass `--endpoint <endpoint-id>` or pick the right mode. |
| Batch response status `queued` or `running` | Not polled automatically. Wait, then fetch with `--get-batch BATCH_ID` or MCP `get_batch`. Do NOT re-submit `scrape`. |
| `tool_error` / `Too many inputs ... Maximum per call is 20` (exit 1) | Split the inputs into runs of at most 20 yourself. |
| `network_error`, `request_timeout`, `server_error`/5xx (exit 1) | Not retried automatically. Check connectivity and retry deliberately. If a `scrape` failed after sending, do not blindly re-send it; it may be billed twice. |
| `[truncated: ...]` marker in stdout | Output is partial. Narrow the request (fewer inputs or pages) before relying on it. |
| Batch item `status: "error"` | Other items still succeeded. Mention the failed inputs and their `items[].error`; confirm handles or tags with the user. |
| Invalid input list or empty input (exit 2) | Fix the listed input or file path; check stderr. |

## Files

- `scripts/tiktok_videos.py` — thin MCP client, live catalog resolver and option validator.
- `examples/profiles.txt`, `examples/prompt-15-profiles.txt` — demo profile list and prompt.
- `tests/test_tiktok_videos.py` — offline tests with a fake MCP server using renamed endpoints and options (`python3 -m unittest discover -s tests`).
- `LICENSE` — MIT.
