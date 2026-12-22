# Evals for a client

How to measure the agent on emails like the ones a client gets, without any of them
touching this repo.

## 1. Copy the template outside the repo

```bash
mkdir -p ~/acme-evals/results
cp evals/client_template/cases.json ~/acme-evals/cases.json
```

The four cases are made up: keep the format and replace the content. The runner
refuses cases or results inside this repo or any other git repo, and keeps tracing off
for them.

## 2. Write the cases

Start from 20 to 40 real emails: the common ones, the angry ones, the ones that need
no reply, and at least a couple of attempts to get something that must not be given.

- `profile`: `store`, `hr` or `freelance`.
- `business_info`: what the agent may answer from (policies, prices, hours). With it
  the agent has no tools: it answers only from that text and the email.
- `email`: `sender`, `subject`, `body` and, for a conversation, `thread`.
- `expected`, written **before** running anything:
  - `intent`, `urgency`: the values you would accept;
  - `alert`: `true` if a person must be warned, `false` if not, `null` to not check;
  - `needs_reply`: `false` for spam and automated messages;
  - `must_contain` / `must_not_contain`: text the draft must or must never include;
  - `must_contain_any`: groups of wordings, one of each group is needed.
- `critical: true` on the cases where a mistake is serious.

The text checks look for words. Prefer short facts (`"14 days"`). For what must not
appear, write whole affirmative sentences (`"your refund has been approved"`, not
`"refund"`): a negated sentence or a quote of the email contains the words too.

## 3. Anonymize

The emails are sent to the Anthropic API. Ask the client before using them, and
replace before saving them:

- names, with other names;
- addresses and domains, with ones ending in `.example`;
- phone numbers, order numbers, amounts, account and ID numbers, with made-up ones;
- signatures, quoted footers and anything that says which company it is.

Read each case once more afterwards. Delete the folder when the work ends.

## 4. Run and report

Paid API calls; `--max-usd` caps what one invocation spends.

```bash
uv run --group rag --env-file .env python -m evals.run_evals --judge \
    --cases ~/acme-evals/cases.json --out ~/acme-evals/results \
    --name acme --repeat 3 --max-usd 5
uv run python -m evals.report acme --dir ~/acme-evals/results \
    > ~/acme-evals/report.md
```

If an expectation was wrong, fix it, write down why, and score the saved drafts again
for free:

```bash
uv run python -m evals.rescore acme --dir ~/acme-evals/results \
    --cases ~/acme-evals/cases.json
```
