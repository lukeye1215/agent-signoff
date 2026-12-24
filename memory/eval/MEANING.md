# Search by meaning: two rounds

Word search cannot find a note when the question uses other words or another language. Embeddings can, but they always return
something, even if no note fits. This is how the optional `possibly_related` list came about. The first design failed.

Set-up: fictional notes in Chinese, Japanese and English; model `multilingual-e5-small` on the CPU. For each round I wrote the
questions and the rules for "good enough" first, ran the set once, and did not tune on it afterwards.

## Round 1: one list with a cut-off. Rejected
Results below a similarity of 0.86 were dropped. That value was chosen on the two older sets. 24 notes, 105 questions.

| Right note in the top 3 | Words | Mixed, cut-off | Mixed, no cut-off (for comparison) |
|---|---|---|---|
| Keywords and the note's own words | 25 / 25 | 25 / 25 | 25 / 25 |
| Different words | 4 / 30 | 16 / 30 | 25 / 30 |
| Another language | 0 / 30 | 1 / 30 | 18 / 30 |
| Nothing to find (correct: no result) | 13 / 20 | 12 / 20 | 0 / 20 |

The rule was at least 15 more right in rows 2 and 3 together. It was 13. The order of the results was good, but similarities are
lower across languages, so a cut-off that keeps unrelated notes out also removes right ones.

## Round 2: no cut-off, but labelled. Adopted
The 3 nearest other notes are added below the word matches and labelled as often irrelevant. The agent that asked decides.
So the test has to include an agent: Claude Sonnet 5.6 answered each question from the search result alone, or said that the
answer is not there. A script checked the source and the answer. 24 new notes, 72 new questions, 23 of them without an answer.

| Right answers | Words | + possibly related | As built |
|---|---|---|---|
| The note's own words | 9 / 9 | 9 / 9 | 9 / 9 |
| Different words | 7 / 18 | 18 / 18 | 18 / 18 |
| Another language | 1 / 22 | 13 / 22 | 12 / 22 |
| A note on the topic, but not the answer | 12 / 12 | 12 / 12 | 12 / 12 |
| Unrelated | 11 / 11 | 11 / 11 | 11 / 11 |

The rules: at least 10 more right in rows 2 and 3 (it was 23), at most 1 lost in row 1 (0), at most 2 more invented answers (0),
no restricted note shown (0). Every wrong answer was a miss of the search: the note was not among those shown.

"As built" repeats the test on the finished code, with the smaller int8 model and the real output of `search_memory`. It uses the
same questions, so it checks the code and is not new evidence.

## Limits
- **More notes make other languages harder.** With 101 notes instead of 27, "different words" stays at 18 of 18 (17 on Linux), but
  "another language" falls from 12 to 6 of 22 (7 on Linux). The int8 model rounds a little differently on each processor. The model prefers notes in the language of the question.
- The same AI assistant wrote the notes, the questions and the code. One model answered, once. The notes are short.
- The questions were fixed in a local git repository before each run. You cannot check that from here, only repeat the runs.

## Run it
```bash
pip install -r requirements.txt -r requirements-meaning.txt
scripts/get-model.sh                                                    # 135 MB from Hugging Face, hashes are checked
MEMORY_MODEL_DIR=./model python -m eval.meaning                         # both rounds, no AI agent
MEMORY_MODEL_DIR=./model python -m eval.meaning answers                 # round 2 with Claude, on your own account
```
The tables above used the full model (470 MB), except "As built". Without a cut-off, the int8 model finds 4 fewer of 60 in
round 1 and the same number in round 2. The script leaves out the store's own index
and rule files, as the server does, so "no cut-off" comes out a little higher than in the table above.
Raw output of the runs: [`results/`](results).
