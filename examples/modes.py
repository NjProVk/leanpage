"""One URL in the four modes: how long each takes and what comes back.

python examples/modes.py https://example.com
python examples/modes.py https://shop.example/item --wait-for ".price"

The first request starts Chromium and is not counted. Each mode is then timed on the same
warm session, which is how a service would use it.
"""

import argparse
import statistics
import time

from leanpage import Session


def timed(session: Session, url: str, rounds: int, **options):
    times, response = [], None
    for _ in range(rounds):
        started = time.perf_counter()
        response = session.get(url, **options)
        times.append(time.perf_counter() - started)
    return statistics.median(times) * 1000, response


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--wait-for", metavar="CSS", help="content that scripts insert")
    parser.add_argument("--rounds", type=int, default=5)
    options = parser.parse_args()

    with Session(timeout=30) as session:
        session.warm()
        session.get(options.url, mode="raw")  # Connections are open after this.
        rendered = {"wait_for": options.wait_for} if options.wait_for else {}
        modes = (("status", {}), ("raw", {}), ("fast", rendered), ("full", rendered))
        for mode, extra in modes:
            took, response = timed(session, options.url, options.rounds, mode=mode, **extra)
            print(
                f"{mode:6s}  {took:7.1f} ms   HTTP {response.status_code}   "
                f"{len(response.content):8d} bytes   complete: {response.complete}"
            )


if __name__ == "__main__":
    main()
