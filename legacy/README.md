# Parts from the old app

Nothing here runs. These are pieces of the first version that the rebuild will reuse.
Each one moves into `lumin/` in the step shown, and this folder is then deleted.

| Folder | Used in |
|---|---|
| `scrapers/`, `config.py` | Step 2, newsroom |
| `agent/` (prompts, email template) | Steps 2 to 4 |
| `api/`, `static/` | Step 5, website |

The parts that were removed (`runner.py`, the old database code, the Render files) are in git history.
