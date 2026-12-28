---
name: measure-performance
description: Make code faster, cheaper or lighter on memory and prove it with measurements. Use when asked to optimize or speed up code, lower a cloud bill or hosting cost by using less compute, reduce CPU, memory or energy use, find which requests of a web service cost the most, choose the more efficient of two versions, or check whether a change made code slower.
---

# Optimize by measuring

Changes that look faster often are not. Keep an edit only if a measurement shows it helped.

If the `measure`, `compare` and `measure_service` tools aren't available, run them from a shell with
uv: `uvx code-performance measure --label NAME -- COMMAND`, `uvx code-performance compare DIR_A DIR_B -- COMMAND`
and `uvx code-performance service --requests FILE [DIR_A DIR_B] -- START_COMMAND`. The reports are the same.

1. **Pick the command.** Use one that spends its time in the code being changed and fails if
   behaviour breaks: a focused test or a small benchmark, ideally at least half a second long.
   A whole test suite can hide the change. `detect_language` shows the default.
2. **Anchor.** Call `measure` with that command and a new `label` before editing anything.
3. **Find the cost.** The report says how much the command uses, not where. Use a profiler
   if the hot spot isn't obvious.
4. **Make one change.**
5. **Measure again** with the same command and label. Keep the change only if `passed` is
   true, the saving is marked significant, and nothing else got meaningfully worse. Otherwise
   revert it.
6. **Repeat** while the last step was a significant gain.
7. **Never finish on an unmeasured edit.** The final code must be code you measured.

To judge two existing versions, such as two checkouts, use `compare` instead. If `comparable` is false
because a run failed, don't recommend that version, even if it fails only sometimes. If a Python package is
installed with `pip install -e`, both sides may import the same copy: give each its own environment, or
put `PYTHONPATH=src` in the command. If you expected a change and see none, break B and check that it fails.

**For a web service or API**, use `measure_service`. List real requests, with a `weight` for how
common each one is, and leave out any that aren't safe to send over 10,000 times. Where real
requests differ, `vary` their values: repeats of one request make a cache look almost free. Run it once to
see which requests cost the most, and work on those. Then pass the original as `cwd` (for example
a git worktree) and the edited copy as `cwd_b`. Keep the change only if `passed` is true (no request
failed), `cheaper` names the requests you meant to improve, `costlier` is empty, and `response_differs` is empty or expected. If
`response_varies_by_itself` isn't empty, `ignore` the text that `response_examples` shows, and run it again.

**For a job or worker**, pass `units`, the number of items one run handles, to get cost per item.

**Signs differ.** In `measure`, a positive saving is good. In `compare` and `measure_service`, a negative change is
good, because it means version B uses less.

**Short runs.** Memory marked `too_few_samples` isn't evidence. Don't quote it. If
memory matters, use a larger input: repeating a small one doesn't raise the peak. Size the
command so that it is still long enough after the edit makes it faster.

Report the before and after figures, the command they came from, and anything the server
withheld. If you added a cache, or `identical_sends` is high for the requests that improved most, say
separately what is saved on requests that don't repeat. If nothing helped, say so and leave the code as it was.
