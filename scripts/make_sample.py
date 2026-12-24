"""Generate fake Goodreads exports of one simulated reader at several points in time.

    python scripts/make_sample.py            # writes sample/export_YYYY-MM-DD.csv
"""

import csv
import random
from datetime import date, timedelta
from pathlib import Path

HEADER = ["Book Id", "Title", "Author", "Author l-f", "Additional Authors", "ISBN", "ISBN13", "My Rating",
          "Average Rating", "Publisher", "Binding", "Number of Pages", "Year Published",
          "Original Publication Year", "Date Read", "Date Added", "Bookshelves", "Bookshelves with positions",
          "Exclusive Shelf", "My Review", "Spoiler", "Private Notes", "Read Count", "Owned Copies"]

ADJ = ["Glass", "Silent", "Hollow", "Crimson", "Last", "Iron", "Paper", "Winter", "Hidden", "Burning", "Salt",
       "Quiet", "Broken", "Golden", "Distant", "Midnight", "Wandering", "Ashen", "Tidal", "Copper"]
NOUN = ["Orchard", "Kingdom", "Archive", "Lantern", "River", "Engine", "Garden", "Cartographer", "Tide", "Atlas",
        "Harbor", "Crown", "Signal", "Library", "Forge", "Meridian", "Witness", "Comet", "Lighthouse", "Republic"]
FIRST = ["Ada", "Theo", "Mira", "Jonah", "Priya", "Elias", "Noor", "Callum", "Ines", "Rafael", "Hana", "Silas",
         "Yara", "Dmitri", "Leona", "Tomas", "Aiko", "Bram", "Celeste", "Oren"]
LAST = ["Hartwell", "Okafor", "Lindqvist", "Moreau", "Tanaka", "Castellano", "Whitlock", "Varga", "Achebe",
        "Fairbanks", "Nakamura", "Delacroix", "Brennan", "Iwu", "Sorensen", "Quill", "Marsh", "Vance"]
PUBLISHERS = ["Tor Books", "Penguin", "Orbit", "Vintage", "HarperCollins", "Del Rey", "Knopf", "Ace", "Picador",
              "Gollancz", "Riverhead", "Saga Press"]
BINDINGS = ["Paperback"] * 5 + ["Kindle Edition"] * 4 + ["Hardcover"] * 3 + ["Audiobook", "Mass Market Paperback"]
TAGS = ["fantasy", "sci-fi", "literary", "mystery", "non-fiction", "history", "horror", "favorites", "book-club",
        "audiobook", "owned", "dnf-maybe", "classics", "short-stories"]


def simulate(seed=7, n=480):
    rng = random.Random(seed)
    authors = [(f, l) for f in FIRST for l in LAST]
    rng.shuffle(authors)
    authors = authors[:90]
    weights = [1 / (i + 1) ** 0.8 for i in range(len(authors))]  # a few favourite authors
    series_names = [f"The {rng.choice(ADJ)} {rng.choice(NOUN)} Saga" for _ in range(10)]
    series_pos = {s: 0 for s in series_names}
    used, books = set(), []
    for i in range(n):
        while True:
            title = f"The {rng.choice(ADJ)} {rng.choice(NOUN)}" if rng.random() < .7 else \
                f"{rng.choice(NOUN)} of {rng.choice(ADJ)} {rng.choice(NOUN)}s"
            if title not in used:
                used.add(title)
                break
        if rng.random() < .18:
            s = rng.choice(series_names)
            series_pos[s] += 1
            title = f"{title} ({s}, #{series_pos[s]})"
        f, l = rng.choices(authors, weights)[0]
        added = date(2016, 1, 1) + timedelta(days=int(rng.random() ** 0.8 * (date(2026, 10, 1) - date(2016, 1, 1)).days))
        pages = max(48, int(rng.lognormvariate(5.75, 0.38)))
        orig = int(min(2026, max(1813, 2026 - rng.expovariate(1 / 18))))
        b = dict(id=str(10_000 + i * 37), title=title, first=f, last=l, pages=pages, added=added, orig=orig,
                 publisher=rng.choice(PUBLISHERS), binding=rng.choice(BINDINGS), avg=round(rng.uniform(3.2, 4.6), 2),
                 isbn=str(rng.randrange(10**9, 10**10)), tags=rng.sample(TAGS, rng.choice([0, 1, 1, 2, 3])),
                 start=None, finish=None, rating=0, reads=0)
        if rng.random() < .62:  # will be read at some point
            lag = int(rng.expovariate(1 / 120)) if rng.random() < .7 else 0
            start = added + timedelta(days=lag)
            finish = start + timedelta(days=max(1, int(pages / rng.uniform(25, 70))))
            if finish < date(2026, 10, 5) or start < date(2026, 10, 5):
                b["start"], b["finish"] = start, finish
                b["rating"] = max(1, min(5, round(rng.gauss(b["avg"] - .2, .9))))
                b["reads"] = 2 if rng.random() < .03 else 1
        books.append(b)
    return books


def snapshot(books, at: date):
    rows = []
    for b in books:
        if b["added"] > at:
            continue
        if b["finish"] and b["finish"] <= at:
            shelf, read, rating = "read", b["finish"], b["rating"]
        elif b["start"] and b["start"] <= at:
            shelf, read, rating = "currently-reading", None, 0
        else:
            shelf, read, rating = "to-read", None, 0
        tags = b["tags"] + [shelf]
        rows.append({
            "Book Id": b["id"], "Title": b["title"], "Author": f"{b['first']} {b['last']}",
            "Author l-f": f"{b['last']}, {b['first']}", "Additional Authors": "",
            "ISBN": f'="{b["isbn"]}"', "ISBN13": f'="978{b["isbn"]}"', "My Rating": rating,
            "Average Rating": b["avg"], "Publisher": b["publisher"], "Binding": b["binding"],
            "Number of Pages": b["pages"], "Year Published": b["orig"], "Original Publication Year": b["orig"],
            "Date Read": read.strftime("%Y/%m/%d") if read else "", "Date Added": b["added"].strftime("%Y/%m/%d"),
            "Bookshelves": ", ".join(t for t in tags if t != "read" and t != "to-read" and t != "currently-reading"),
            "Bookshelves with positions": "", "Exclusive Shelf": shelf, "My Review": "", "Spoiler": "",
            "Private Notes": "", "Read Count": b["reads"] if shelf == "read" else 0,
            "Owned Copies": 1 if "owned" in tags else 0,
        })
    return rows


def main():
    out = Path(__file__).resolve().parent.parent / "sample"
    out.mkdir(exist_ok=True)
    books = simulate()
    for at in [date(2026, 6, 1), date(2026, 7, 15), date(2026, 8, 20), date(2026, 10, 5)]:
        path = out / f"export_{at.isoformat()}.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, HEADER)
            w.writeheader()
            w.writerows(snapshot(books, at))
        print(path)


if __name__ == "__main__":
    main()
