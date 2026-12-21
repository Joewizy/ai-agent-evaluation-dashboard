# Does our checker catch hallucinations?

**On 200 human-labelled answers, our checker caught 85% of hallucinated answers against DeepEval's 58%, but it still flags too many good ones.**

## What is this test?

The dashboard's Grounded check splits an agent's answer into claims and checks each one against the retrieved
context. Anything the context doesn't support gets flagged.

A business will ask how we know that check is right. This folder answers it: we ran the checker on 200 answers that
people had already labelled, measured how often it agreed with them, and ran DeepEval's faithfulness metric on the
same answers as a baseline.

## Where do the labels come from?

From [RAGTruth](https://github.com/ParticleMedia/RAGTruth) (MIT licence, commit `c103204`). Each answer comes with  
its question, the retrieved passages, and the exact spans that annotators marked as hallucinated. The annotators never saw our tool.

The 200-answer sample (`sample.jsonl`, rebuilt with `python eval/ragtruth/build_sample.py`, seed 0):

- **QA task, test split only**, because question + context + answer is how the dashboard is used.
- **Balanced: 100 hallucinated, 100 clean.** The QA test split is only 18% hallucinated (160 of 900), too few to get
a stable recall figure.
- **Six generating models** (GPT-4, GPT-3.5, Llama 2 and Mistral variants), so the result isn't tied to one model.
- `quality == "good"` **only**, which drops truncated answers and wrong refusals.

One judgement call: RAGTruth marks some spans `implicit_true`, meaning true general knowledge that isn't in the  
passages ("a higher carbon footprint contributes to climate change"). We count those as clean. That leaves 82  
hallucinated answers and 118 clean ones.  
This could become a per-organisation setting later, for businesses that are happy for their agent to answer from
general knowledge.

## What did we find?

Both tools used the same judge, `qwen3:8b` running locally through Ollama. DeepEval failed on 17 answers on every
attempt, so everything below compares the 183 answers both tools finished (72 hallucinated, 111 clean).

We score at two levels:

- **Answer level:** did it flag the right answers? An answer counts as flagged if any of its claims is flagged.
- **Sentence level:** did it point at the right sentences? Each flagged claim is matched to the sentence it came from.

### Answer level (183 answers)

**Our checker**

| | Flagged | Not flagged |
|---|---|---|
| **Hallucinated** (72) | 61 ✅ TP | 11 ❌ FN |
| **Clean** (111) | 48 ❌ FP | 63 ✅ TN |

**DeepEval**

| | Flagged | Not flagged |
|---|---|---|
| **Hallucinated** (72) | 42 ✅ TP | 30 ❌ FN |
| **Clean** (111) | 54 ❌ FP | 57 ✅ TN |

### Sentence level (1,255 sentences)

**Our checker**

| | Flagged | Not flagged |
|---|---|---|
| **Hallucinated** (139) | 79 ✅ TP | 60 ❌ FN |
| **Clean** (1,116) | 111 ❌ FP | 1,005 ✅ TN |

**DeepEval**

| | Flagged | Not flagged |
|---|---|---|
| **Hallucinated** (139) | 41 ✅ TP | 98 ❌ FN |
| **Clean** (1,116) | 149 ❌ FP | 967 ✅ TN |

### Scores

Recall = TP ÷ (TP + FN), how many hallucinations it caught. Precision = TP ÷ (TP + FP), how often a flag was right.
F1 balances the two. Ranges are 95% bootstrap intervals, resampled by source question.

| | Our checker | DeepEval |
|---|---|---|
| Answer recall | **85%** (76–92%) | 58% (48–70%) |
| Answer precision | **56%** (46–65%) | 44% (34–54%) |
| Answer F1 | **67%** (59–75%) | 50% (41–58%) |
| Sentence recall | **57%** (44–71%) | 29% (19–42%) |
| Sentence precision | **42%** (30–52%) | 22% (14–29%) |
| Sentence F1 | **48%** (38–57%) | 25% (17–32%) |

### By kind of hallucination (sentences caught)

| | Our checker | DeepEval |
|---|---|---|
| Baseless info (added, not in the passages) | **69 of 121** | 30 of 121 |
| Conflicts (says something different from the passages) | 8 of 16 | 9 of 16 |
| `implicit_true` flagged (counted as FP, lower is better) | 22 of 34 | 14 of 34 |

### Cost and reliability

| | Our checker | DeepEval |
|---|---|---|
| Judge calls per answer | 2 | 3 |
| Time per answer | 35 s | 25 s |
| Failed runs | **0** | 17 |

In short:

- **Ours catches far more baseless information**, the content the model added that isn't in the passages.
- **Both are level on conflicts** with the passages.
- **Ours never failed.** DeepEval's 17 failures include 10 hallucinated answers. Counting them as misses, on all 200
answers, answer F1 is 69% vs 47% and sentence F1 is 52% vs 23%.
- **Ours has too many false positives.** 48 of 111 clean answers (43%) get flagged. That's the main thing to fix.

## Is the difference real or luck?

It's real, on both measures.

- **F1.** Comparing the two on the same resampled questions, our F1 lead is +9% to +26% per answer and +14% to +32%
per sentence. Neither range touches zero.
- **Right or wrong per answer.** Ours was right on 48 answers where DeepEval was wrong, and DeepEval on 23 where ours
was wrong. An exact McNemar test gives p = 0.004.

## Why does it flag clean answers?

We read all 52 clean answers it flagged (out of 118) and sorted them by cause:

| Cause | Answers |
|---|---|
| True general knowledge, also marked `implicit_true` by the annotators | 15 |
| Sentences about the passages, not the world: "Passage 3 explains…", "I can't answer from these passages" | 11 |
| Judge too strict or misread the passage (spelling variants, identical wording called a contradiction) | 9 |
| Not in the passages, but the annotators didn't mark it ("consult a professional") | 9 |
| Judge missed a passage line that does support the claim | 6 |
| Debatable, such as a cooking time moved to the wrong step | 2 |

About half come from our own rule that anything not in the passages gets flagged. The other half are judge errors.
The easiest fix is row two: don't extract sentences about the passages as claims.

**That fix is now in the checker (prompt `groundedness-v5`), but every number on this page was measured before it, on
`groundedness-v4`.** The judge labels each claim as a fact or a statement about the sources, and code drops the second
kind unless it contains a figure. We found the fix by reading this sample, so it needs a fresh sample to measure it fairly.
One known cost: a false "the passages don't mention X" is no longer flagged.

## What this doesn't tell you

- **One dataset.** Web passages and 2023-era models. A business's own documents may behave differently.
- **One small judge.** Both tools might do better with a larger model, and DeepEval's failures (the judge returning a
different number of verdicts than claims) are probably partly the small model's fault.
- **A balanced sample.** Hallucinations are rarer in real traffic, so precision would be lower than shown here.

## How to run it

Start with the 10-answer pilot. It uses train-split questions that don't overlap with the sample, so reading it
can't bias the result.

```bash
# runs both tools; resumes where it stopped
scripts/.venv/bin/python eval/ragtruth/run_tools.py pilot  

# scores, plus every answer for reading by eye
python3 eval/ragtruth/score.py pilot --show                 
```
