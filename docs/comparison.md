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

The "Compare" workflow for leanpage 0.10.0 on 2026-12-10, GitHub's ubuntu-latest runner, 40
loads per tool and 8 at once: Playwright 1.66.0, Selenium 4.55.0, Crawlee 1.11.5, Scrapling
0.5.3, Crawl4AI 0.9.6, curl_cffi 0.17.1, Google Chrome 158.0.8127.88. Chrome is started once
before the first tool is timed: its very first start on a fresh runner reads its files from
disk and builds the font cache, about 10 s that whichever tool came first would pay.

| Tool | Start | One by one | Pages/s, 8 at once | Memory |
| --- | --- | --- | --- | --- |
| leanpage, fast mode | 0.49 s | 60 ms | 23.0 | 484 MB |
| leanpage, raw mode | 0.19 s | 5 ms | 158.4 | 366 MB |
| leanpage, http mode | 0.49 s | under 1 ms | 2615.1 | 303 MB |
| Playwright, images blocked | 0.57 s | 188 ms | 16.3 | 651 MB |
| Playwright | 0.52 s | 155 ms | 14.5 | 631 MB |
| Scrapling, StealthySession | 0.93 s | 340 ms | 13.4 | 910 MB |
| Selenium | 2.32 s | 100 ms | 11.7 | 1304 MB |
| Crawlee, PlaywrightCrawler | 1.24 s | 454 ms | 3.0 | 686 MB |
| Crawlee, BeautifulSoupCrawler | 0.03 s | 1 ms | 1814.4 | no browser |
| Scrapling, AsyncFetcher | 0.00 s | 1 ms | 1662.3 | no browser |

Crawl4AI did not finish: it took the test page, which has little text, for an anti-bot
block and refused it.

Reading it:

- Rendered pages: leanpage's fast mode loaded one page in 60 ms and 23.0 pages a second at
  8 at once, against 155 ms and 14.5 for Playwright, 340 ms and 13.4 for Scrapling's
  StealthySession, 100 ms and 11.7 for Selenium, and 454 ms and 3.0 for Crawlee's
  PlaywrightCrawler. It reuses tabs, reads the page at DOMContentLoaded without stylesheets,
  images and fonts, and needs no driver process between Python and Chrome; the others load
  the stylesheet and the images.
- Blocking images made Playwright a little faster 8 at once, 16.3 pages a second against
  14.5, and slower one by one, 188 ms against 155: a route sends every request through its
  driver, which costs about what the images save on this page.
- Selenium drives one page per browser, so 8 at once took 8 browsers and 1.3 GB.
- Scrapling's browser waits for `load` whatever it is told, which is most of its 340 ms.
- leanpage's start includes reading Chrome's own User-Agent and client hints once, which
  the other tools do not do; Crawlee's start includes its storage.
- Without rendering, leanpage's http mode and Crawlee's BeautifulSoupCrawler are both HTTP
  clients: 2615 and 1814 pages a second, and Scrapling's AsyncFetcher 1662. leanpage keeps
  its Chrome running for the cookies and the headers it learns from it, which is the 303 MB;
  the two crawlers start no browser at all.
- This is one run on a shared runner, and numbers move between runs. Run the workflow again
  to see by how much.
