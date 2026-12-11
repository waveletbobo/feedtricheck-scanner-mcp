# Can AI assistants read your online store? A five-minute self-check

AI assistants and search engines can only recommend stores they can read.
Run these five checks on your own storefront before you spend anything on ads.

## 1. Read your store with JavaScript off

Open your homepage and a product page with JavaScript disabled, or fetch them
with `curl`. If the product name, price, and availability disappear, a crawler
that does not run your scripts sees an empty shelf.

```bash
curl -s https://your-store.example/products/example | grep -i "<title>"
```

## 2. Check structured data on product pages

Look for `application/ld+json` blocks that carry the product name, price,
currency, and availability. Missing or stale values are worse than none:
an assistant may quote a price you no longer charge.

## 3. Confirm robots rules and the sitemap

Your `robots.txt` should not block the pages you want recommended, and it
should point to a sitemap that lists current product URLs, not deleted ones.

## 4. Read your titles and descriptions as a stranger

Each product page needs a title and description that say what the item is,
who it is for, and what it costs. Keyword piles and duplicated titles give
an assistant nothing solid to quote.

## 5. Add an llms.txt summary

A short plain-text file at `/llms.txt` that names your store, your main
categories, and your key policies gives AI tools a clean summary to read
instead of guessing from navigation menus.

## Check your store item by item

Want the same checks run for you? Run the free item-by-item store check,
no signup:

https://gate.wuqiongzhiwai.com/store-score?utm_source=github&utm_medium=distribution&utm_campaign=20261210&utm_content=selfcheck&ref=github

Fix the first failing item, then run the check again and compare item by item.
One readable product page beats a redesign nobody can crawl.
