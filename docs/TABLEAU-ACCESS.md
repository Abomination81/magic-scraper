# Tableau credentials and verified renewal

V3 supports a captured, request-scoped HTTP header binding for a published Tableau view, as well as existing browser cookies/storage. A scoped profile's exact view binding is selected automatically; a recipe can pin its opaque `access_binding` explicitly. Inspection carries that binding into the API catalog, and recipe compilation preserves it.

The contract includes the profile identity and original view URL. It permits the selected workbook/site/view, recognized embedding parameters, successful bootstrap sessions, and the existing enumerated reader and in-session filter/parameter commands. Runtime session IDs stay out of durable job identity and exported evidence. Another view, unknown session or write command cannot inherit the binding. Versioned runtime assets remain ordinary browser requests without injected source headers. Credentialed requests use one-hop delivery: a redirect stops the read instead of forwarding the binding.

## Verify data access

Declare a `SessionProbe` with `response_kind: "tableau"` and the exact `tableau` selection used by the recipe. This opens the publisher's Embedding API reader, checks its counts, reads up to 25 rows, checks data kind/columns and confirms the selected state. It releases the reader afterward. A login page or visible dashboard alone does not pass this probe. Empty readers require an explicit `min_records: 0`.

```json
{
  "url": "https://your-server.example/t/Team/views/Workbook/View",
  "response_kind": "tableau",
  "min_records": 1,
  "tableau": {
    "mode": "summary",
    "worksheet": "Records",
    "filters": [{"field": "Region", "values": ["North"]}]
  }
}
```

Use the existing `prepare-session --probes ...` CLI or `prepare_access_profile` MCP tool. The public `examples/session-probes-tableau.json` illustrates the shape; private sites need their own preparation URL/readiness selector and data selection. Secrets stay in the existing private profile, never in the example, recipe or probe. The legacy receipt field `http_access_verified` also covers these independently verified SDK reads; each probe receipt identifies its actual browser engine, source count, sample count, selection hash and response hash.

## Resume after expiry

Supply `session_repair` in `HarvestRequest`, or `--session-repair preparation.json` to `harvest`. It must use the same profile, host scope, robots policy and a Tableau probe matching both the original view and exact data selection. Generic HTTP probes cannot substitute for that reader check. Header renewal and cookie renewal both preserve the original job identity.

An observed bound 401/403 becomes an operation-scoped repair reason. The collector releases its profile lease, prepares and verifies a candidate session, then reopens a reader and compares every committed page before appending. It still performs the independent reader verification pass before declaring completion. A changed committed row stops the job. Failed preparation preserves the prior profile and failure gates. Origin cooldowns and the shared request/byte/page/time budgets remain effective; a 429 does not trigger credential renewal.

`job.json` retains `metrics.native_access`, reader replay counts and sanitized browser failures. `session-repair.json` retains bounded renewal receipts. Repeat the same request/output directory to resume. Completed jobs validate their stored rows and reuse without network requests.

## Scope and limits

This supports observed headers and browser state. It does not generate connected-app JWTs, obtain trusted tickets, grant Tableau permissions or solve interactive login challenges. The publisher's SDK and server must support the selected data-reader interface. Underlying/logical data limits still apply. Only observed supported wire paths receive the binding; new publisher variants can stop with an explicit scope error.

Browser accounting measures response bodies after transfer and separately caps serialized SDK results; it is not a hard wire-byte or process-memory quota. Profiles keep their existing private plaintext filesystem storage. A verified sample proves selected reader access, not complete acquisition; only the completed collection's reconciliation establishes its measured coverage. Automatic Tableau inventory scheduling in the general acquisition pipeline remains separate work.

Primary references: [Tableau data readers](https://help.tableau.com/current/api/embedding_api/en-us/reference/interfaces/DataTableReader.html), [embedding authentication](https://help.tableau.com/current/api/embedding_api/en-us/docs/embedding_api_auth.html), and [official reader example](https://github.com/tableau/embedding-api-v3-samples/blob/main/getDataTableReader.html).
