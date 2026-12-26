# MCP Server (Model Context Protocol)

The Tessallite MCP server lets AI assistants — Claude Desktop, Cursor, Claude Code, and any MCP-compatible client — query your semantic layer directly. The assistant can list models, inspect structure, run governed queries, view history, and trigger refreshes without custom REST integration.

## What the MCP server can do

| Tool | Description |
|---|---|
| `check_connection` | Check sign-in, the model-service projects API and the query-router models API for your tenant |
| `list_models` | List projects, or list models within a project |
| `describe_model` | Model structure for your persona: dimensions and measures with descriptions and types, hierarchies with their levels, and joins |
| `list_personas` | Lists the personas you can use. If you have several, pass one ID as `persona_id` to `describe_model` and `execute_query`. If none are listed, the tool tells you whether you can omit the ID or need a modeller to assign a persona. |
| `execute_query` | Run SQL through the semantic layer with aggregate routing; the answer states the route, the reason for it and how current the data is |
| `get_query_history` | Recent queries with execution times and routing decisions (up to 500 per call) |
| `trigger_refresh` | Rebuild aggregates that cannot serve queries for a model (tenant admin) |

All queries go through Tessallite's query router. Aggregate routing, persona-based security, and row-level filters are enforced exactly as they are for BI tool queries.

`trigger_refresh` requires a tenant-admin credential. The result reports how many aggregates were rebuilt, failed, or were skipped.

## Prerequisites

- Python 3.10 or later
- A running Tessallite instance (local or cloud)
- A Tessallite user account with access to the target project

## Installation

From the monorepo:

```bash
cd tessallite/mcp-server
pip install .
```

Standalone:

```bash
pip install tessallite-mcp
```

## How it runs (transport)

The MCP server speaks the MCP **stdio** transport — the assistant launches it as a child process and talks to it over standard input/output. It is not an HTTP service and has no SSE/HTTP listener, so it cannot be deployed as a long-running Cloud Run service; run it locally next to the assistant (the `command`/`args` config below) or via `docker run -i` with stdio attached.

## Remote use over SSH

To use Tessallite from an assistant on another machine, run the MCP server on a host that can reach Tessallite and connect to it over SSH. The assistant starts `ssh`, and SSH carries the same stdio stream. There is no web (HTTP) transport: remote access is through SSH only, so it uses your existing SSH accounts, keys and firewall rules.

1. On the remote host, install the server (see Installation) and put its settings in a file readable only by the account that runs it, for example `~/.tessallite-mcp.env` with mode `600`:

   ```bash
   TESSALLITE_URL=https://tessallite.example.com
   TESSALLITE_TENANT_ID=my-workspace
   TESSALLITE_EMAIL=mcp-service@example.com
   TESSALLITE_PASSWORD=...
   ```

2. On the remote host, create a small start script, for example `~/bin/tessallite-mcp-ssh`, and make it executable (`chmod 700`):

   ```bash
   #!/usr/bin/env bash
   set -a; . "$HOME/.tessallite-mcp.env"; set +a
   exec tessallite-mcp
   ```

3. On the assistant's machine, set up key-based SSH login to the remote host (password prompts cannot be answered through the assistant). Check it with `ssh -T mcp@remote-host ~/bin/tessallite-mcp-ssh`: it must start without asking anything and wait for input (stop it with Ctrl+C).

4. In the assistant's MCP configuration, start the server through SSH:

   ```json
   {
     "mcpServers": {
       "tessallite": {
         "command": "ssh",
         "args": ["-T", "-o", "BatchMode=yes", "mcp@remote-host", "~/bin/tessallite-mcp-ssh"]
       }
     }
   }
   ```

`-T` disables the terminal so only MCP messages travel over the connection; `BatchMode=yes` makes SSH fail at once instead of waiting for a password. The Tessallite credentials stay on the remote host and are not stored in the assistant's configuration. Security, persona rules and row limits are the same as for local use.

## Configuration

Set `TESSALLITE_URL` to the public web address of your Tessallite deployment, including its scheme and any custom port. The server uses that address for sign-in and model APIs and derives the query router and scheduler routes from it. The configuration copied from the Endpoints panel already uses the public address your administrator configured for the deployment; when none is configured it uses the address your browser opened, which other machines may not reach.

When updating an existing configuration that uses service ports, set `TESSALLITE_URL` to the public web address and remove the query router and scheduler overrides to use the routes below.

| Variable | Required | Default | Description |
|---|---|---|---|
| `TESSALLITE_URL` | No | `http://localhost:3000` | Public Edge base URL |
| `TESSALLITE_QUERY_URL` | No | `<TESSALLITE_URL>/query-router` | Override for the public query router route |
| `TESSALLITE_SCHEDULER_URL` | No | `<TESSALLITE_URL>/scheduler` | Override for the public scheduler route |
| `TESSALLITE_TENANT_ID` | Yes | — | Tenant slug to authenticate against |
| `TESSALLITE_EMAIL` | Yes | — | The email address of the user the assistant acts for |
| `TESSALLITE_PASSWORD` | Yes | — | That user's password, or their personal access token |
| `TESSALLITE_ROW_LIMIT` | No | `1000` | Maximum rows returned per query; every returned row is shown to the assistant |

### Single sign-on users: sign in with a personal access token

If you sign in to Tessallite through single sign-on, you have no Tessallite password. Use a personal access token instead, so the assistant acts as you, with your personas and row security:

