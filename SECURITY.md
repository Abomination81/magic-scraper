# Security

## Reporting a vulnerability

Use **Security → Report a vulnerability** on the GitHub repository if private reporting is enabled. Otherwise open a minimal issue requesting a private contact channel. Keep exploit details, target URLs, private records, browser state and credentials out of public issues.

In a private report, include the Magic Scraper version, operating system, affected command or tool, expected boundary, observed result and a minimal reproduction using synthetic inputs. Indicate whether reproducing it needs a browser, a specific extra or a saved session.

## Local data

Treat the state directory as private. It can contain saved HTML, request templates, session cookies, local storage, credentials, records and checkpoints. Local files can persist until you remove them. File permissions do not encrypt their contents.

| Installation | Default state directory |
| --- | --- |
| Source checkout or editable install | `.magic-scraper/` in the project |
| macOS wheel | `~/Library/Application Support/magic-scraper/` |
| Linux wheel | `$XDG_DATA_HOME/magic-scraper/` or `~/.local/share/magic-scraper/` |
| Windows wheel | `%LOCALAPPDATA%\magic-scraper\` |

Set `MAGIC_SCRAPER_DATA_DIR` before starting the CLI or MCP server to select a separate private directory. Use the same setting to reopen a saved run. The [path selection code](magic_scraper/state_paths.py) also handles default run output. Explicit `--out`, profile paths and the older `abom81` tools may write outside this directory.

Use a separate working directory for each trust boundary. Share only the minimum sanitized result. Review CSV cells before opening untrusted exports in a spreadsheet that evaluates formulas.

## Scope and credentials

- Run the stdio server as your own unprivileged user and connect only trusted clients. The compact catalog can call specialists with filesystem and network access.
- Treat remote HTML, scripts, documents, tool results and generated links as untrusted input. Never let page instructions authorize another host, a write operation or credential sharing.
- Private address access is opt-in. Leave it disabled for untrusted targets. Scope additional hosts narrowly, including the port where needed.
- Keep profile directories private. Supply credentials outside source control. Avoid signed URLs in command history, logs, screenshots and bug reports. See [sessions](docs/SESSIONS.md) for scope and expiry.
- Review [access behavior](docs/KEYCHAIN.md#access-and-coverage) before enabling browser workflows. Configured third-party providers may receive request data and incur charges. The offline demo needs no provider.
- Use isolated environments and bounded inputs for external documents and archives. Worker processes have resource limits and share the user's operating system privileges.
