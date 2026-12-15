# clickup-mcp-plus

Unofficial. Complements [ClickUp's official MCP server](https://help.clickup.com/hc/en-us/articles/33335772678423)
with the operations it does not offer.

`clickup-mcp-plus` is a small [Model Context Protocol](https://modelcontextprotocol.io) server that
calls the ClickUp REST API v2 with your personal API token. Run it next to the official server:
use the official one for everyday work, and this one for the gaps.

## Tools

| Tool | What it does |
|---|---|
| `get_sprint_points(task_id)` | Reads a task's Sprint Points and status. Read-only. |
| `set_sprint_points(task_id, points)` | Sets Sprint Points, then reads the task back and returns `verified`. On a rate limit (429) it waits for the reset (at most 30 seconds) and retries once. |
| `set_sprint_points_bulk(items)` | Sets Sprint Points on up to 20 tasks in one call, reading each back. |
| `get_checklists(task_id)` | Lists a task's checklists with their items and resolved state. Read-only. |
| `create_checklist(task_id, name, items=None)` | Creates a checklist, adds the items in order, reads the task back and returns `checklist_id`, `item_ids` and `verified`. |
| `update_checklist_item(checklist_id, item_id, resolved=None, name=None, task_id=None)` | Resolves, unresolves or renames an item and returns `verified`. |
| `delete_checklist_item(checklist_id, item_id, task_id=None)` | Deletes one item. |
| `delete_checklist(checklist_id, task_id=None)` | Deletes a checklist and all its items. |
| `find_member(query, limit=5)` | Finds workspace members by name, nickname, email or initials. Read-only. |
| `get_custom_fields(task_id)` | Lists a task's custom fields: id, name, type and current value, plus options (`{id, name}`) for dropdowns and labels, and the selected option for dropdowns. Read-only. |
| `set_custom_field(task_id, field_id, value)` | Sets a dropdown, labels, text, number or checkbox field (options by name or id), after checking the field is on the task; returns the previous value, then reads the task back and returns `verified`. |
| `clear_custom_field(task_id, field_id)` | Removes a custom field's value after checking the field is on the task, returns the previous value, then reads the task back and returns `verified`. |
| `get_task_lists(task_id)` | Shows every list a task is on: its home list and the other lists it was added to (for example a sprint list). Read-only. |
| `upload_attachment(task_id, path, filename=None)` | Uploads a local file (up to 1 GB, held in memory while it is sent, no upload ticket) as a task attachment, then reads the task back and returns `attachment_id`, `url` and `verified`. Only reads files inside `CLICKUP_UPLOAD_DIRS`. |
| `set_task_dates(task_id, start_date=None, due_date=None, restore_cascade=True)` | Sets a task's start and/or due date (`YYYY-MM-DD`, or `""` to clear). With `restore_cascade`, it snapshots every task date on the home list first, then sets back any task that "Reschedule dependencies" moved, and reports what moved and what was restored. Each restore re-reads the list, so a large cascade on a long list takes a while (about 60 requests and 30 seconds for 13 unrelated moves on 300 tasks). |
| `create_task_comment(task_id, text, notify_all=False)` | Posts a plain-text comment where `<@user_id>` becomes an @mention that notifies the person, stored the same way as a mention made in the app, then reads the comments back and returns `comment_id` and `verified`. Other `<@...>` text is refused. Ids must be workspace members; `find_member` gives them. |

Sprint Points is ClickUp's native points estimate (`PUT /api/v2/task/{id}` with `{"points": n}`).
It is not a custom field, so the official server's custom-field tools cannot set it.

`task_id` accepts a custom id (`ABC-123`) or a short id (`86abc1xyz`). `points` must be a JSON
number from 0.5 to 40 in whole or half steps; `true` or `"3"` is refused, not converted.

### Bulk estimation

`set_sprint_points_bulk` takes a list of `{"task_id": "ABC-123", "points": 3}` items, for an
estimation pass over a sprint:

- Every item is checked first, with the same rules as `set_sprint_points`. If any item is invalid
  (bad id, bad points, duplicate task), nothing is written: the result is
  `{"error": "validation_failed", "written": 0, "errors": [{index, task_id, error}]}`, one entry per
  invalid item.
- At most 20 items per call, which takes about 26 seconds. Split bigger estimation passes into
  several calls so each stays inside your client's tool timeout.
- Writes run one at a time, paced to about 92 requests per minute, under ClickUp's 100. On HTTP
  429 the server waits for `X-RateLimit-Reset` (at most 30 seconds) and retries once; if it is
  still limited, the remaining items are reported as not attempted. Each item can wait twice
  (write and read-back), so a call can take up to about 20 minutes when something else uses the
  same token. If your client times out, some tasks may already be written: run
  `get_sprint_points` or the same call again (writes are idempotent).
- The server handles one tool call at a time, so other calls wait while a bulk call runs.
- Each task is read back. The result lists `{task, requested, points, verified, error?}` per item
  and a `summary` of `{ok, verified_count, failed_count}`. A per-item `error` is an object with
  `error`, `stage` (`write`, `read_back`, `lookup` or `skipped`) and usually `detail`; `status` is
  the HTTP status when ClickUp answered, `0` for a network failure, and absent for skipped items.

### Checklists

The official server has no checklist tools. These use `POST /task/{id}/checklist`,
`POST|PUT|DELETE /checklist/{id}/checklist_item[/{item_id}]` and `DELETE /checklist/{id}`, and read
checklists from the task itself (`task.checklists[].items[]`).

Checklist and item endpoints do not take a task id, so pass the optional `task_id` to the update and
delete tools. With it, they first check the checklist (and item) are on that task and change
nothing if they are not, then verify by reading the task back. Without it, `update_checklist_item`
checks the checklist ClickUp returns from the update, and the delete tools return `verified: null`.

### Member lookup

`find_member` finds people by the name others actually use. A member whose ClickUp username is a
full name ("Kittipong Wongsakul") is found by a short name or nickname ("Kitti", or "KP" when the email is
`kp@...`) as long as it matches the username, a name token, the email local part or the initials. Matching is
case- and accent-insensitive. A query containing `@` is matched only against the whole username or email
address. Results are ranked exact > prefix > token prefix > initials > substring. Each result
has `id`, `username`, `email`, `initials` and `match` (the tier and the field that matched). The
member list comes from `GET /api/v2/team` for the configured workspace and is cached in-process
for 5 minutes.

### Custom fields

Dropdown custom fields cannot be cleared by setting an empty value: the API rejects it with
"Value must be an option index or uuid". `clear_custom_field` uses
`DELETE /api/v2/task/{id}/field/{field_id}` (Remove Custom Field Value) instead. Find the
`field_id` with `get_custom_fields`, which also lists each dropdown's and labels field's options
as `{id, name}`.

`clear_custom_field` reads the task first. A field that is not on the task is refused and nothing
is cleared; an already empty field is left alone. The result keeps `previous_value` and, for
dropdowns, `previous_option` (`{id, name}`), so a wrong clear can be undone with
`set_custom_field`. Then the task is read back and `verified` says whether the field is empty.

`set_custom_field` takes the value in the field's own shape:

| Field type | `value` |
|---|---|
| `drop_down` | an option name or id |
| `labels` | a list of option names or ids; it replaces the current labels |
| `short_text`, `text`, `url`, `email`, `phone` | a non-empty string |
| `number` | a number |
| `checkbox` | `true` or `false` |

An option id wins over an option name; names match case-insensitively with surrounding spaces
ignored, and a name that two options share is refused, so pass the id. Other field types
(people, tasks, dates, currency, ratings and so on) are refused. Like `clear_custom_field`
it reads the task first, refuses a field that is not on it, returns `previous_value` (and
`previous_option` for dropdowns), and sends nothing when the field already holds the value. The
read-back compares in ClickUp's own shapes: dropdowns come back as an option index and numbers as
strings.

## Requirements

- [uv](https://docs.astral.sh/uv/). The server is a single-file script with inline dependencies,
  so there is nothing to install.
- A ClickUp personal API token: ClickUp > Settings > Apps > API Token.

## Configuration

| Variable | Required | Purpose |
|---|---|---|
| `CLICKUP_API_TOKEN` | yes, unless `CLICKUP_ENV_FILE` is set | Your personal API token (`pk_...`). |
| `CLICKUP_ENV_FILE` | no | Path to a dotenv file that defines `CLICKUP_API_TOKEN`, so the token stays out of client config. `export`, quotes, a trailing `# comment` and a UTF-8 BOM are all accepted. |
| `CLICKUP_TEAM_ID` | no | Workspace id, used for custom task ids and `find_member`. If unset, the server uses the token's workspace when it has exactly one. |
| `CLICKUP_UPLOAD_DIRS` | for `upload_attachment` | Directories `upload_attachment` may read files from, separated by `:` (`;` on Windows). Unset means uploads are refused; a filesystem root (`/`) is not accepted. |
| `CLICKUP_TOOLSETS` | no | Comma-separated toolsets to register (for example `points,members`), or `all`. Default: `all`. See [Toolsets](#toolsets). |

### Toolsets

Every tool belongs to exactly one toolset, and the server registers only the toolsets you enable.
A client that does not need a group then does not pay for its tool descriptions in its context.

| Toolset | Tools |
|---|---|
| `points` | `get_sprint_points`, `set_sprint_points`, `set_sprint_points_bulk` |
| `checklists` | `get_checklists`, `create_checklist`, `update_checklist_item`, `delete_checklist_item`, `delete_checklist` |
| `members` | `find_member` |
| `fields` | `get_custom_fields`, `set_custom_field`, `clear_custom_field` |
| `lists` | `get_task_lists` |
| `attachments` | `upload_attachment` |
| `dates` | `set_task_dates` |
| `comments` | `create_task_comment` |

Set `CLICKUP_TOOLSETS=points` to load just that group, `points,members` for two, or `all` (the
default when unset) for everything. Names are case-insensitive. Unknown names are ignored with a
warning on stderr.

### Claude Code

```bash
claude mcp add clickup-mcp-plus \
  --env CLICKUP_ENV_FILE=$HOME/.config/clickup/.env \
  -- uv run --quiet --script /path/to/clickup-mcp-plus/server.py
```

### Claude Desktop, Cursor and other JSON clients

```json
{
  "mcpServers": {
    "clickup-mcp-plus": {
      "command": "uv",
      "args": ["run", "--quiet", "--script", "/path/to/clickup-mcp-plus/server.py"],
      "env": { "CLICKUP_ENV_FILE": "/path/to/.env" }
    }
  }
}
```

### OpenCode

```jsonc
"mcp": {
  "clickup-mcp-plus": {
    "type": "local",
    "command": ["uv", "run", "--quiet", "--script", "/path/to/clickup-mcp-plus/server.py"],
    "environment": { "CLICKUP_ENV_FILE": "/path/to/.env" }
  }
}
```

## Safety

- The token is read from the environment or the dotenv file only. It is never printed, logged,
  or returned in tool output.
- `upload_attachment` reads local files, so a prompt injection could try to upload a secret. It
  reads only regular files inside `CLICKUP_UPLOAD_DIRS` (symlinks are resolved first, and a file
  swapped after the check is refused) and refuses hidden files and anything in a hidden
  directory, such as `.env` or `.git/`. Point it at an evidence folder, not your home directory.
- `set_task_dates` guards only the task's home list (including tasks added to it from other
  lists): a dependent that is only on another list is not checked. Restoring uses the same API,
  so it needs edit access to the moved tasks. It sets back the most upstream moved task first
  and re-reads the list, expecting ClickUp to shift that task's dependents back too; anything
  still moved after that is set back one by one and reported.
- `create_task_comment` posts as you, and the people it mentions get a ClickUp notification
  (confirmed with a second account). Its mentions are stored the way the ClickUp app stores them;
  `verified` checks that storage from the read-back, not the notification itself. The comment is
  read back from the task's newest 25 comments.
- `set_sprint_points`, `set_sprint_points_bulk`, `create_checklist`, `update_checklist_item`,
  `upload_attachment`, `set_task_dates`, `create_task_comment` and `set_custom_field` write
  to ClickUp, and `delete_checklist_item`, `delete_checklist` and `clear_custom_field` delete
  data. Configure your client to ask before running them. In OpenCode, for example:
  `{ "action": "clickup-mcp-plus_set_sprint_points", "effect": "ask" }`, and the same for each of
  the other write tools.
- Writes are verified, so a silent failure shows up as `verified: false`: by reading the task
  back, or for checklist updates and deletes without `task_id`, from the update response (updates)
  or not at all (deletes return `verified: null`). When the write succeeds but the read-back
  fails, the result has `ok: true` and a `read_back_error` instead of `verified`.
- Errors come back as JSON, never as a crash: API errors as `{error, status, detail}` (`error` is ClickUp's `ECODE`, such as `ITEM_015`, when the response has one, otherwise `unknown`), and network
  failures (timeouts, dropped connections) as `{"error": "network", "status": 0, "detail": ...}`.
  Arguments of the wrong type (for example `points: true`) are refused by the MCP layer before the
  tool runs, as a tool error. If `create_checklist` fails while adding items, it returns
  `ok: false` with the `checklist_id`, the `item_ids` that landed and the `failed_item`.

## Development

The tests run offline: the ClickUp API is replaced by a fake, so no token or network is needed.

The dependencies live in the script header at the top of `server.py`, which `uv run --script`
reads. `requirements.txt` repeats them only so GitHub's dependency graph and Dependabot alerts
can see them; `tests/test_requirements.py` fails if the two lists differ.

`server.py` is only the entry point: it imports the tool modules, registers the enabled toolsets
and runs the server. Each toolset lives in its own module under `clickup_mcp_plus/`
(`points.py`, `checklists.py`, `members.py`, `fields.py`, `lists.py`, `attachments.py`,
`dates.py`, `comments.py`), sharing the REST helpers in `core.py` and the `@toolset`
registration machinery in `toolsets.py`.

```bash
uv run --no-project --with pytest --with "mcp>=1.22,<2" --with requests pytest -q tests/
```

`tests/conftest.py` provides a `fake_api` fixture. Register a response per request and the test
gets back every call the tool made:

```python
fake_api.on("GET", "/task/86abc1xyz", (200, {"id": "86abc1xyz", "points": 3}))
```

## Adding a tool

Each tool is a small function in its toolset's module under `clickup_mcp_plus/`, marked with
`@toolset("<group>")`, that calls `core._api()` or `core._read_task()`. Add it to the module for
its group — for a new group, create a module, import it in `server.py` and re-export the tool —
and add it to the Toolsets table above. Tools that write should read the result back and report
whether it landed. Add offline tests for it in `tests/`; `tests/test_toolsets.py` lists every
group's tools.

## License

[MIT](LICENSE)
