# Product review

A page can load successfully and show the wrong size, seller or product. Keep three questions separate when reviewing a catalog.

| Question | Evidence to inspect |
| --- | --- |
| Did the requested page load? | `stop`, `pages`, redirects and `acquisition_failure` |
| Does this offer belong to the requested item? | Selected variant, seller SKU, GTIN, canonical URL and `product_hold` |
| Which values agree with an independent source? | `product_evidence`, a saved snapshot and a reference captured at the same time |

## Capture a single product

Set `PRODUCT_URL` to a public product page you can read. This example requests three fields. Keep identifiers as strings so leading zeros survive.

```sh
magic-scraper scrape "$PRODUCT_URL" --render off \
  --want sku --want price --want availability \
  --capture-replay --save-failure --strict
```

When you already know the item's barcode, add `--expected-gtin` with the complete digits including the check digit. A seller SKU is specific to a catalog. A shared brand, similar title or nearby price cannot establish that two offers are the same item.

Inspect the returned sections before reading them. A held result can have `review_records` instead of `records`. Keep held rows out of published output.

```sh
magic-scraper read RUN_ID
magic-scraper read RUN_ID --section product_evidence --verify-full
```

## Replay the extraction

If `replay.status` is `saved`, repeat extraction on the saved HTML without a new request.

```sh
magic-scraper read RUN_ID --replay
```

An `unchanged` result means the saved input produced the same output. The price could still be stale or the source could have advertised a different variant. HTML snapshots can contain private material. Store them with the same care as the original page.

## Compare against an independent reference

```sh
magic-scraper read RUN_ID --review-task
```

The task includes requested and observed URLs, page title, run ID and snapshot hash. It leaves out the scraper's predictions. Check the URL for sensitive data before sharing a task.

Ask a reviewer to identify the selected item independently, or use a time-matched merchant feed. Save a reference like this one to `runs/reference.json`. Replace both placeholders with values from the task's `data` object and use your own observations for the remaining fields.

```json
{
  "run_id": "<32 lowercase hex digits>",
  "snapshot_sha256": "<64 lowercase hex digits>",
  "source": "reviewer",
  "judgment": "same",
  "sku": "00427",
  "price": "18.50",
  "currency": "USD",
  "availability": "InStock"
}
```

```sh
magic-scraper read RUN_ID --product-reference runs/reference.json
```

The [reference schema](../magic_scraper/offer_review.py) accepts `same`, `different`, `redirect`, `non_product` and `uncertain`. Omit fields you cannot independently check. Examine both `status` and the individual field decisions. A review leaves the original record and any hold in place.

## Measure quality

Report the attempted URL count and the number of exact products reached. Count field matches against independently checked values, and report unknown fields alongside them. Track missing pages, refusals, timeouts and unresolved identities separately so a change in site availability is visible. Never turn an unknown field into a correct prediction.
