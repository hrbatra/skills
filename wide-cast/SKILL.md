---
name: wide-cast
description: Wide, deliberately uneven research followed by quick experiments. Use when someone wants to cast n searches, scour the literature and forgotten corners of the web, find novel or unusual approaches, go nonconvex, escape the obvious answer, or get from "what's out there?" to tested prototypes. Also use for open-ended questions like "what haven't we tried?" or "find me weird ideas for X". Not for single facts or questions with one right answer.
---

# Wide cast

Cast `n` searches, synthesize them without averaging, then test the best ideas against the obvious one.

**Settings**, with defaults: `n` = 50 · `dial` = mixed (off, mixed, high) · `synthesizer` = a general-purpose subagent. Take them from the request. Before a large run, say what it will take. A 50-search run used 7 subagents and about half a million of their tokens.

## 1. Name the basin

Before searching, write down the answer you would give now. It becomes the control. Naming it is also how you notice when you have drifted back to it.

## 2. Plan every search in one pass

Run `python scripts/deal.py N --dial DIAL`. Write one query per slot, all in one sitting:

- **default** slots get the searches you would naturally run.
- **dealt** slots get a random field, era, source type and stance. Find a real mechanism in that corner that bears on the question. Reinterpret an awkward card, but don't swap it, because swapping lets your habits back in.

One planner writes the whole list because it can see what it has already covered. Separate agents choosing their own searches overlap.

## 3. Cast

Split the list across parallel agents, 8 to 10 searches each, using the seeker brief in `references/briefs.md`. They only run what they're given, and they don't talk to each other. Each saves notes to a file, so the raw pages never fill your context.

Send half first. Run `python scripts/tally.py NOTES_FOLDER`, then block any site that supplied over a quarter of the finds and send the rest.

Give seekers `references/seeking.md` when the target is old, obscure or misquoted.

## 4. Synthesize without averaging

Build the test bench while the seekers work, then hand the synthesizer the notes, its brief and the bench. With the real constraints in front of it, it can propose experiments that will run, and it can spot flaws in your control.

It reports agreements, contradictions and one-offs separately, then ranks experiments. Several seekers often open the same source, so that source counts once. Open a source yourself before building on it.

## 5. Prototype

1. Build the control and make it strong. If it turns out better than expected, raise the bar before testing anything.
2. Write down the measure, the pass rule and the stopping rule before the first result.
3. Build the smallest version of each idea with the same budget as the control. If an idea combines models, give the control as many. At least a third should come from one-offs or dealt searches.
4. Give each idea a null version with its special part switched off. If the null does as well, the idea isn't what helped.
5. Test anything that passes on data nobody has touched. With many ideas in play, one will look good by luck.
6. Compare the winner with whatever people already use for the real job. Beating your control isn't the same as being useful.
7. Keep the failures and say what each one rules out.

## 6. Redeal or stop

If nothing beats the control, run one more round: either build on the most promising near miss, or deal new cards. Write that round's rule down first too. Early on, follow ideas that look worse than the leader, then narrow. Stop at the rule you wrote.

Report what beat the control and by how much, what failed, and which kind of search each idea came from.

Read `references/nonconvex.md` for the evidence behind these choices and when to turn the dial down. `references/example-run.md` shows a full run with its results.
