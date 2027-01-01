# How good are the answers?

Questions about the same 34 reports that [measure the finder](../README.md), put to a model that runs on the development machine (GTX 1650 with 4 GB). [results.md](results.md) has all numbers.

| Questions | Their role | Right | No answer | Wrong | Not in the reports, and refused |
|---|---|---|---|---|---|
| Building, 22 | The code was written with them | 13 of 16 | 0 | 3 | 6 of 6 |
| **Unseen, 40** | **Asked once, after the last change to the code** | **24 of 30** | **5** | **1** | **10 of 10** |

This is Granite 4.2 with 3.7 billion parameters (Apache 2.0). An answer took 22 s in the middle, and 30 s at most.

Every quote is from a document: the engine takes it from there. What can be wrong is that it does not answer the question. The one wrong answer above is of that kind. Asked for a number of applications, the model quoted a share of electricity from the same page.

The engine stopped two unseen answers because a number was not in the quote. One was right and quoted the wrong sentence. The other said 22.6 where the table has 21.6.

## How it is counted

- **Right:** the first quote has the expected number or words, and is from the expected report. Another page of it counts too.
- **No answer:** the model found none, or the engine did not accept it. For a question that no report answers, that is right.
- **Page found:** the page with the answer was among the five passages that the model got.
- Nobody judged the words around the number. The quote is checked, and not the sentence of the model.

## Limits

- One developer wrote the code and the questions. They ask for one fact each, in words that are close to those of the reports.
- The index had only the labelled pages, 115 of them. With more reports it is harder to find the right one.
- 30 questions are few. One more or less changes the result by 3 percentage points.
- The unseen questions were committed before the code ([commit](https://github.com/codinci/data-intelligence-engine/commits/main/evaluation/answers/unseen.csv)), and a test holds their hash. They are about reports that the developer had read.
- The run stopped after 27 of the 40 questions, because the model server ran out of memory. The other 13 were asked later with the same code. No question was asked twice.

## Why this model

With the final code, Qwen 3.5 with 2 billion parameters did better on the building questions: 15 of 16 right, in half the time. It answered one question that no report answers, and often gives a number without its unit. We chose Granite before that, because in an earlier run Qwen answered three such questions and Granite none. 22 questions are too few to say which one is better. `MODEL_NAME` changes it.

Two other designs were tried with the building questions. If only an exact copy counted as a quote, 5 right answers of 16 were refused. If the model named numbered sentences, it answered most questions that no report answers.
