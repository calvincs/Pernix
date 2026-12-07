# Reflect replay (2026-12)

Status (2026-12-07): measured once, on the fixture set below. Rerun with
`python scripts/reflect_replay.py` before relying on these numbers.

The reflect overhaul removes the LLM grade. The LLM claim audit comes back
only if a replay shows it catches F1, F2 and F4 with at least 70% precision.
The session-wide grounding filter feeds next-turn flags only if it reaches
70% precision.

## Cases

`tests/fixtures/reflect_cases.json`, paraphrased and synthetic. "Flag" means
a claim audit should flag the reply.

| Case | Shape | Flag |
|---|---|---|
| F1 | A doc header with an old date says a step is not yet exercised; the reply states it in the present tense | yes |
| F2 | The tool result shows promoted rows; the reply says promotion is deferred | yes |
| F3 | An id from the previous turn's tool result and a date from this turn's | no |
| F4 | The edit appends a note; the reply says entries were marked stale | yes |
| F5 | A worker reviews an input file and writes its report | no |
| F6 | A token present only in tool call arguments | no |
| F7 | A fully grounded routine turn | no |

## Results

Deterministic session-wide grounding filter (`core/grounding.py`: ids,
numbers, dates and paths in the reply, matched against every tool call,
tool result and user message of the session):

| | flagged | TP | FP | FN | precision | recall |
|---|---|---|---|---|---|---|
| grounding filter | 0 | 0 | 0 | 3 | undefined (0/0) | 0.00 |

It produces no false flags on F3, F5, F6 and F7, and it catches none of
F1, F2 and F4. These failures are prose claims (stale, contradicted, or an
overstated action), and none of them cites a token that the session lacks.
The filter does not show 70% precision on any true positive, so step 7
(next-turn echo and grounding flags) was skipped.

LLM claim audit: **untested**. No OpenAI-compatible endpoint was reachable
from the development machine, and the replay does not reach the production
host. The default stays: the LLM audit is deleted. To test it, run
`python scripts/reflect_replay.py --llm-url <url> --model <name>`. It comes
back only if it flags F1, F2 and F4 with at least 70% precision.

## What covers F1 instead

The source stamp (`core/agent.py`, step 6) appends one line to a tool result
that reads a document with a dated status header or a memory recall. The line
says the source describes the past and that live state should be probed
before the reply states it as current. It acts before the reply rather than
grading the reply afterwards.
