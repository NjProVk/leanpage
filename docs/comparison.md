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

The "Compare" workflow on 2026-12-10, GitHub's ubuntu-latest runner, 40 loads per tool and 8
at once: leanpage 0.7.1, Playwright 1.65.3, Selenium 4.54.0, Crawlee 1.11.5, Scrapling 0.5.3,
Crawl4AI 0.9.6, curl_cffi 0.17.1, Google Chrome 158.0.8127.88. Chrome is started once before
the first tool is timed: its very first start on a fresh runner reads its files from disk and
builds the font cache, about 10 s that whichever tool came first would pay.

| Tool | Start | One by one | Pages/s, 8 at once | Memory |
| --- | --- | --- | --- | --- |
| leanpage, fast mode | 0.42 s | 68 ms | 22.3 | 484 MB |
| leanpage, raw mode | 0.23 s | 8 ms | 112.9 | 366 MB |
| leanpage, http mode | 0.44 s | 1 ms | 1779.0 | 301 MB |
| Playwright | 0.66 s | 182 ms | 12.4 | 639 MB |
| Playwright, images blocked | 0.74 s | 220 ms | 14.5 | 668 MB |
| Scrapling, StealthySession | 1.38 s | 350 ms | 13.1 | 907 MB |
| Selenium | 1.67 s | 101 ms | 9.7 | 1288 MB |
| Crawlee, PlaywrightCrawler | 1.66 s | 478 ms | 3.0 | 683 MB |
| Crawlee, BeautifulSoupCrawler | 0.03 s | 1 ms | 1374.1 | no browser |
| Scrapling, AsyncFetcher | 0.00 s | 1 ms | 1326.3 | no browser |

Crawl4AI did not finish: it took the test page, which has little text, for an anti-bot
block and refused it.

Reading it:

- Rendered pages: leanpage's fast mode loaded one page in 68 ms and 22.3 pages a second at
  8 at once, against 182 ms and 12.4 for Playwright, 350 ms and 13.1 for Scrapling's
  StealthySession, 101 ms and 9.7 for Selenium, and 478 ms and 3.0 for Crawlee's
  PlaywrightCrawler. It reuses tabs, reads the page at
  DOMContentLoaded without stylesheets, images and fonts, and needs no driver process
  between Python and Chrome; the others load the stylesheet and the images.
- Blocking images alone did not make Playwright faster here: a route sends every request
  through its driver, which costs more than the images it saves on this page.
- Selenium drives one page per browser, so 8 at once took 8 browsers and 1.3 GB.
- Scrapling's browser waits for `load` whatever it is told, which is most of its 350 ms.
- leanpage's start includes reading Chrome's own User-Agent and client hints once, which
  the other tools do not do; Crawlee's start includes its storage.
- Without rendering, leanpage's http mode and Crawlee's BeautifulSoupCrawler are both HTTP
  clients: 1779 and 1374 pages a second, and Scrapling's AsyncFetcher 1326. leanpage keeps
  its Chrome running for the cookies and the headers it learns from it, which is the 301 MB;
  the two crawlers start no browser at all.
- This is one run on a shared runner, and numbers move between runs. Run the workflow again
  to see by how much.
