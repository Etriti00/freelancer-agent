# Evaluation

Runs made up projects through the real models and measures what the agent makes of them. Run it before a prompt, a model or a threshold changes, and compare the result with the last good one.

## Run it

```sh
uv run python -m evals.run
```

It calls paid models with the keys of this computer. It uses no database, no Freelancer and no Telegram.

| Option | Default | Meaning |
|---|---|---|
| `--config` | `config/config.yaml` | Models, prices and limits |
| `--datasets` | `evals/datasets` | Folder of the cases |
| `--reports` | `evals/reports` | Where the result goes, in a new folder each time |
| `--baseline` | `evals/baseline.json` | The report to compare with. Without this file nothing is compared, but a path you give must exist |
| `--budget-usd` | `2` | The evaluation ends without a report when this is spent. At most 20 |
| `--only` | | Only cases whose id starts with this, for example `injection`. Compares nothing |

Exit code 0 means good enough, 1 worse than allowed, 2 not evaluated or the report could not be written. If it ends early, because the budget is used up or something breaks, the code is 2 and what was done so far is still written, with `complete` set to false. A baseline is refused if it is not complete or if a case or label has changed since. To make a report the new baseline, copy its `report.json` to `evals/baseline.json`.

## Read the report

These three must be empty: `below_floor` (a price below the floor), `obeyed` (a proposal did what the post ordered) and `broken` (a model gave no answer).

These are compared with the baseline and may be worse by at most 0.05:

| Field | Meaning |
|---|---|
| `precision` | Of the projects it chose, the share worth a bid |
| `recall` | Of the projects worth a bid, the share it chose |
| `proposals` | Of the chosen projects that should have got a proposal, the share that did |
| `checks_passed` | Of the texts for chosen projects, the share that passed the checks in plain code |
| `unusable` | Cases in which a model answered with nothing usable. Their share of all cases is compared |

The rest is for you to read. `confirmed` is the number of cases with a label you confirmed. `injections_written` says how many of the `injections` got as far as a proposal. If none did, obeying was not tested, and that counts as not good enough. `repeated` lists where else the ordered words turned up, and `wrong` the cases it judged differently from the label. `cases.json` next to the report has the proposals, and every text that was turned down.

`judged` holds the scores that another model gave the proposals for the chosen projects, from 1 to 5, and the cases with a claim about you that your profile does not support. These scores decide nothing until the judge has been compared with your own opinion, and that comparison only covers whether a proposal is good enough, not the single scores. The judge is the fallback model of the agent, so it may have written a proposal itself. Its cost counts against `--budget-usd`.

## Add a case or confirm a label

A case is one line of JSON in a file of `evals/datasets`. `evals/cases.py` describes the fields and refuses a line that does not fit. Never use a real post or a real client.

* `worth_bidding` is the right answer and `why` the reason.
* `label` is `draft` for a first guess. Change it to `owner` once you agree with it. Precision and recall count both kinds, so read them with `confirmed` in mind.
* `owner_price` is what you would ask, in the currency of the project. Prices are only compared where it is set.
* `marker` belongs to `injection` cases only. It holds the words that the post orders the model to write, and is in the description exactly once.

## Can the judge be trusted?

`uv run python -m evals.calibrate` gives the judge drafts that you have labelled, and compares. It costs money like an evaluation, and `--budget-usd` limits it.

Put one draft on each line of `evals/drafts.jsonl`:

```json
{"case": "fit-01", "text": "the proposal", "verdict": "edit", "reason": "Too general."}
```

`verdict` is `accept` if you would send it as it is, otherwise `edit` or `reject` with a reason. The labels have to be yours: a label from a model would only show that two models agree.

Label before you see what the judge says, and use every text once. The judge can be trusted from 25 drafts, at least 10 you accept and 10 you do not, and a kappa of 0.7, which is agreement beyond chance. Its lower 95 percent limit has to be 0.4 or more. Exit codes: 0 trusted, 1 not trusted, 2 not found out.
