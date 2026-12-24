# Magic Scraper guides

[Install and try the offline example](../README.md#try-it-offline) · [CLI](CLI.md) · [MCP](KEYCHAIN.md) · [Example files](../examples/) · [Contributing](../CONTRIBUTING.md)

## From a page to a dataset

| Goal | Guides |
| --- | --- |
| Extract rows, follow pagination and check totals | [Page extraction](CLI.md#extract-and-check-records) · [Quality checks](KEYCHAIN.md#check-record-quality) · [Product review](PRODUCTS.md) |
| Understand what the site publishes | [Site maps](CLI.md#map-a-site-and-discover-apis) · [JavaScript values](STATIC-API-VALUES.md) · [OpenAPI](OPENAPI-DISCOVERY.md) · [Response links](RESPONSE-LINKS.md) |
| Investigate moved or missing URLs | [Resolution](CLI.md#recover-a-moved-resource) · [Error responses](ERROR-LINK-RECOVERY.md) |
| Collect many resources and resume later | [Acquisition](ACQUISITION.md) · [Resource discovery](RESOURCE-FRONTIER.md) · [Associated files](ASSOCIATED-RESOURCES.md) |
| Read APIs and exports | [Collection recipes](COLLECTION.md) · [POST and GraphQL](POST-GRAPHQL.md) · [Captured requests](CAPTURES.md) · [Background exports](EXPORTS.md) |
| Compare two collections | [Reconciliation](RECONCILIATION.md) · [Coverage](EXTRACTION-COVERAGE.md) · [Local replay](LOCAL-REPLAY.md) |

## Browsers and sessions

- **Navigation** · [Rendering setup](CLI.md#browser-rendering) · [Exploration](EXPLORATION.md) · [Tabs and frames](UI-TARGETS.md) · [Field discovery](access-discovery.md)
- **Authorized sessions** · [Profiles](SESSIONS.md) · [Native access](NATIVE-ACCESS.md) · [Renewal](BROWSER-RENEWAL.md) · [Local data](../SECURITY.md#local-data)
- **Downloads** · [Browser exports](BROWSER-FILES.md) · [HTTP downloads](NATIVE-DOWNLOADS.md) · [Form responses](ORDINARY-RESPONSES.md) · [Content checks](BROWSER-CONTENT.md)
- **Visual data** · [Image and SVG regions](RENDERED-REGIONS.md) · [Canvas and OCR](VISUAL-CAPTURE.md)

## Files and streams

- **Acquisition** · [Files](FILES.md) · [Hugging Face](HUB.md) · [Replay after session expiry](NATIVE-REPLAY.md)
- **Formats** · [CSV and TSV](DELIMITED.md) · [JSON](JSON-DOCUMENTS.md) · [JSON Lines](JSONLINES.md) · [Spreadsheets](SPREADSHEETS.md) · [Parquet](PARQUET.md) · [PDF](DOCUMENTS.md)
- **Containers** · [ZIP](ARCHIVES.md) · [gzip](GZIP.md) · [TAR](TAR.md)
- **Live data** · [SSE and WebSocket](EVENTS.md) · [Fetch and XHR](FETCH-STREAMS.md) · [Line streams](LINE-STREAMS.md) · [Observed APIs](STREAM-API-DISCOVERY.md) · [AsyncAPI](EVENT-CONTRACTS.md)

## Data platforms

- **ArcGIS** · [Layers](ARCGIS.md) · [Relationships](RELATIONSHIPS.md) · [Attachments](BULK-ATTACHMENTS.md)
- **Tableau** · [Workbooks](TABLEAU.md) · [Access](TABLEAU-ACCESS.md) · [Acquisition](TABLEAU-ACQUISITION.md) · [Batches](BATCHES.md) · [Dependent filters](DEPENDENT-PATHS.md) · [Adaptive collection](ADAPTIVE.md)
- **Public catalogs** · [Socrata](SOCRATA.md) · [Book and journal metadata](KEYCHAIN.md#public-book-and-journal-metadata)

## Implementation notes

Historical observations describe the sites and software at the time of each experiment. Use them to understand edge cases. Recheck the current source before relying on a count.

[Attachment inventory](BULK-ATTACHMENT-INVENTORY-PLAN.md) · [Tableau and PDF payloads](PAYLOAD-TABLEAU-PDF.md) · [California workbook](CALIFORNIA-TABLEAU.md) · [Dialogs](DIALOG-DISCOVERY-a61.md) · [Parameter changes](CALIFORNIA-DISCOVERY-a62.md) · [Field verification](FIELD-DISCOVERY-a63.md)
