# Installing memgit in Cline

memgit is a local MCP server over stdio. It needs no API key, no account and no configuration file of its own. It creates its memory store the first time a tool is called.

## Requirements

Python 3.11 or newer. Check with:

    python3 --version

## Step 1: install the package

    pip install memgit

If the system Python refuses a global install, use pipx instead:

    pipx install memgit

Confirm the command is on PATH:

    memgit --version

## Step 2: add the server to Cline

Open the Cline MCP settings file. In the VS Code extension, open the MCP Servers panel, choose the Configure tab and click Configure MCP Servers. In the Cline CLI the file is ~/.cline/data/settings/cline_mcp_settings.json.

Add this entry under mcpServers, keeping any servers already there:

    {
      "mcpServers": {
        "memgit": {
          "command": "memgit",
          "args": ["serve"],
          "disabled": false,
          "autoApprove": []
        }
      }
    }

If memgit is not on the PATH that Cline sees, replace "memgit" in command with the full path printed by:

    which memgit

## Alternative: run through npx

When Node 18 or newer and Python 3.11 or newer are both installed, this entry works without Step 1. The first start installs memgit into its own environment.

    {
      "mcpServers": {
        "memgit": {
          "command": "npx",
          "args": ["-y", "memgit-mcp"],
          "disabled": false,
          "autoApprove": []
        }
      }
    }

## Step 3: check the server

Save the settings file. Cline should list the memgit server with eight tools: resume_session, search_memories, get_memory, list_memories, save_memory, verify_memory, forget_memory and get_checkpoint_log.

Call resume_session. On a new machine it returns an empty digest, which is expected. Then save one test memory with save_memory and find it again with search_memories.

## Where the memories live

The store is a directory on this machine. memgit picks ~/.claude/memgit-store when Claude Code is installed, then ~/.cursor/memgit-store or ~/.windsurf/memgit-store, and otherwise ~/.memgit-store. To choose a directory yourself, add an env block to the entry:

    "env": { "MEMGIT_STORE": "/absolute/path/to/store" }

## Optional

These steps are not needed for the server to work.

memgit init imports the memory Claude Code already keeps and offers to connect other AI tools on the machine. It asks questions in the terminal, so leave it for the user to run.

memgit cloud signup syncs the same memory to other machines, end-to-end encrypted. It is a paid feature with a 14-day free trial and needs a passphrase from the user, so an agent must not run it.
