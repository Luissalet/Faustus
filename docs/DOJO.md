# Dojo

Open **Dojo** in the Studio sidebar, or find it under **More** on a phone. Each station has its own exams, review history, lessons and grade.

## Exams and reviews

- An exam has a station, assignment, passing criteria, fixed inputs and optional automatic checks. A revision can cite its predecessor. Each attempt stays attached to the exact revision. The teacher can inspect the input references and their fingerprints before launching.
- Select an enabled local endpoint and model and choose **Launch exam**. A fresh session uses the assignment language, declared inputs and the station lessons present at launch. The answer key and passing criteria stay on the teacher side.
- `read_exam_input` returns the named fixed input. For a replay exam, the other tools return observations recorded in the exam snapshot. A replay measures what the model retrieves, says and checks when given that record. A fresh run of an original production tool requires its own test environment. The Dojo never starts an app or changes a production order to replay an observation.
- An attempt records its elapsed time, model, endpoint, round count, provider token counts when reported, stop reason, response, automatic checks, and executed tool arguments and responses. A historical import preserves its source, the recorded measurements and whether the attempt was coached. Token peaks and provider totals are shown separately.
- The teacher opens the response and tool evidence, then enters a verdict, overall mark, four reliability scores and feedback. The four scores cover the assignment, truthfulness, tool use and what the learner did when unsure. Further reviews preserve the earlier records. A historical review can leave an unknown dimension unscored.
- The model comparison shows the latest finished attempt per model and endpoint for the selected revision. Fresh attempts with different lesson contents, historical attempts and coached retries appear in separate groups.

## Lessons and station grades

A lesson records the correction, reason and evidence. Publishing it creates a native skill, active instruction or durable memory, with its destination identifier visible in the Dojo. Subsequent attempts for that station read the current contents from those stores. Normal learning retrieval can also use these entries outside the Dojo, independently of the model used when the lesson was taught.

The station grade starts at **Observes a teacher**. The rest of the ladder is **Works with full review**, **Works with sample review** and **Reviews others**. A proposal cites existing marks from that station and explains the change. Applying it in Studio records the previous grade and keeps the evidence. This grade is a record of supervision within the Dojo.

## Agent tools

The built-in MCP server `dojo` uses the same `/api/dojo` resources as Studio. An external MCP client can use `FAUSTUS_URL` and an owner-issued token with `agents:dispatch`. The built-in server uses the existing internal connection.

| Tool | Action |
| --- | --- |
| `dojo_list`, `dojo_attempt` | Read the catalogue, assessments and tool evidence |
| `dojo_exam_create` | Save an exam or a new revision with `previous_id` |
| `dojo_exam_import` | Import the input of a finished skill test or an existing model benchmark case |
| `dojo_launch`, `dojo_stop` | Launch an attempt for a model and endpoint, or stop it and keep its evidence |
| `dojo_mark` | Record a review of a finished attempt |
| `dojo_attempt_import`, `dojo_mark_import` | Import sourced historical data and a teacher's assessment |
| `dojo_teach` | Publish a correction into skills, rules or memory |
| `dojo_grade_propose` | Propose a station grade with evidence |
| `dojo_undo` | Undo a write with its returned token, in reverse dependency order |

Creation and launch return a record and an undo token. Stop is an interruption of the running attempt. Once stopped, its launch token can withdraw the record. A lesson undo also withdraws its native entry when that entry still matches the published lesson.

## Existing banks and installation data

The skill-bank import reads the finished test and its baseline receipt, freezes its arguments and skill revision, and carries the receipt reference into the exam. The model-benchmark import uses the existing case reader and answer checker. Configure `FAUSTUS_DOJO_BENCHMARK_URL` and the existing evaluation token for a running benchmark service. Imported cases retain the benchmark's original messages and use its checker when available.

Installations import their own historical exams and reviews through the Dojo tools. Keep source files and answers in the installation's data storage. The product repository contains the Dojo implementation and tests. This lets the same build start with an empty catalogue on a new installation and show sourced records on an existing one.
