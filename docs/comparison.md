# leanpage, Playwright, Selenium and Crawlee

[benchmarks/compare.py](https://github.com/NjProVk/leanpage/blob/main/benchmarks/compare.py)
loads the same page with each tool and measures the same four things. Anyone can run it, and
the "Compare" workflow runs it on a clean GitHub runner: Actions, Compare, Run workflow; the
table is in the run's summary.

```bash
pip install -e ".[http]" psutil playwright selenium "crawlee[playwright,beautifulsoup]"
python benchmarks/compare.py --pages 40 --concurrency 8
```

## The page

A local test page with a stylesheet, four images, a script, a slow third-party-style script
and data a script fetches, each answered after a small delay, all on loopback: the numbers
show what each tool waits for and costs, not the network.

## The measures

| | |
| --- | --- |
| start | launching the browser and loading the first page |
| one by one | the median of the loads, one at a time, in the started browser |
| pages/s, at once | the same number of loads, `concurrency` at a time |
| memory | the most the tool's processes held during the loads at once: PSS on Linux, USS elsewhere |

## Making it fair

- The browser tools run the Chrome that is installed: Playwright and Crawlee with
  `channel="chrome"`, Selenium through Selenium Manager, leanpage as it finds Chrome. The
  browsers are the same; only the tools differ.
- Every browser tool reads the page at `DOMContentLoaded`, as leanpage's fast mode does;
  Selenium with the `eager` page load strategy.
- leanpage's fast mode leaves out images, media, fonts and trackers. "Playwright, images
  blocked" leaves out the same resource types with a route, to show what blocking alone
  changes.
- Selenium drives one page per browser, so "at once" starts `concurrency` browsers: that is
  how Selenium scales, and what its memory shows.
- leanpage's raw and http mode do not render; they answer the same question as an HTTP
  crawler, and Crawlee's BeautifulSoupCrawler is their counterpart.
- Crawlee is timed by whole runs of its crawler, which include its own start; its "one by
  one" is a run at concurrency 1 divided by the number of pages.

## Results

The table from the latest run of the workflow goes here, with the date, the runner and the
versions of the tools.
