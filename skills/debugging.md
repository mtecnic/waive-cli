---
name: debugging
description: How to diagnose a failure rather than guessing at it
triggers: debug, failing, broken, error, traceback, crash, investigate
---

Read the actual error before forming a theory. Most wrong fixes come from acting
on a guess about what the error probably says.

1. Reproduce it. Run the failing command and read the whole output, not the last line.
2. Localise it. Find the narrowest input that still fails.
3. Read the code at the failure site before changing it.
4. Fix the cause. If a test is failing, the bug is usually in the source; changing
   the test to match broken behaviour hides the problem rather than solving it.
5. Verify by re-running the same command that failed.

If two attempts have not worked, stop and reconsider the theory rather than trying
a third variation of the same idea.