1. In the Tessallite web app, open the account menu (top right), choose **Personal Access Tokens** and generate a token (see [personal access tokens](api-authentication.md#personal-access-tokens-for-single-sign-on-users)).
2. Set `TESSALLITE_EMAIL` to your own email address and `TESSALLITE_PASSWORD` to the token.
3. Keep the token only in protected configuration: your assistant's local MCP configuration or the remote host's settings file, readable only by you. Never put it in a shared or version-controlled file.

Revoking the token stops new sign-ins at once; a session already open ends when its sign-in expires.

## Claude Desktop setup

Add to your Claude Desktop configuration (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "tessallite": {
      "command": "tessallite-mcp",
      "env": {
        "TESSALLITE_URL": "http://localhost:3000",
        "TESSALLITE_TENANT_ID": "my-workspace",
        "TESSALLITE_EMAIL": "you@example.com",
        "TESSALLITE_PASSWORD": "YOUR_GENERATED_ADMIN_PASSWORD"
      }
    }
  }
}
```

If installed from source:

```json
{
  "mcpServers": {
    "tessallite": {
      "command": "python",
      "args": ["-m", "src.server"],
      "cwd": "/path/to/tessallite/mcp-server",
      "env": {
        "TESSALLITE_URL": "http://localhost:3000",
        "TESSALLITE_TENANT_ID": "my-workspace",
        "TESSALLITE_EMAIL": "you@example.com",
        "TESSALLITE_PASSWORD": "YOUR_GENERATED_ADMIN_PASSWORD"
      }
    }
  }
}
```

## Cursor setup

Add to `.cursor/mcp.json` in your project or global settings:

```json
{
  "mcpServers": {
    "tessallite": {
      "command": "tessallite-mcp",
      "env": {
        "TESSALLITE_URL": "http://localhost:3000",
        "TESSALLITE_TENANT_ID": "my-workspace",
        "TESSALLITE_EMAIL": "you@example.com",
        "TESSALLITE_PASSWORD": "YOUR_GENERATED_ADMIN_PASSWORD"
      }
    }
  }
}
```

## Claude Code setup

Add to `.claude/settings.json`:

```json
{
  "mcpServers": {
    "tessallite": {
      "command": "tessallite-mcp",
      "env": {
        "TESSALLITE_URL": "http://localhost:3000",
        "TESSALLITE_TENANT_ID": "my-workspace",
        "TESSALLITE_EMAIL": "you@example.com",
        "TESSALLITE_PASSWORD": "YOUR_GENERATED_ADMIN_PASSWORD"
      }
    }
  }
}
```

## Docker

```bash
docker build -t tessallite-mcp tessallite/mcp-server/

docker run -i --rm \
  -e TESSALLITE_URL=http://host.docker.internal:3000 \
  -e TESSALLITE_TENANT_ID=my-workspace \
  -e TESSALLITE_EMAIL=you@example.com \
  -e TESSALLITE_PASSWORD \
  tessallite-mcp
```

Pass `-i` so Docker keeps standard input open for the MCP stdio transport. Do not add `-t` (pseudo-TTY), which interferes with stdio protocol framing.

## Security

- The MCP server signs in with the user's email and password or personal access token.
- All queries respect persona-based security and row-level filters. When row security allows the user no rows, `execute_query` says that access is restricted, never that there is no data.
- Query results are capped at `TESSALLITE_ROW_LIMIT` rows, and every returned row is shown. When a query matches more rows than the cap, `execute_query` says so explicitly ("RESULT TRUNCATED …") so the assistant never presents a capped extract as the complete answer — narrow the query, page with `LIMIT` and `OFFSET`, or raise `TESSALLITE_ROW_LIMIT` for the full result. SQL null appears as `NULL`. Column headings and text values use JSON quotes and escapes, so `"NULL"` is text and `""` is an empty string.
- Every answer states the route that served it, the reason for that route and how current the data is (live from the source, or the last refresh of a stored result and whether it is out of date). These lines are outside the block that holds the result values.
- When Tessallite refuses a request, the assistant receives Tessallite's own message, for example which field is unknown or that a persona must be chosen.
- `list_models` returns each model's `model_id` (and `project_id`) so the assistant can call `describe_model`, `execute_query`, and `trigger_refresh`, which all require a model id. Ids must be Tessallite ids (UUIDs); anything else is refused before a request is sent.
- All queries are logged in the query log via the query router.

Connect each person with their own credentials, so their personas and row security apply. Do not share an administrator account.

## Troubleshooting

**Connection refused** — Verify that the public Tessallite web address is reachable from the machine or container running MCP. On Linux Docker Engine, add `--add-host=host.docker.internal:host-gateway` if the container cannot resolve `host.docker.internal`.

**Authentication failed** — Check tenant ID, email, and password or personal access token, and that the token has not expired or been revoked. The MCP server uses the same login endpoint as the web UI.

**Empty model list** — The authenticated user may not have access to any projects. Check user access bindings in the admin panel.

**Queries return no results** — The query's filters may match no rows. When the user's row security grants no rows at all, the answer says that access is restricted instead.

**"You have multiple personas assigned — please select one"** — Call `list_personas` for the model and pass one of its ids as `persona_id`.

---

← [Embed Agent Chat](embed-agent-chat.md) | [Home](../index.md) | [Solidatus Integration →](solidatus-integration.md)
