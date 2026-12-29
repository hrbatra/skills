#!/usr/bin/env python3
"""Deal search slots: some default, the rest as random cards.

The randomness comes from code because a model asked to "be random" tends to
drift back to its favourites.

  deal.py 50                   50 slots, mixed dial (60% dealt)
  deal.py 50 --dial high       90% dealt   (off = 0%)
  deal.py 50 --wild 0.4        exact share
  deal.py 10 --dial high --seed 7 --start 51     a repeatable redeal
"""
import argparse, random

FIELDS = """ecology|metallurgy|jazz improvisation|group psychology|immunology|chess
cartography|seismology|speech and audio coding|control engineering|epidemiology
neuroscience|fluid dynamics|cryptography|actuarial science|weather forecasting
evolutionary computation|linguistics|radar and sonar|queueing and telecoms
geology and well logging|astronomy|cardiology|agriculture|gambling and betting
information theory|textile and pattern design|music theory|logistics|genetics"""
DECK = {
    "field": [f.strip() for line in FIELDS.split("\n") for f in line.split("|")],
    "era": ["before 1970", "1970-1989", "1990-2004", "2005-2015", "last two years"],
    "source": ["PhD thesis", "technical report", "workshop paper", "patent",
               "practitioner manual", "failure write-up", "personal blog",
               "forum thread", "code repository"],
    "stance": ["it backfires", "forgotten precursor", "practitioner trick",
               "how to measure it", "opposite claim"],
}
ONLINE_ONLY = {"personal blog", "forum thread", "code repository"}
PRE_WEB = {"before 1970", "1970-1989"}
DIAL = {"off": 0.0, "mixed": 0.6, "high": 0.9}


def column(rng, values, n):
    """Shuffle through every value before any repeats."""
    out = []
    while len(out) < n:
        out += rng.sample(values, len(values))
    return out[:n]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("n", type=int)
    p.add_argument("--dial", choices=DIAL, default="mixed")
    p.add_argument("--wild", type=float, help="share dealt, 0 to 1; overrides --dial")
    p.add_argument("--seed", type=int)
    p.add_argument("--start", type=int, default=1, help="number of the first slot")
    a = p.parse_args()
    share = DIAL[a.dial] if a.wild is None else a.wild
    if a.n < 1 or not 0 <= share <= 1:
        p.error("n must be at least 1 and --wild between 0 and 1")
    seed = a.seed if a.seed is not None else random.SystemRandom().randrange(10**6)
    rng = random.Random(seed)
    dealt = round(a.n * share)
    cols = {k: column(rng, v, dealt) for k, v in DECK.items()}
    offline = [s for s in DECK["source"] if s not in ONLINE_ONLY]
    print(f"# seed {seed}: {a.n - dealt} default, {dealt} dealt")
    for i in range(a.n - dealt):
        print(f"{a.start + i}\tdefault")
    for i in range(dealt):
        era, source = cols["era"][i], cols["source"][i]
        if era in PRE_WEB and source in ONLINE_ONLY:
            source = rng.choice(offline)
        print(f"{a.start + a.n - dealt + i}\tdealt\t{cols['field'][i]}\t{era}\t{source}\t{cols['stance'][i]}")


if __name__ == "__main__":
    main()
