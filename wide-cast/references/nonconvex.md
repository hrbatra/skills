# Going nonconvex

A language model's first idea is close to the average of what it has read. That is the basin. Climbing out takes a mechanism, because telling a model to be bolder can narrow it.

## Evidence

- Asking GPT-4o to keep making ideas bolder lowered its diversity score from 0.679 to 0.575. Random personas gave 0.757 and random constraints 0.735. One idea per separate session gave 0.452. (arXiv 2607.27553)
- A single agent listing every answer in one pass was more varied than isolated parallel agents. (ACL Findings 2026, paper 1894)
- Random words in the prompt helped a little, and more words didn't add to it. (arXiv 2601.18053)
- Chess experts missed the best move when a familiar good one was available. (Bilalić and others, 2008, PubMed 17418112)

All four measure variety, or fixation, not whether the idea was any good. Only the prototypes tell you that.

## So

- Plan every search in one pass, then hand out the work.
- Take randomness from `deal.py`. Don't swap a card you dislike; reinterpret it.
- Write the basin down first, so you can tell when you are back in it.
- Keep one-off finds separate from popular ones at synthesis, which is where averaging creeps back in.
- Turn the dial down for facts, prices, laws, medical questions or anything with one right answer. There, the average is usually the point.
