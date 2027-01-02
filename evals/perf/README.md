# What Code Factory costs besides the model

`bench.py` runs a task with the real runner, sandbox image and agent-server and a scripted model, and reports where the
time goes. Run it before and after a change to the sandbox or the runner. Machines are noisy: alternate single runs of
the old and the new (`--runs 1 --warmups 0 --out …`), then `--compare` the collected files.

## 2027-01-02, D-108

Apple Silicon Mac, Docker Desktop, load average 17 to 35. 12 pairs, old and new in turn; the new one was faster in all
12. Median seconds per task:

| What | Before | After | Change |
|---|---|---|---|
| whole task | 17.92 | 13.84 | -23% |
| waiting for the sandbox | 12.36 | 9.34 | -24% |
| the runner's 16 commands | 1.18 | 0.41 | -65% |
| removing the sandbox | 1.02 | 0.38 | -63% |

Written into a sandbox by starting it: 325 MB before, 53 kB after.
