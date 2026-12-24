# Static API request values

Version 3.0.0a51 resolves bounded local JavaScript values when discovering fetch and XHR calls. A request such as this now identifies POST and its declared JSON body fields:

```js
const options = {method: "POST", body: '{"operation":"read_report"}'};
fetch("/api/report", options);
```

Object property reads such as `xhr.open(options.method, "/api/report")` also retain the method. Block and function bindings are separate, so a nested declaration does not overwrite an outer request's method or URL. Parameters and declarations that shadow an outer name prevent using the wrong binding.

The scanner does not execute JavaScript. Unknown options, recognized reassignments or object escapes, getters, spreads, mutable object aliases, `with` and direct `eval` require runtime evidence. These cases retain an unresolved method rather than inventing GET. The resource frontier and automatic API compiler already defer unresolved operations.

This is bounded syntax/value analysis, not a complete JavaScript interpreter or a proof of runtime behavior. Dynamic builders, unmodeled aliasing and host behavior still require browser observations. Actual capture retains request identity and method/body evidence; existing explicit read contracts govern POST execution.

The change was prompted by a real acquisition check. A POST NDJSON response was captured correctly, but an unresolved options variable produced a speculative GET candidate and an extra file download. The corrected large-fixture workflow captures 10,003 records, follows its stream-only CSV link and issues one POST with no GET to that endpoint. Independently declared or observed GET resources remain eligible for discovery; this is not global cross-stage request deduplication.

Primary references: [ECMAScript environment records](https://tc39.es/ecma262/multipage/executable-code-and-execution-contexts.html#sec-environment-records) and [Fetch request construction](https://fetch.spec.whatwg.org/#dom-request).
