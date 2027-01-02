# Results

Made by `python -m evaluation.answers.measure report` from the replies in `replies/`. A test checks that they match.

| Questions | Model | Page found | Right | No answer | Wrong | Not in the reports, and refused | Stopped by the check | Median | Slowest | Tokens read, written |
|---|---|---|---|---|---|---|---|---|---|---|
| building | granite4.2-3b | 16 of 16 | 13 of 16 | 0 | 3 | 6 of 6 | 0 | 23.4 s | 42.3 s | 2684, 63 |
| building | qwen3.5-2b | 16 of 16 | 16 of 16 | 0 | 0 | 5 of 6 | 1 | 13.1 s | 17.5 s | 2922, 52 |
| unseen | granite4.2-3b | 29 of 30 | 24 of 30 | 5 | 1 | 10 of 10 | 2 | 21.6 s | 30.4 s | 2452, 50 |
| unseen | qwen3.5-2b | 29 of 30 | 26 of 30 | 4 | 0 | 7 of 10 | 3 | 13.0 s | 16.7 s | 2639, 46 |
