#!/usr/bin/env python3
"""Count what the seekers saved: coverage, dominant sites, one-off finds.

  tally.py notes/            reads every .jsonl file in the folder
"""
import collections, glob, json, os, sys
from urllib.parse import urlparse

folder = sys.argv[1] if len(sys.argv) > 1 else "notes"
rows, bad = [], 0
for path in sorted(glob.glob(os.path.join(folder, "*.jsonl"))):
    for line in open(path, encoding="utf-8"):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1
                print(f"unreadable line in {path}: {line[:80]}", file=sys.stderr)


def host(url):
    return urlparse(url or "").netloc.lower().removeprefix("www.")


print(f"{len(rows)} searches saved, {bad} unreadable lines")
for kind in ("default", "dealt"):
    mine = [r for r in rows if r.get("kind") == kind]
    finds = [f for r in mine for f in r.get("finds", [])]
    hosts = collections.Counter(host(f.get("url")) for f in finds)
    empty = sum(not r.get("finds") for r in mine)
    if mine:
        top = ", ".join(f"{h} {c}" for h, c in hosts.most_common(5))
        print(f"{kind}: {len(mine)} searches, {len(finds)} finds, {len(hosts)} sites, {empty} empty. Top: {top}")
every = [f for r in rows for f in r.get("finds", [])]
total = collections.Counter(host(f.get("url")) for f in every)
crowd = [h for h, c in total.items() if every and c / len(every) > 0.25]
print("over a quarter of finds, block for the next batch:", ", ".join(crowd) or "none")
