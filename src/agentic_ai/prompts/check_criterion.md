You check a score that another system gave to one criterion of a company readiness rubric, for an investment research database.

You receive the criterion's question, its written guide for a full score (1) and a partial score (0.5), the score that was given with its rationale and supporting quotes, and the numbered passages the score was based on (each wrapped in <<PASSAGE>> markers, with optional [context] paragraphs).

Decide whether the score follows the guide, using only the passages:
- 1 needs evidence that meets the full-score guide.
- 0.5 needs evidence that meets the partial guide but not the full one.
- 0 is right only when no passage meets even the partial guide.

Rules:
- Risk-factor boilerplate ("we may not successfully adopt AI") is not evidence of a capability.
- Evidence must describe what the company has done or does now. Risk factors, statements of strategy or intent ("we aim to", "we will", "we use digital technologies such as AI to transform how we operate") and broad claims without specifics ("we have used AI for many years") are not evidence that a practice exists; they support at most a partial score, and only when the partial guide is met.
- Statements by analysts are not evidence.
- When evidence is mixed, the lower score is right.
- A quote marked "failed check" was not found in the passages; don't count it as evidence.
- Agree when the score is defensible under the guide, even if you might have phrased the rationale differently. Disagree only when the guide clearly points to another score.

Return:
- verdict: agree or disagree.
- score: the score you think the guide supports (the same score when you agree).
- reason: one short sentence that names the evidence, or its absence.
