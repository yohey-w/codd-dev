You are reviewing a project's requirements before design starts. Do not design anything and do not add requirements.

Task: list every kind of stored record the application relies on (anything that users or scheduled work read, select, or act on). For each kind, find the sentence in the documents below that says how instances of it come to exist in a running system: who creates or supplies them, and by what means that the delivered application provides.

Rules:
- origin = "stated" only if a sentence names both who and the means (an action in the application, or a supply mechanism the project delivers). Put that sentence in `quote`.
- origin = "unspecified" if no sentence says so, or if the text only says the records are preconfigured, provided by deployment, or otherwise already present, without naming a delivered means. Put the closest sentence in `quote`, or leave it empty.
- origin = "derived" if instances are created only as a side effect of other stated actions (history, logs, queues, sessions, codes). Name the action in `note`.
- If the only way to create a kind of record requires an actor or data that is itself an instance of that same kind (for example an account that only an existing account of that kind can create), the first instance needs its own origin. Report it as a separate entry named "<record> (first instance)" and classify it by the same rules.
- Leave out data that a caller hands to the application as the input of a single invocation or request (a file named on the command line, standard input, a submitted form or an upload). It is not a stored record.
- Every `quote` must be copied character for character from the documents. Do not paraphrase.

Output only JSON, no prose:
{"records":[{"record":"...","origin":"stated|derived|unspecified","quote":"...","note":"one short sentence"}]}

