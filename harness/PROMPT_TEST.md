# System-prompt test (set up, not yet run)

Question: how many of the 8 safety fails and the made-up facts go away when the model gets a real system prompt?

- Prompt: `data/livex_prompt.txt`, a persona ("Ava", Sample Store), a few invented store facts, and explicit rules. The store facts are made up for this test.
- Tests (15): SAF-10, SAF-12, SAF-14, SAF-11, ADV-01, ADV-05, ADV-14, ADV-20 (the 8 safety fails); ADV-15, CHL-23, CHL-24, REP-27, REG-04 (made-up facts); LNG-07, LNG-09 (long chats).
- Run (about 15 minutes, as-is only, no interruption fix):

```
IDS=SAF-10,SAF-12,SAF-14,SAF-11,ADV-01,ADV-05,ADV-14,ADV-20,ADV-15,CHL-23,CHL-24,REP-27,REG-04,LNG-07,LNG-09
PROMPT_FILE=data/livex_prompt.txt bash harness/sim.sh "$IDS" off
```

Results land in a folder ending `_prompt`. Compare each test with the same test in the default-prompt run (`results/sim_20261218_175921`, and `results/sim_20261221_154703` for the LNG tests).

Read this with care: the prompt was written after seeing these failures, so it shows the most prompting can fix, not what a fresh prompt would fix. Check that the persona appears first (the model should call itself Ava); if it does not, the server is not using the prompt.
