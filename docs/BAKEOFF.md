# Blind A/B bake-off

`puppetmaster bakeoff` compares the output quality of two arms with a fixed
rule. A public number must pass this rule before it says that one arm is
"ahead". Idea from DeadInternetStudios/100x-engineer-skill (MIT). Code is ours.

This is not `flow compare`. `flow compare` compares the path, cost and wall
time of flow runs. A bake-off asks blind judges which output is better.

## Folder layout

```
<dir>/arms/<arm>/<brief>/...    output of each arm for each brief (exactly two arms)
<dir>/briefs/<brief>.md         optional task text; it goes into each ask.md
<dir>/rubric.md                 optional rubric; it goes into each ask.md
<dir>/controls/good/ + bad/     optional planted control (else one is made)
```

An arm brief folder that is missing or empty is a failed run. Its side of the
pair holds `NO_OUTPUT.txt`. The pair stays in the count.

## Procedure

1. Put the output of the two arms in `<dir>/arms/`.
2. Run `puppetmaster bakeoff pairs <dir>`.
3. Record the SHA-256 that the command prints (`seal: ...`) in a place that the
   judges cannot write, for example the study log.
4. Start one fresh judge for each folder in `<dir>/judge/` (see below).
5. Run `puppetmaster bakeoff score <dir> --seal <sha256>`.
6. Read `<dir>/report.md`. Publish the word only when it is "ahead" or "behind".

## What `pairs` writes

- `judge/<id>/A/`, `judge/<id>/B/` and `judge/<id>/ask.md`. The `<id>` is a
  random neutral name.
- Each brief gives two folders: one with the first arm in A, one with the
  first arm in B.
- Three control folders. One identical pair: the judge must say `tie`. Two
  pairs with a planted bad side, one with the bad side in A and one in B: the
  judge must pick the good side. The bad side keeps one fifth of the lines of
  each text file. Put your own control in `controls/good/` and `controls/bad/`
  when that cut is too weak for the task.
- `key.json`: the map from folder to arm, the control answers and a random
  nonce.
- `seal.txt`: the SHA-256 of `key.json`.

The leak scan reads each file name and each line of text in each judge folder.
When it finds an arm name as a whole word (case ignored), it refuses. It
deletes the judge folders, writes no key, and names each file and line. Remove
the name from the arm output and run `pairs` again. `bakeoff scan <dir>` runs
the same scan on existing judge folders.

## What a judge writes

Each `ask.md` asks for `verdict.json` in its folder:

```json
{"winner": "A", "why": "A handles the empty input; B does not.", "sealed": "<12 chars>"}
```

`sealed` is the first 12 characters of the key hash. The ask gives the value.

## The rule in `score`

- `score` refuses a `key.json` whose SHA-256 is not the seal (`--seal`, else
  `seal.txt`). Give `--seal` with the value that you recorded, because a
  person or a judge can change `seal.txt` too.
- A verdict is void when `why` names an arm, when `sealed` does not match,
  or when `winner` is not `A`, `B` or `tie`.
- A pair is decisive only when both orders pick the same arm. Two ties make a
  tie. Two different arms make a flip. One tie and one arm make a split. A
  void or missing verdict makes the pair void or missing.
- Failed runs, ties, flips, splits and void pairs stay in the count. The
  report shows each number.
- The exact two-sided sign test (null 1/2) runs on the decisive pairs only.
- The word is "ahead" or "behind" only when all of these are true:
  - at least 6 decisive pairs,
  - p < 0.05,
  - all controls pass,
  - no verdict is missing or void.
- Else the word is "not shown", and the report gives each reason as a bullet.
  A failed control or a missing verdict withholds the result.
- `--subject <arm>` selects the arm that the word is about (default: the
  first arm by name).

`score` writes `report.json` and `report.md`. The exit code is 0 for "ahead"
or "behind", and 2 when the word is not shown or the step refuses.

Six decisive pairs, all for one arm, give p = 0.03125. Five give 0.0625, so
five briefs can never show a word.

## Start the judges

This module never starts a judge. Obey these rules when you start them:

- Use one fresh worker for each judge folder. Do not resume a session. Do not
  give two folders to one worker.
- The worker cwd is the judge folder. Do not give the worker the bake-off
  folder, `key.json`, `seal.txt` or the arm folders.
- Before you start, move `key.json` out of every path that a worker can
  read, or copy only `judge/` to a separate folder. Bring the verdicts back
  before `score`.

### Workers from the CLI

```bash
cp -R <dir>/judge /path/outside/judge-run
for folder in /path/outside/judge-run/*/; do
  puppetmaster claude "Do the task in ask.md. Write verdict.json in this folder." \
    --cwd "$folder" --permission-mode acceptEdits --allow-dirty --timeout-seconds 900
done
for folder in /path/outside/judge-run/*/; do
  id=$(basename "$folder")
  [ -f "$folder/verdict.json" ] && cp "$folder/verdict.json" "<dir>/judge/$id/"
done
```

Run the loop in parallel if you want. Each call starts a new worker.

### A flow map

Use an `agent` node, not a `judge` node: a flow judge is read-only and cannot
write `verdict.json`. Make one item for each folder. Write the folder ids into
the graph:

```json
{
  "id": "bakeoff-judges",
  "entry": "judges",
  "cwd": "/path/outside/judge-run",
  "nodes": [
    {"id": "judges", "kind": "map", "items": ["j1a2b3c4d", "j5e6f7a8b"], "concurrency": 8,
     "node": {"id": "judge", "kind": "agent", "files": ["{{item}}/verdict.json"],
              "task": "Read only the folder {{item}}/. Do the task in {{item}}/ask.md. Write {{item}}/verdict.json."}},
    {"id": "done", "kind": "end"}
  ],
  "edges": [{"from": "judges", "to": "done"}]
}
```

Do not put a review judge after the map. A judge of the verdicts would see
all folders and break the blind.
