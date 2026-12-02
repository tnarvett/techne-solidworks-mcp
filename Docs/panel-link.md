# The panel link

From 0.22.0 these tools can work with a person who is watching SolidWorks: a panel can pause or
stop them, approve anything that throws work away, answer questions (also by clicking a face),
and show what each step did. Nothing here is required: with no panel open the tools behave as
before. Code: `src/solidworks_mcp/panel.py`.

## The mailbox

A folder of small JSON files, `%LOCALAPPDATA%\Techne\panel` (or `TECHNE_PANEL_DIR`). Write every
file under another name first and rename it, so nobody reads half a file. Files over 64 KB are
ignored.

| File | Written by | Content |
|---|---|---|
| `presence.json` | the panel, every few seconds while open | `{"panel": "name", "t": <epoch s>}`. Older than 20 s means no panel. |
| `hold.json` | the panel | `{"state": "run" \| "pause" \| "stop", "t": <epoch s>, "note": "..."}` |
| `out/<id>.json` | the tools | a question or note: `{"id", "kind", "t", "expires", ...}` |
| `in/<id>.json` | the panel | the answer: `{"id", "answer", "t", "pick"?, "note"?}` |
| `progress.json` | the tools, while a long tool works through its parts | `{"tool", "done", "total", "say", "t", "pid"}`, at most five times a second; removed when the call ends. `finish_sketches`, `name_and_sort`, `make_parametric` and `check_part` write it. |

Kinds in `out`:

- `ask`: `question`, `choices` (buttons), `pick` (`face`, `edge`, `vertex`, `feature`, `any` or
  null). Answer with `answer` (the button, or free text) and, for a pick, `pick`: what the person
  clicked, ideally with a `spec` such as `{"face_at": [x, y, z]}` (mm).
- `approve`: `tool`, `args`, `question`. Answer `"allow"` or `"deny"` (with an optional `note`).
- `show`: `title`, `text`, `items`. No answer.

The tools remove both files once a question is answered or expires.

## Holding

- **pause**: every tool that touches SolidWorks waits (up to 10 minutes, then it says so).
- **stop**: those tools refuse at once with a message telling the AI to stop and wait for the
  person. The panel sets `run` again when the person resumes or writes their next message.
- Tools that only read or record (`get_status`, `get_selection`, `record_observation`,
  `telemetry_summary`, `job_status`, `ask_user`, `show_user`, `solidworks_session`, `api_lookup`)
  are never held.

With a panel open, `delete_feature`, `delete_component`, `delete_mate`, `delete_equation`,
`restore_checkpoint`, `undo_steps` and `undo_to` wait for the person's OK.

## Steps

Every call's line in `%LOCALAPPDATA%\Techne\telemetry.jsonl` has `say` (one plain sentence) and,
for a part, `changes`: `{"doc", "added": [{id, name, type}], "removed": [...], "renamed": [{id,
from, to}], "equations_before": [...], "equations_after": [...]}`. Features are matched by their
SolidWorks feature id, so a rename is a rename. `undo_steps` and `undo_to` reverse steps from
these records; an undo line lists the call ids it reversed in `undid`.

## Running a tool without an AI

```
solidworks-mcp call get_selection
solidworks-mcp call undo_steps "{\"count\": 1}"
solidworks-mcp call name_and_sort @options.json
```

Prints the result as JSON. Exit code 0 when it is ok. `solidworks-mcp tools` prints every tool with
its description and input schema, for a panel that builds a form for any tool.
