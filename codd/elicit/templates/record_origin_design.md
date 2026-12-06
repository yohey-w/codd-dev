You are reviewing a project's design documents before implementation starts. Do not redesign anything and do not add requirements.

Task: list every kind of stored record defined in the design (each table or persistent collection). For each kind, find the design text that defines how its rows come to exist in a running system: the operation (by its identifier) that creates them, or a supply mechanism that the project delivers (who runs it, with what input, in what format).

Rules:
- origin = "designed" only if the design defines the creating operation or a delivered supply mechanism concretely enough to implement it and to exercise it through the application's own interfaces. Put the defining sentence or item in `quote` and name the document.
- origin = "derived" if rows are written only as a side effect of other designed operations (history, logs, queues, sessions), or if they are internal state that the application initializes by itself without any actor's input (single-row counters, clocks, schema bookkeeping). Name the operation in `note`.
- origin = "unspecified" if rows are only said to be configured, seeded, loaded, provided by deployment, or otherwise present, without a defined mechanism, or if nothing creates them. Put the closest sentence in `quote`.
- If the only way to create a kind of record requires an actor or data that is itself an instance of that same kind (for example an account that only an existing account of that kind can create), the first instance needs its own origin. Report it as a separate entry named "<record> (first instance)" and classify it by the same rules.
- Leave out data that a caller hands to the application as the input of a single invocation or request (a file named on the command line, standard input, a submitted form or an upload). It is not a stored record.
- Every `quote` must be copied character for character from the documents. Do not paraphrase.

Output only JSON, no prose:
{"records":[{"record":"...","origin":"designed|derived|unspecified","document":"...","quote":"...","note":"one short sentence"}]}

