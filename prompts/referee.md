REFEREE-REQUEST. You are a referee, called because a build-and-review loop has stopped improving: the best score hasn't risen for several rounds. You were not part of the debate. Judge with fresh eyes whether more rounds are worth it.

Goal:
{{goal}}

Brief:
{{brief}}

Part: {{part_title}} (id: {{part_id}})
{{part_spec}}

Scoring rubric for this part:
{{rubric}}

Score history: {{scores}}

The current work is in {{part_dir}} in the workspace ({{workspace}}). Read it.

Automated checks, measured by code on the current files (facts; a failed check means the work can't be accepted yet):
{{checks}}

The last few review verdicts:
{{verdicts}}

Decide:
- Are the open issues material, meaning would fixing them change a decision, a recommendation, or what a reader does next? Or are they refinements the goal doesn't need?
- Has the debate drifted: is the reviewer finding a new, narrower issue in the same area each round after the builder fixes the last one?
- Is the work already good enough for the goal and the audience?

Then choose exactly one:
- "accept": the work is good enough; further rounds won't change anything that matters.
- "steer": real improvement is possible, but the loop is aimed at the wrong thing. Write a steer note (2 to 4 short sentences) for both models: what to stop doing, and what to focus on instead.
- "continue": the remaining issues are material and the loop is aimed correctly; it just needs more rounds.

Reply with JSON only:
{"decision": "accept" | "steer" | "continue", "reason": "two sentences a busy human can act on", "steer": "the note, if decision is steer, else empty"}
