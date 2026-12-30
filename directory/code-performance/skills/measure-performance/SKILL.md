---
name: measure-performance
description: Make code faster, cheaper or lighter on memory and prove it with measurements. Use when asked to optimize or speed up code, lower a cloud bill or hosting cost by using less compute, reduce CPU, memory or energy use, find which requests of a web service cost the most, choose the more efficient of two versions, or check whether a change made code slower.
---

# Optimize by measuring

Changes that look faster often are not. Keep an edit only if a measurement shows it helped.

Measure with the `code-performance` command below. It runs on the user's own machine and prints one JSON report.
It needs Linux or macOS and uv. If uv is missing, tell the user and link to
https://docs.astral.sh/uv/getting-started/installation/ instead of installing it yourself. If the `measure`,
`compare` and `measure_service` tools are available, use those instead: the reports are the same.

Each run repeats the command several times, with the user's permissions and no sandbox. Choose one that is safe to
repeat, and allow it several minutes before timing out.

1. **Pick the command.** Use one that spends its time in the code being changed and fails if
   behaviour breaks: a focused test or a small benchmark, ideally at least half a second long.
   A whole test suite can hide the change.
2. **Anchor.** Measure that command with a new label before editing anything:

   ```bash
   uvx code-performance@0.2.0 measure --label parse-speed -- pytest tests/test_parse.py
   ```

3. **Find the cost.** The report says how much the command uses, not where. Use a profiler
   if the hot spot isn't obvious.
4. **Make one change.**
5. **Measure again** with the same command and label. Keep the change only if `passed` is
   true, the saving is marked significant, and nothing else got meaningfully worse. Otherwise
   revert it.
6. **Repeat** while the last step was a significant gain.
7. **Never finish on an unmeasured edit.** The final code must be code you measured.

## Compare two versions

Give the original first and the new version second:

```bash
uvx code-performance@0.2.0 compare ../original . -- pytest tests/test_parse.py
```

If `comparable` is false because a run failed, don't recommend that version, even if it fails only sometimes. If a
Python package is installed in editable mode, both sides may import the same copy: give each its own environment, or
set `PYTHONPATH` in the command. If you expected a change and see none, break the new version and check that it fails.

## Measure a web service or API

List real requests in a file, one per line, such as `GET /items`. For more control, use one JSON object per line:

```json
{"name": "search", "path": "/search?q={q}&page={page}", "weight": 3, "vary": {"q": ["red", "blue"], "page": "1..500"}}
```

`weight` says how common a request is. Leave out any request that isn't safe to send over 10,000 times. Where real
requests differ, `vary` their values: repeats of one request make a cache look almost free.

Run it once to see which requests cost the most, and work on those. The start command must stay in the foreground and
listen on the port it is given:

```bash
uvx code-performance@0.2.0 service --requests requests.txt -- 'python app.py --port {port}'
```

Then compare the original, for example in a git worktree, with the edited copy:

```bash
uvx code-performance@0.2.0 service --requests requests.txt ../original . -- 'python app.py --port {port}'
```

Keep the change only if `passed` is true (no request failed), `cheaper` names the requests you meant to improve,
`costlier` is empty, and `response_differs` is empty or expected. If `response_varies_by_itself` isn't empty, leave
out the text that `response_examples` shows with `--ignore`, and run it again.

## Read the report

**For a job or worker**, pass `--units`, the number of items one run handles, to get cost per item.

**Signs differ.** In `measure`, a positive saving is good. In `compare` and `service`, a negative change is
good, because it means the new version uses less.

**Short runs.** Memory marked `too_few_samples` isn't evidence. Don't quote it. If
memory matters, use a larger input: repeating a small one doesn't raise the peak. Size the
command so that it is still long enough after the edit makes it faster.

Report the before and after figures, the command they came from, and anything the report
withheld. If you added a cache, or `identical_sends` is high for the requests that improved most, say
separately what is saved on requests that don't repeat. If nothing helped, say so and leave the code as it was.
