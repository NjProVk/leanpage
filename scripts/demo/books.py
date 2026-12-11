import time

from leanpage import Session

urls = [f"https://books.toscrape.com/catalogue/page-{n}.html" for n in range(1, 21)]
spec = {"books": [{"_": "article.product_pod", "title": "h3 a@title", "price": ".price_color"}]}

started = time.perf_counter()
with Session() as session:
    for url, response in session.stream(urls, extract=spec, concurrency=8):
        books = response.data["books"]
        print(response.status_code, url[37:], len(books), "books,", books[0]["title"][:40])
    print(f"{len(urls)} pages in {time.perf_counter() - started:.1f} s")
