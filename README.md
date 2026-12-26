# SaaS Pricing & Changelog Monitor

**Run it on Apify Store:** [SaaS Pricing & Changelog Monitor](https://apify.com/unbiased_merganser/apify-saas-pricing-changelog-monitor). Start a run in the browser, schedule it weekly, or call it from the Apify API.

Track **public SaaS pricing pages and changelogs** and get structured results: pricing tiers, a page fingerprint, recent changelog entries, and clear change flags when compared with a previous snapshot. Uses lightweight HTTP requests only, so runs are fast and inexpensive. No browser, no paid proxies, and no API keys required.

Built by **Mawlii Digital**. Questions or custom monitoring requests: **J.A. Miller**, [contact@mawlii.com](mailto:contact@mawlii.com).

## What this Actor does

- Fetches each URL over HTTP with retries and a graceful fallback when a site refuses the default client signature.
- Extracts **pricing tiers**: `plan_name`, `price_monthly`, `price_annual`, `currency`, `billing_note`, `cta_text`. It reads visible plan cards first and fills gaps from structured schema.org offer data.
- Extracts **recent changelog entries**: `date`, `title`, `summary`, `url`, using the page's changelog feed when available, then entry blocks, dates, and headings.
- Computes a stable **page hash** (SHA-256 of visible text, ignoring scripts and styles) and a **pricing hash**.
- Compares against an optional **previous snapshot** to flag page changes, pricing changes (plan added, removed, or repriced), and new changelog entries.
- Records failed pages with the HTTP status or error instead of stopping the run.

## Use cases

- Competitive intelligence: watch competitor plan prices and packaging.
- Product marketing: track how peers announce launches and updates.
- Procurement and finance: spot price increases on tools you pay for.
- Newsletters and research: collect weekly product update roundups.
- Automated alerts: schedule daily or weekly runs and send changes to Slack, email, or Sheets through Apify integrations.

## Input

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `urls` | array | required | Public pricing or changelog page URLs. |
| `extractTiers` | boolean | `true` | Extract pricing tiers. |
| `extractChangelogItems` | boolean | `true` | Extract recent changelog entries. |
| `maxChangelogItems` | integer | `10` | Maximum changelog entries per page (1 to 50). |
| `previousSnapshotUrl` | string | empty | Optional URL of a previous dataset export from this Actor (JSON). |

Example input:

```json
{
  "urls": [
    "https://www.beehiiv.com/pricing",
    "https://github.com/pricing",
    "https://linear.app/changelog"
  ],
  "extractTiers": true,
  "extractChangelogItems": true
}
```

## Output

One dataset item per URL. See `sample_output.json` for real records captured from a live run.

```json
{
  "url": "https://buffer.com/pricing",
  "http_status": 200,
  "ok": true,
  "page_title": "Pricing | Buffer",
  "page_hash": "…",
  "pricing_hash": "…",
  "tiers": [
    {
      "plan_name": "Essentials",
      "price_monthly": 5,
      "price_annual": 60,
      "currency": "USD",
      "billing_note": "Per channel; Yearly billing option shown",
      "cta_text": "Start 14-day free trial"
    }
  ],
  "changelog_items": [],
  "changed_since_previous": null,
  "pricing_changed_since_previous": null,
  "tier_changes": [],
  "new_changelog_items": []
}
```

Field notes:

- `price_monthly` is the monthly price as displayed. When a page shows the monthly equivalent under yearly billing, `billing_note` says so.
- Custom or enterprise plans have `null` prices and `billing_note: "Custom pricing"`.
- Changelog pages return an empty `tiers` list, and pricing pages usually return an empty `changelog_items` list.
- Pages rendered only by JavaScript, or sites that block automated requests, may return no tiers or an error record. Those pages are not charged.

## Pricing

This Actor uses **pay-per-event** pricing: **$0.005 per URL monitored ($5.00 per 1,000 pages)**. Only pages fetched successfully are charged. Platform usage is included in the event price, and you can cap spending per run with the maximum cost setting in Apify Console.

| Event | Price |
| --- | --- |
| `page-monitored` | $0.005 per successfully fetched page |

## Run locally

```bash
pip install -r requirements.txt
mkdir -p storage/key_value_stores/default
cp INPUT.example.json storage/key_value_stores/default/INPUT.json
python -m src
```

Results are written to `storage/datasets/default/` and `sample_output.json`. Local runs never charge events. If the Apify SDK is not installed, the Actor falls back to a plain local mode that writes the same files.

## Responsible use

Monitor only public pages, respect each site's terms and robots directives, and keep schedules reasonable.

## Support

Need a site-specific parser or a custom change alert? Contact **J.A. Miller** at [contact@mawlii.com](mailto:contact@mawlii.com).

## Links

- Apify Store: [https://apify.com/unbiased_merganser/apify-saas-pricing-changelog-monitor](https://apify.com/unbiased_merganser/apify-saas-pricing-changelog-monitor)
- Support: J.A. Miller, Mawlii Digital, [contact@mawlii.com](mailto:contact@mawlii.com)
