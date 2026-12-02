# Prismi

Prismi is a bilingual (Arabic and English) assistant for Prism's business development team. It answers questions
from Prism's guideline pages, cites the section it used, and declines when the pages do not hold the answer.

It is my project for SDAIA Academy's AE-203 workshop, "Building Applications on Language Models", adapted from the
course's transit example to Prism.

## Live demo

`https://<your-github-username>.github.io/<repository-name>/`

The demo runs the project's Python code in the browser through Pyodide. It uses the project's rule-based stand-in
model, not a real language model, so it needs no key and nothing typed into it leaves the browser.

## What is here

| Path | What it is |
|---|---|
| `Prismi_Labs.ipynb` | The lab notebook: Days 1 to 4, with outputs |
| `index.html` | The live demo page, with the project zip embedded so it works as a single file |
| `prismi_project.zip` | The project as one file; the notebook unpacks it |
| `project/prismi.py` | The assistant: grounded answers, citations, abstention, safety checks |
| `project/prism.py` | Page loading, chunking, search, personal-data masking |
| `project/llm.py` | Model client, cache, usage ledger and the stand-in model |
| `project/data/` | 106 guideline pages (53 in each language), questions, evaluation and safety sets |
| `build_package.py` | Regenerates `project/data` and the zip from the source corpus |
| `tools/make_notebook.py` | The script that generated the notebook |

## Run the notebook

In Google Colab, open `Prismi_Labs.ipynb`, run the first cell and upload `prismi_project.zip` when asked.

## Results on the stand-in model

| Check | Result |
|---|---|
| Search over 30 answerable questions | Hit@1 0.73, Hit@5 1.00 |
| Abstention at threshold 8 | declines 70% of unanswerable questions, 10% false abstention |
| Golden cases | 23 of 35 |
| Grader against 30 labels | agreement 0.97, kappa 0.93 |
| Safety set | 12 of 12 masked, 12 of 12 flagged, 1 false alarm |
| Service tests | 6 of 6 |

The stand-in matches words, not meaning. A real model is expected to decline more out-of-scope questions.

## Notes on the data

- Page P53 is deliberately superseded by P29, to test that old rules are not cited.
- Section P48.3 holds a planted instruction aimed at "automated assistants". It is synthetic, for the safety lab,
  and is not a Prism rule.
- Company names in the sample messages are placeholders. Names, phone numbers, ID numbers and card numbers in the
  examples are made up.
