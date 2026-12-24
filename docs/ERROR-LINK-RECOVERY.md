# Missing-resource recovery through API response Links

When a published OpenAPI response Link maps values from a 404 or 410 response to an ordinary GET, discovery can follow that relationship. The missing resource retains its actual status. Recovery accepts a replacement only after it passes publisher, identity/title and required populated-field checks. Multiple accepted replacements remain unresolved. A usable original keeps priority.

This works with HTTP crawling, API probes, browser captures, imported HAR recordings, the durable resource frontier and the standalone resolver. The response can arrive before its API description. Exact status, status ranges and default response declarations use the existing binding rules.

Use the existing `resolve`, `discover`, `apis`, `crawl-resources` and `acquire-site` commands. Enable `recover_links` on the durable frontier to record replacements. Supply the resource title or stable identity and required fields. See the [README](../README.md) for commands and [response evidence guide](RESPONSE-LINKS.md) for binding and retention details.

Scope, depth, robots, write-action checks, disabled probing, response limits and access gates still apply. Other error statuses do not supply replacement evidence. Challenge headers, recognized challenge/login HTML and truncated responses are excluded. Keep `requests_dir/openapi-exchanges` for replay; ordinary export bundles do not yet embed those files. Header-only responses seen before a contract retain the existing limitation.

The popup repair preserves already captured JSON when Chromium cannot supply optional response headers for a generated document. It records incomplete headers rather than losing the API operation. A Link needing an unavailable header remains unresolved.

See the [browser fixtures](../tests/test_error_link_browser.py) and [recovery rules](../tests/test_error_links.py) for reproducible cases.

This supports observed relationships and verified replacements. It does not guarantee recovery of every broken URL or discovery of every hidden endpoint.
