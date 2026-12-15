#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp>=1.22,<2",
#   "requests>=2.31",
# ]
# ///
"""clickup-mcp-plus: ClickUp operations the official ClickUp MCP server does not offer.

Talks to the ClickUp REST API v2 with a personal API token.

Configuration (environment variables):
  CLICKUP_API_TOKEN  Personal API token (pk_...). Required unless CLICKUP_ENV_FILE is set.
  CLICKUP_ENV_FILE   Optional path to a dotenv file that defines CLICKUP_API_TOKEN.
  CLICKUP_TEAM_ID    Optional workspace id, used for custom task ids (ABC-123) and
                     member lookup.
                     If unset, the server uses the token's workspace when it has exactly one.
  CLICKUP_TOOLSETS   Optional comma-separated tool groups to register (e.g. "points,members"),
                     or "all". If unset, all tools register.
  CLICKUP_UPLOAD_DIRS  Directories upload_attachment may read from, separated by the system path
                     separator (":" on macOS and Linux, ";" on Windows). If unset, uploads are
                     refused. A filesystem root ("/") is not accepted.

The token is never printed, logged, or returned in tool output.

Run: uv run --script server.py   (stdio transport)
"""

from __future__ import annotations

import os

from mcp.server.fastmcp import FastMCP

from clickup_mcp_plus import (core, points, checklists, members, fields, lists,
                              attachments, dates, comments)

# Re-exported for `import server` callers and tests; the live definitions are in the package.
from clickup_mcp_plus.core import (API, CUSTOM_ID_RE, SHORT_ID_RE, RATE_LIMIT_MAX_WAIT,
                                   _api, _api_retry, _err, _known_team_id, _rate_limit_wait,
                                   _read_task, _task_path, _team_id, _team_id_from, _token)
from clickup_mcp_plus.toolsets import DEFAULT_TOOLSETS, _TOOLSETS, _register_toolsets
from clickup_mcp_plus.points import (BULK_ITEM_INTERVAL, _points_error, _points_of,
                                     get_sprint_points, set_sprint_points, set_sprint_points_bulk)
from clickup_mcp_plus.checklists import (get_checklists, create_checklist, update_checklist_item,
                                         delete_checklist_item, delete_checklist)
from clickup_mcp_plus.members import find_member, _ApiError, _workspace_members, MEMBER_CACHE_TTL
from clickup_mcp_plus.fields import get_custom_fields, clear_custom_field, set_custom_field
from clickup_mcp_plus.lists import get_task_lists
from clickup_mcp_plus.attachments import (upload_attachment, _upload_source,
                                          UPLOAD_MAX_BYTES, UPLOAD_TIMEOUT)
from clickup_mcp_plus.dates import (set_task_dates, _user_tz, _day_ms, _ms_day, _moved,
                                    CASCADE_SETTLE_SECONDS, LIST_PAGE_SIZE)
from clickup_mcp_plus.comments import (create_task_comment, _comment_blocks, _resolved_tags,
                                       MENTION_RE, COMMENT_MAX_CHARS)

mcp = FastMCP("clickup-mcp-plus")


# Keep this the last statement before __main__: it registers the tools imported above.
_register_toolsets(mcp, os.getenv("CLICKUP_TOOLSETS"))


if __name__ == "__main__":
    mcp.run()
