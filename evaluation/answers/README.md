# How good are the answers?

Questions about the same 34 reports that [measure the finder](../README.md), put to a model that runs on the development machine (GTX 1650 with 4 GB). [results.md](results.md) has all numbers.

| Questions | Their role | Right | No answer | Wrong | Not in the reports, and refused |
|---|---|---|---|---|---|
| Building, 22 | The code was written with them | 13 of 16 | 0 | 3 | 6 of 6 |
| **Unseen, 40** | **Asked once, after the code was written** ([more](#what-changed-afterwards)) | **24 of 30** | **5** | **1** | **10 of 10** |

This is Granite 4.2 with 3.7 billion parameters (Apache 2.0). An answer took 22 s in the middle, and 30 s at most.

Every quote is from a document: the engine takes it from there. What can be wrong is that it does not answer the question. The one wrong answer above is of that kind. Asked for a number of applications, the model quoted a share of electricity from the same page.

The engine stopped two unseen answers because the model gave a number that its quote did not have. One quoted the wrong sentence. The other said 22.6 where the table has 21.6.

## How it is counted

- **Right:** the first quote has the expected number or words, and is from the expected report. Another page of it counts too.
- **No answer:** the model found none, or the engine did not accept it. For a question that no report answers, that is right.
- **Page found:** the page with the answer was among the five passages that the model got.
- A number has to be there as a whole: 23 is not in 2023. Further quotes do not count.

## Limits

- One developer wrote the code and the questions. They ask for one fact each, in words that are close to those of the reports.
- The index had only the labelled pages, 105 of them. With more reports it is harder to find the right one.
- 30 questions are few. One more or less changes the result by 3 percentage points.
- The unseen questions were committed before the code ([commit](https://github.com/codinci/data-intelligence-engine/commits/main/evaluation/answers/unseen.csv)), and a test holds their hash. They are about reports that the developer had read.
- The run stopped after 27 of the 40 questions, because the model server ran out of memory. The other 13 were asked later with the same code. No question was asked twice.

## What changed afterwards

When the questions were asked, the page also showed the short answer that the model wrote. Reviews found that no check could keep wrong ones out, so now only the sentence of the report is shown. That is what was counted from the start. The last review found that a copied sentence could be taken for another one with nearly the same words, so that was corrected too. `recheck` ran the final code on the same replies: for Granite, nothing changed.

## Why this model

Both models got the same questions and passages. The unseen ones were asked once.

| | Right, building and unseen | Misleading quote, building and unseen | Middle, unseen |
|---|---|---|---|
| **Granite 4.2, 3.7 billion parameters** | 13 of 16, 24 of 30 | 3, **1** | 21.6 s |
| Qwen 3.5, 2 billion parameters | **16 of 16, 26 of 30** | **1**, 3 | **13.0 s** |

A quote misleads if it does not answer the question, whether a report answers it or not. **No model is clearly better.** Qwen finds more and is faster. Both mislead four times in 62, but in another way: Granite quotes the wrong sentence of the right report, and Qwen answers what no report answers. Asked for the recycling rate of Scotland, it quoted that of Wales.

Granite stays the default, because on the unseen questions it misled less, and a difference of two questions is no reason to change. `MODEL_NAME` changes the model. A check that the quote is about the place and year of the question could help, but it would have stopped only one of the four of Qwen for sure.

Two other designs were tried with the building questions. If only an exact copy counted as a quote, 5 right answers of 16 were refused. If the model named numbered sentences, it answered most questions that no report answers.
