# How good is the finder?

Three sets of openly licensed reports, with the figures of some pages labelled by hand. [results.md](results.md) has the numbers for each report. A test fails if they are not those of the current code.

| Set | Reports | Its role | Accepted, right | All, right | Found |
|---|---|---|---|---|---|
| First | 9 | The finder was built with it | 27 of 27 | 142 of 157 (90%) | 142 of 162 (88%) |
| Second | 11 | Unseen at first, then used to improve the finder | 2 of 2 | 24 of 40 (60%) | 24 of 47 (51%) |
| **Third** | 14 | **Run once, after the last change to the finder** | none accepted | **11 of 27 (41%)** | **11 of 36 (31%)** |

Only the third set says how the finder does on reports that it was not built with. It misses most figures there, and more than half of what it finds needs a correction. It accepted none of it without a person. That is the safe side, and also means that nothing there was automatic.

*Accepted* figures are those that no person has to check. All 27 of the first set are from one table, and both of the second set from one page, so they say little about others.

## How it is counted

- A figure is right only if its measure, value, period and place are all right. Otherwise it is incomplete or wrong, and neither counts as right.
- Each page is read alone. A right figure that is on the page twice counts once.
- The numbers are sums over all reports, so a report with many figures weighs more.

## Labels

`labels.csv` has a line for each figure. An empty period means that the page does not say it. A place with `?` is a name that has no code here; words with `|` between them are other names for it.

- Not labelled, because they are no value of an indicator: limits, targets, changes, parts of a total, values per person, averages of one season or month of rainfall, and the lowest and highest of several, unless they have a year or place of their own.
- `optional` figures need not be found, but count as a mistake if their period or place is wrong.
- A measurement of water in one season counts. `labels.csv` has no column for the season, and for a river it is enough to name the river.

In the third set a fixed rule picked the pages: the first three of each report that mention an indicator with one of its units, and for `env-ni` the first for each indicator.

## Limits

- One developer wrote the finder and all labels. An automated reviewer then read all pages of the third set and 21 of the others. No second person has.
- 34 reports in English, from few publishers. That is too little to promise anything about another report.
- The labels of the third set are as they were before the finder saw it, and a test holds their hash. The repository cannot prove the order: that is the word of the developer.
- As soon as somebody improves the finder with the third set, a new one is needed.

**Known mistakes in the labels of the third set.** They stay, because a set that is corrected after its run is no longer unseen.

| Report | Page | Mistake |
|---|---|---|
| `rain-mara` | 4 | 650 mm is in the southeast of the reserve and 1,300 mm in the northwest. The labels accept "Mara" for both |
| `water-tana` | 8 | 4.11 NTU was measured at one station in Bahir Dar. The label accepts the name of the city |
| `waste-wales` | 2 | 2023-24 is a year from April to March, not two calendar years. The figure is wrong in any case, because of its place |
| `energy-trends` | 14 | 56.3% is about the third quarter of 2026. The label takes it for the year, and so does the finder, which leaves it to a person |

If the first three figures are not counted as right, 8 of 27 (30%) are right and 8 of 36 (22%) are found.

## Before it was improved

The first run on the first set found 2 of 163 figures and accepted one, which was wrong. The first run on the second set found 4 of 53, and accepted five, of which one was wrong. These runs used older rules for counting, older labels and one more report each, and cannot be repeated from this repository.

## Page texts

`pages/` has the text of the labelled pages as the engine reads it, without telephone numbers and e-mail addresses. It belongs to the authors of the reports; `documents.toml` names them and their licences. The MIT licence of this repository does not cover it.

Two reports are left out, because it is not certain that they may be copied. They had 8 of the figures that are counted in the first runs.
