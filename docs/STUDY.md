# Does measuring help an agent write cheaper code?

We tested this three times: on 24 small coding problems (September 2026), on NetBox, a large
open-source Django application (November 2026), and on two smaller web services (December 2026).
The first two were measured on tuned bare-metal servers, the third on a Mac. We ran them
ourselves, on our own tool.

- **Small problems:** clear benefit for three of four models.
- **NetBox, whole application:** the agents with the server saved the most, but there were
  only three per group.
- **NetBox, repairing a known slowdown:** no difference.
- **Two smaller services:** agents used the server without being told to. Whether they saved more
  because of it is not proven.

# Part 1: small problems

## What we did

Four models solved 24 problems from [EffiBench](https://arxiv.org/abs/2402.02037), a set of
LeetCode problems with human reference solutions. (30 were sampled; 6 were dropped because
the reference solution itself failed when measured.) Then each model was asked to make its
own solution more efficient, in two ways:

- **Asked:** two rounds of "make it more efficient", with no measurements.
- **With the server:** the same request, plus this server's `measure` and `get_baseline`
  tools and up to six measurements.

Every solution was run five times on pinned cores. A solution that failed its tests got no
credit. "Change" is the difference in CPU time saved relative to the human solution, in
percentage points, against the model's first answer. Positive is faster.

## Results

| Model | Asked: median change | Asked: correct solutions broken | Server: median change | Server: faster / slower by over 5 points | Server: correct solutions broken |
| --- | ---: | ---: | ---: | ---: | ---: |
| Claude Opus 5 | +0.3 | 3 of 22 | **+29.1** | 17 / 0 | 0 of 22 |
| Claude Fable 5.1 | −0.3 | 4 of 22 | **+19.4** | 14 / 2 | 0 of 22 |
| GPT-5.5 | +0.2 | 3 of 22 | **+28.6** | 17 / 1 | 0 of 22 |
| GPT-5.3 Codex | +2.1 | 3 of 23 | +0.8 | 9 / 3 | 0 of 23 |

For the first three models the gain with the server is unlikely to be chance (sign test,
p < 0.005). For GPT-5.3 Codex it could be (p = 0.15). That model measured its first answer
once and then submitted an unmeasured edit on every task. When the client insisted that the
final answer be measured, its median change was +4.1 points (11 faster, 2 slower,
p = 0.02).

Medians cover the solutions that passed before and after. The numbers can be recomputed
from [study/results-2026-09.csv](study/results-2026-09.csv), which has one row per
condition, model and task.

## Limits

- **24 small, public problems.** The models may have seen them. Trust the direction more
  than the decimals.
- **The server also reports failing tests.** "Asked" got no such feedback, so part of the
  drop in broken solutions may come from that rather than from the cost figures. In a third
  condition, where the report was simply fed back to the model, 1 to 3 correct solutions per model still broke and medians rose by 4 to 22 points. (That condition is not in the data file.)

# Part 2: NetBox

[NetBox](https://github.com/netbox-community/netbox) is a network inventory application
with a REST API, a GraphQL API and web pages. All agents were Claude Opus 5.5, in three
groups: no measuring tool, a simple comparison script, or this server.

## Making the whole application cheaper

Nine agents each got the full codebase, an 80-request workload, and the brief "make it cost
less to serve, with every response the same". Nobody told them where the cost was. We then
measured each version on those requests and on 60 the agents had never seen.

| Group | CPU saved, given requests | CPU saved, unseen requests | Versions that passed every test |
| --- | ---: | ---: | ---: |
| No tool | 19.5% (15.7–25.8) | 7.8% (4.4–12.6) | 1 of 3 |
| Comparison script | 20.1% (12.3–25.2) | 10.8% (2.6–16.8) | 2 of 3 |
| **This server** | **29.0%** (24.9–31.3) | **16.5%** (12.6–19.2) | **3 of 3** |

Figures are means, with the range over three agents. Each agent's result is in
[study/agents-2026.csv](study/agents-2026.csv); the raw measurements are not published. All nine versions returned identical
responses to all 140 requests, and none made a request more expensive.

**Read this as promising, not proven:**

- Three agents per group is too few to rule out chance, and the ranges overlap.
- Only the server group was told that it had to measure each change. Some of the gain may
  come from that instruction.
- All three server agents reported that the server couldn't tell them which request or
  function was expensive. They found that with a profiler, and used the server to confirm
  that CPU was the problem and to check their changes. `measure_service`, which does report each
  request, was added after this test.
- Seven of the nine versions, including all three from the server group, keep some data
  derived only from code in memory between requests. We allowed that. Under a stricter
  reading of our own rules, those seven would be rejected.

## Repairing a known slowdown

Agents were given one of 12 changes that had made some requests slower, and told which
requests. Across the nine changes with a clear added cost, the median share recovered was
88% with no tool, 92% with the script and 91% with this server. When the agent already knows
where to look, the server made no measurable difference.

## What a whole-run figure can miss

We replayed 25 known performance fixes against a general 80-request workload. Comparing
only the total cost of each run, as `measure` and `compare` do, detected none of them. Comparing each
request separately, as `measure_service` now does, detected 9. With requests written for each
change, it detected 20. Measure what the change touches.

Those figures come from the study's own replay scripts. Later we ran `measure_service` itself on 18 of the 25
fixes, those whose requests only read, with 49 of the requests written for them. It found a saving in 11, the same
11 that the scripts find on these requests. On identical code it reported no change in CPU time on any of the 49.

The same replay included 25 other changes that weren't meant to affect speed. One, which only added
accessibility labels, made nine pages cost 5 to 8% more CPU. Nothing about the change suggested it, and
comparing each request showed it.

# Part 3: two smaller web services

We gave 12 agents (Claude Opus 5.6) the code of a working service and asked them to make it cheaper to
run with every response unchanged: [Datasette](https://github.com/simonw/datasette) 0.65.7 (Python) or
[Shiori](https://github.com/go-shiori/shiori) 1.8.0 (Go), both on SQLite. Half had this server's plugin
installed. The brief didn't mention it. We scored the results with separate scripts, on requests
the agents never saw.

| Service | Plugin | CPU saved, 300 different requests | CPU saved, 30 repeated requests |
| --- | --- | ---: | ---: |
| Datasette | with | 68% (60, 72, 73) | 84% (83, 83, 85) |
| Datasette | without | 60% (50, 61, 68) | 85% (82, 85, 88) |
| Shiori | with | 75% (74, 75, 76) | 75% (74, 76, 76) |
| Shiori | without | 71% (67, 69, 77) | 76% (67, 69, 93) |

Figures are means, with each agent in brackets, also in [study/agents-2026.csv](study/agents-2026.csv).
The raw measurements are not published. Repeated requests favour agents that added a cache.

- **All six agents with the plugin used `measure_service` unprompted** and compared the original
  with their changed code.
- **The difference in savings could be chance.** Shuffling the group labels gives a gap this large 12% of
  the time.
- **Agents without it wrote their own comparison scripts,** and those worked.
- **It caught a changed page.** One agent ran it on a larger database, saw that a response differed, and
  fixed it.
- Agents with the plugin took longer (21 minutes against 15) and cost slightly more ($3.06 against $2.85).
- The projects' own tests passed for all 12, and none of the 300 responses changed. In the repeated set
  one response did, for an agent with the plugin that ran out of budget: a row count that the
  original leaves out after a time limit now sometimes appears.

**Limits:** three agents per group and service, one model, one computer. `vary` and `ignore` were added after watching
earlier agents on these same two services. The agents were asked to cut costs, so this doesn't show what
happens during ordinary work.
