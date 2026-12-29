# perf-lint

Static analysis for Odoo ORM performance anti-patterns.

`perf-lint` is a stdlib-only AST linter — it never imports Odoo, never
connects to a database, and has zero dependencies. It parses your addon
source, builds a cross-file registry of models and fields, then walks every
method with a small dataflow scanner that knows which names hold recordsets
and which statements run inside loops. On top of that machinery, a set of
checkers flag the classic ways Odoo code gets slow: queries in loops,
per-record work in `create()`/`write()`/computes, unbounded searches,
missing indexes, and recompute grenades.

## Installation

From this directory (the one containing `pyproject.toml`):

```bash
pip install -e .
# or, isolated:
pipx install -e /full/path/to/cli_tools/perf_lint
```

> **pipx note:** the argument must be a *path* (contain a `/`). A bare
> `pipx install perf-lint` is treated as a PyPI package name and fails with
> "No matching distribution found".

This installs the `perf-lint` command. Without installing, you can also run
it as a module from this directory: `python3 -m perf_lint`.

Requires Python ≥ 3.10.

## Usage

```bash
perf-lint my_addon/                    # lint an addon
perf-lint addon_a/ addon_b/           # several paths
perf-lint --list-checks               # every check + on/off status
perf-lint --explain SD103             # what / why / how to fix
perf-lint . --ignore SD3,SD106        # disable by code prefix
perf-lint . --select SD1              # enable ONLY the SD1xx family
perf-lint . --exclude "*/tests/*"     # skip paths (repeatable)
perf-lint . --format json             # machine-readable output
perf-lint . --fail-on error           # exit 1 only on errors
perf-lint . --severity error          # report only one severity class
perf-lint my_addon/ --addons-path ~/odoo/addons,~/enterprise
                                      # context for cross-file resolution
perf-lint . --plugin my_checks.py     # load external checkers
```

**Lint whole directories, not single files.** The cross-file checks
(SD302, SD304, SD305, SD306, SD402, SD403, SD404, SD601, SD602, SD604) need to see every model definition to
resolve comodels, indexes and unique constraints; linting one file at a
time blinds them.

**`--addons-path`** widens that view without widening the report: the
listed directories (comma-separated, repeatable — same convention as
Odoo's own `--addons-path`) are parsed into the model/field registry so
fields inherited from other addons resolve, but those files are never
scanned for findings and never appear in the output. When a finding would
anchor at a declaration inside the context (e.g. SD302 on a core field
your addon searches), it re-anchors at the usage site in *your* code —
or is dropped when there is no such site.

Not everything under the context paths is parsed. The lint targets'
`__manifest__.py` files (found by walking down through the target
directories, and *up* from them — linting `my_addon/models/` still finds
`my_addon`'s manifest) supply a `depends` list, which is expanded
transitively against the addons found recursively under the context
paths; only those addon directories feed the registry. The directory
holding each target addon acts as one more implicit addons-path entry,
because dependencies routinely live next to the target in the same
custom/OCA folder — but only its *direct* children count (the flat
layout Odoo expects), so a same-named addon buried in an unrelated
project under that parent can't shadow the real trees, while a true
sibling (e.g. your local fork of an OCA module) deliberately does.
Dependencies are
loaded first, so an addon extending a field wins over the one declaring it.
`base` is always
included when present (every module implicitly depends on it), a
dependency missing from the context tree gets one stderr warning, and a
field redefined by a linted addon overrides the context declaration —
so adding `index=True` via `_inherit` silences SD302 as it should.
When no manifest exists in or above the targets, the whole context tree
is parsed instead: a full crawl beats silently losing the registry.
Manifests are read with `ast.literal_eval` — never executed.

### For AI agents

Everything needed to find a problem, fix it and check the fix. Pass
`--format json` or `--json`, and read stdout only: warnings go to stderr.

| Question | Command |
|----------|---------|
| What is wrong in this addon? | `perf-lint my_addon/ --format json` |
| Which methods cost the most, and which lines cause it? | `perf-lint score my_addon/ --top 0 --format json` |
| Why is this method expensive? | `perf-lint score sale.order.action_confirm my_addon/ --format json` |
| What are all of its costs, not only the three biggest? | `perf-lint score sale.order.action_confirm my_addon/ --costs 0 --format json` |
| What does writing this field trigger? | `perf-lint score sale.order.write my_addon/ --fields state --format json` |
| Only the numbers, to compare before and after | `perf-lint score my_addon/ --json` |
| Which lines slow down the most methods? | `perf-lint score my_addon/ --by-line --format json` |
| What does SD101 mean, and how is it fixed? | `perf-lint --explain SD101` |

**Steps**

1. List the lines worth fixing:

   ```bash
   perf-lint score my_addon/ --top 0 --format json | jq -c '.[]
     | {method, score, fixes: [.top[] | select(.gain > 0)
         | {path, line, gain, solvability}]} | select(.fixes != [])'
   ```

2. Take the highest `score` with a high `gain` and a `solvability` of 4 or 5.
   One line can appear under many methods: fixing it improves all of them.
3. Get the `code` of that line from `perf-lint my_addon/ --format json`, then
   run `--explain` on it. Read the code around the line before changing it.
4. Run the same `score` command again: the score should drop to about `after`.

**Fields**

| Where | Field | Meaning |
|-------|-------|---------|
| finding | `gravity` | 1-5, 5 costs the most if left alone |
| finding, cost | `solvability` | 1-5, 5 is the easiest to fix; `null` on a cost without a finding |
| finding | `priority` | `fix now`, `plan`, `quick win` or `low` |
| method | `score` | 1 per query, x10 for each loop around it |
| method | `own` | the part of the score in the method itself |
| method | `solvable` | % of the score that the easy fixes (solvability 4-5) remove |
| method | `after` | score left once the easy fixes are done |
| method | `easy_fixes` | how many easy fixes there are |
| cost | `cost` | its part of the score |
| cost | `gain` | % of the method's score that fixing it alone removes |
| cost | `after` | its cost once fixed |
| cost | `chain` | the calls from the method to the line |

**Shape of the output**

- `perf-lint --format json`: `{"findings": [...], "suppressed": N}`.
- `score my_addon/ --format json`: a list of methods, their costs in `top`.
- `score model.method --format json`: one object, its costs in `groups[].top`.
  `write`, `web_save` and `web_save_multi` without `--fields` give a list
  instead, one entry per field. Several methods give `{"model.method": result}`.
- Only the three biggest costs are listed, per method or per group. `--costs 0`
  lists them all: use it on one method, the output is long on a whole addon.

**Do not conclude too much**

- `solvable: 0` means that no easy fix was found, not that there is none.
- A cost with `loops` above 0 and no `solvability` is often a clean helper
  called in a loop: a real N+1 that no finding reports. Follow its `chain`.
- `gain` is a share of the score, not of the time. Never report it as a
  speedup: measure that with Odoo's profiler.
- Plain linting exits with 1 when it finds something: that is not a failure.
  2 is an error. `score` exits with 0, or 2 for an unknown method or field.
- Do not add `# noqa` to lower a score: it only hides the cost.

### Options

| Flag | Meaning |
|------|---------|
| `--select PREFIXES` | comma-separated code prefixes to enable *exclusively* (`--select SD1` = only SD1xx) |
| `--ignore PREFIXES` | comma-separated code prefixes to disable (`--ignore SD3` kills all SD3xx) |
| `--exclude GLOB` | path pattern to skip — substring or glob, repeatable |
| `--severity CLASSES` | comma-separated severity classes to report (`--severity error` or `--severity warning,error`); the exit code follows what is *shown* |
| `--addons-path PATHS` | comma-separated directories parsed for model/field context only — never linted, never reported on; repeatable |
| `--plugin FILE` | Python file with extra `@register`'d checkers, repeatable |
| `--format text\|json` | output format (default `text`) |
| `--fail-on info\|warning\|error\|never` | minimum severity that makes the exit code 1 (default `warning`) |
| `--list-checks` | table of all checks with their enabled state under the current `--select`/`--ignore` |
| `--explain CODE` | long what/why/fix description of one check |
| `--no-color` | disable ANSI colors (auto-disabled when stdout is not a tty) |

`perf-lint score` takes `--select`, `--ignore`, `--exclude`, `--addons-path`,
`--plugin`, `--format` and `--no-color` too, plus:

| Flag | Meaning |
|------|---------|
| `MODEL.METHOD[,...]` before the paths | explain these methods, ORM side effects included, instead of ranking all of them |
| `--fields NAMES` | with `MODEL.METHOD`: comma-separated fields read or written |
| `--top N` | methods (or fields) to show, 0 for all (default 20, or all with `--json`) |
| `--costs N` | costs to list per method, or per group with `MODEL.METHOD`, 0 for all (default 3); no effect with `--json` |
| `--by-line` | rank the lines to fix, not the methods; not with `MODEL.METHOD` nor `--json` |
| `--json` | only `{"model.method": {"score": integer, "solvable": percent}}`; not the same as `--format json`, which has the details |

`.git`, `__pycache__`, `node_modules`, `.venv` and `venv` directories are
always skipped. Unparseable files and nonexistent paths are reported to
stderr, never silently ignored.

### Gravity and solvability

Each finding carries two numbers from 1 to 5, and the text report starts with
the worst:

```
models/order.py:14:13 SD101 query-in-loop error G4 S4 search() runs once per ...
```

- **Gravity**: what it costs if left alone. 5 is a recompute of all siblings,
  4 a query per record, 3 a write per record or a missing index, 1 a sort.
- **Solvability**: how safely it can be fixed. 5 is a one-word edit, 4 a known
  local recipe, 3 needs understanding, 1 needs a redesign or a migration.

Each check has defaults (`--list-checks`), adjusted to the code found:

| Where | Gravity |
|-------|---------|
| two loops deep or more | +1 |
| `create`, `write`, `@api.constrains`, `name_search`, `display_name` | +1 |
| TransientModel | −2 |
| tests, migrations, `*_hook` methods | −2 |

A query in a loop is S4 only when its domain is made of `=` and `in`: that is
one `_read_group()` and a dict lookup. Together they give the `priority`,
counted at the end of the report and present in the JSON:

| | S4–5 | S1–3 |
|---|---|---|
| **G4–5** | fix now | plan |
| **G2–3** | quick win | low |
| **G1** | low | low |

The two are never multiplied: a problem nobody can fix must not look like a
trivial one. They do not change `severity`, the exit code or the score of
`perf-lint score`, which shows next to it how much of it is
[solvable](#scoring-methods). The source cannot tell 3 records from 3 million,
so check the size of the table before a big refactoring.

### Which findings to look at first

Sampled on Odoo Community 19.0; not every hit was read.

- **Usually real**: queries in loops (SD101, SD103-105), `browse(id)` in a loop
  (SD108), `child_of` without `_parent_store` (SD306), `NOT IN (SELECT ...)`
  (SD702), queries in template loops (SD603).
- **Depends on the context**: messages, reports, caches, crons, locks and
  requests (SD109, SD110, SD210, SD213-216, SD405, SD503, SD504, SD701,
  SD703-705). Often deliberate: read the code before changing it.
- **Only matters on large sets**: SD211, SD212 and SD604, the most frequent of
  the `info` checks. Hide them with `--ignore SD211,SD212,SD604`.

### Scoring methods

```bash
perf-lint score my_addon/                       # the 20 most expensive methods
perf-lint score my_addon/ --top 0 --format json # all of them, with the details
perf-lint score my_addon/ --by-line             # the 20 lines to look at first
perf-lint score my_addon/ --costs 10            # the 10 biggest costs of each, not 3
perf-lint score my_addon/ --json                # all of them, score and solvable %
perf-lint score my_addon/ --addons-path ~/odoo/addons,~/enterprise
                                                # follow calls into core too
```

A finding is local; the score follows the calls. Each method gets the cost
of its own code plus that of every method it calls, **multiplied by 10 for
each loop crossed on the way** (up to ×1000). A clean helper running one
`search()` and a clean loop calling it have no finding, but score 10:

```
my.order.confirm  score 10, own code 0, no easy fix found  models/order.py:12
    10  search() in a loop  models/order.py:20
        via my.order._helper
```

`own code` is the method alone; the lines below it are its three biggest
costs (`--costs N` for more, 0 for all), each with the calls that lead there
(`via`, where `.name` is a method of the same model as the one before). A
query, write or flush costs 1; any other finding adds 1 (info), 3 (warning) or
10 (error).

**Solvable** is the share of the score that fixing the easy findings (S4 and
S5) would remove. The number after the arrow is the score left:

```
my.order.close  score 101, own code 1, 89% solvable (-> 11)  models/order.py:30
   100  search() in 2 nested loops  models/order.py:41  fix: -89%, S4
        via my.order._find
     1  search()  models/order.py:33
```

**Fix** is the share of the method's score that fixing this line alone would
remove, with its [solvability](#gravity-and-solvability). Hard fixes have one
too (`fix: -89%, S2`), to tell whether a refactoring is worth it, but only the
easy ones count as solvable. A line without `fix` has no finding.

- Fixing a query in a loop leaves one query, and the loops of the callers.
- "No easy fix found" (0 in JSON and in the tables) does not mean unsolvable: a
  clean helper called in a loop, as above, has no finding, so nothing says how
  hard it is to fix.
- Dependencies are not linted, so their cost counts as not solvable.
- It is an estimate, like the score: it takes every loop as 10 iterations. -90%
  of the score is not 90% less time.
- Loops stop counting after three, so `fix: -0%` is a real fix, hidden by the
  loops of the callers: look at its gain in the method it is in.

**Start with `--by-line` on a whole project.** The most expensive methods often
share the same few lines, and list costs of Odoo itself. `--by-line` shows each
line of your code once, with what it adds to the scores of all the methods that
reach it. A query in a dependency is counted on your line that leads to it, the
closest one in a loop. Costs that no line of yours leads to are left out. The
total ranks lines: methods calling each other count the same query several times.

How the score is counted:

- All overrides of a method are merged, since they all run.
- A loop over `self` does not multiply when the method is called on one record:
  a loop variable, a Many2one of it, `search(limit=1)`, `ensure_one()`. So in
  `for order in self: order.close()`, the `for order in self` of `close()` is
  free, and so is fixing it, as long as `close()` is called one by one.
- What is inside a `raise` is not counted: it ends the loop, unless a `try` in
  the loop may catch it.
- Each method counts once, by its shortest call chain, up to 5 calls away.
- Loops accepted with `# noqa: SD101`, `--ignore` or a chunked `create([...])` do
  not multiply, and `@ormcache` methods are not followed.
- `# noqa: SD101` on a call to a helper in a loop accepts that loop too, though
  linting reports nothing there. In dependencies it is ignored, and so is a
  `# noqa` without codes everywhere.
- A function given to `precommit.add()`, `postcommit.add()` or the rollback
  ones is not counted: it runs later, not where it is defined. It is still
  linted.
- `--select`, `--ignore`, `--exclude` and `--plugin` work as for linting.
  The exit code is always 0.
- `*/tests/*` and `*/migrations/*` are skipped by default. `--exclude` replaces
  that default, so repeat it to keep it:
  `--exclude "*/tests/*" --exclude "*/migrations/*" --exclude "*/demo/*"`.

It is a ranking, not a query count: branches are ignored, and computes or
constraints triggered by the ORM are not followed (see below for those). A
folder named `score` must be linted as `./score`.

### Scores for scripts and CI

`--json` prints the score and the solvable % of each method and nothing else on
stdout, always in the same shape:

```bash
$ perf-lint score my.order.close,my.order.confirm --json
{
  "my.order.close": {
    "score": 101,
    "solvable": 89
  },
  "my.order.confirm": {
    "score": 10,
    "solvable": 0
  }
}
$ perf-lint score my.order.close --json | jq '.["my.order.close"].score'
101
```

- `write` and `web_save` without `--fields` give the numbers of their
  most expensive field.
- Without a method, all of those with a cost are listed, unless `--top` is
  given.
- An unknown method exits with code 2 and prints nothing on stdout. The score
  itself never changes the exit code: the threshold is up to your script.
- `--format json` has more. For each method: `after`, the score left once its
  `easy_fixes` (how many there are) are done. For each query behind the score:
  `gain`, the % of the score that fixing it alone removes, `after`, the cost it
  leaves, and `solvability`, `null` when there is no finding to fix.

### Cache

`perf-lint score` keeps its work in `~/.cache/perf-lint` (or
`$XDG_CACHE_HOME/perf-lint`). For `sale` and its dependencies on Odoo 19:

| Since the last run | Read again | Time |
|--------------------|------------|------|
| nothing changed: any method, `--fields` or format | nothing | 0.4 s |
| you edited a method of your addon | your addon | 1.2 s |
| you changed fields or `_inherit` | your addon, and the files using these fields | 1-2 s |
| you changed a dependency | your addon and that dependency | 1-2 s |
| another project | its addon, and the dependencies never seen before | 1 s if none |
| first run ever | everything | 4 s |

- It goes by the content of the files, perf-lint included, so a score is never
  out of date and there is nothing to clear.
- Each dependency is kept on its own, so projects share those with the same
  code, even from different Odoo folders.
- Changing `--select`, `--ignore` or `--exclude` counts as editing your addon.
  So does going from `score model.method` to `score my_addon/` the first time.
- In CI, keep the folder between runs. Only restore it from a source you trust:
  loading it can run code (it is a Python pickle).
- There is no size limit. An addon like `sale` takes about 1 MB, replaced when
  you score it again after an edit, plus 2 MB for all its dependencies, shared
  by your projects.
- Updating perf-lint or Python empties it at the next run.
- Old versions of a dependency stay, as another project may use them. To free
  the space, delete the folder, or only the old files:
  `find ~/.cache/perf-lint -type f -mtime +90 -delete`.
- When a Python file cannot be parsed its addon is not kept, so every run
  reports it. XML and CSV files are not read, except for `--plugin`: they don't
  change a score.
- Plain linting is not cached.

### Explaining one entry point

```bash
perf-lint score sale.order.write                 # which field is expensive to write?
perf-lint score sale.order.write --fields state
perf-lint score sale.order.web_search_read --fields name,partner_id
perf-lint score sale.order.action_confirm        # any method
perf-lint score sale.order.write,sale.order.create        # several at once
perf-lint score sale.order.write sale_stock      # with this addon instead
```

**Which addons count:** those in the current folder and its subfolders, plus
everything they depend on, plus the `auto_install` addons Odoo would install
with them (listed on stderr). Inside an addon, that addon. Naming addons (or
giving their path) replaces the current folder. Any other addon is left out,
even if it extends the model. Country-specific `auto_install` addons are only
included when a loaded addon is for the same country, since the countries of
your companies are in the database.

**Where dependencies are found:** `--addons-path`, else the `addons_path` of
the nearest `odoo.conf`, `.odoorc` or `odools.toml` in the current folder or
above. A `~/.odoorc` therefore covers every project in your home folder.
`perf-lint score` without a method looks there too; plain linting still needs
`--addons-path`.

With a `model.method` first, the score also follows what the ORM runs without
a visible call, grouped by reason:

| Group | What runs |
|-------|-----------|
| own code | overrides and everything they call, plus the query of the ORM |
| computes read | computes of the unstored fields read |
| recompute | stored fields depending on what is written, transitively |
| record lookup | searches to find the records to recompute, when no One2many leads back to them; an unindexed Many2one costs 3 more |
| constraints, inverse, defaults, ondelete checks | the matching methods |

- **`--fields` matters.** Without it a read counts every unstored compute (an
  upper bound), and `write` / `web_save` show a table of cost per field.
- Supported: `read`, `web_read`, `search_read`, `web_search_read`, `write`,
  `create`, `web_save` (of an existing record), `web_save_multi`, `unlink`.
  For any other method, the fields it reads and writes are followed, and
  their cost is counted under "own code".
- Reading a computed field in a loop counts once, since the ORM computes the
  whole batch, except for `recursive=True` fields.
- `write(vals)` with unknown keys and unresolved `@api.depends` paths are
  listed at the end: a low score with many of them proves little.
- Not covered: `onchange`, `web_read_group`, access rules, Studio fields.

Reading the output, for `sale.order.write --fields state` (the solvable %
and the fixes are left out of these examples):

```
sale.order.write (state)  score 218

   217  own code (100%): the method, its overrides and all they call
       100  create() in 2 nested loops  mail/models/mail_thread.py:3077
            via mail.thread.write > ._message_auto_subscribe > ...
       ...
     1  recompute (<1%): stored fields that depend on what is written
```

Start with the biggest group, then its first line: that is the query to look
at, and `via` is how the method gets there. Here `state` itself costs 1; the
rest is paid by any `write`. Without `--fields`, the `ADDS` column of the table
shows that difference for every field:

```
Writing any field costs at least 217; ADDS is what the field itself is responsible for.

   SCORE   ADDS  FIELD                 BESIDES OWN CODE
     364   +147  message_partner_ids   inverse 160
     354   +137  company_id            constraints 100, recompute 33, record lookup 4
```

Read `ADDS` first: it tells which fields are worth optimising. Then:

- **Compare, do not count.** Every loop is taken as 10 iterations and every
  `if` as true: `sale.order.action_confirm` scores 4367, mostly for a
  confirmation email that is not always sent.
- **Check "Not counted"** at the end. The more it lists, the less a low score
  proves.
- **Confirm with Odoo's profiler** before a big change: the scores were not
  compared with real query counts yet.

Several methods, separated by commas, start with a table of their scores and
solvable %. `--fields` then applies to all of them. In JSON, one method gives
its result alone, several give `{"model.method": result}`.

An unknown model, method or field exits with code 2, before any output.

### Exit codes

`0` — no finding at or above the `--fail-on` threshold.
`1` — at least one finding at or above the threshold (default: warning).
`2` — a path is missing or a file cannot be parsed (whatever `--fail-on` is),
`--explain` was given an unknown code, or `score` an unknown target.

This makes it drop straight into CI:

```bash
perf-lint addons/ --fail-on error --format json > perf_report.json
```

### Suppressing findings

Flake8-style, inline:

```python
tags = self.env["my.tag"].search([])   # noqa: SD201  (known-small table)
whatever = ...                         # noqa          (suppress everything)
```

A `# noqa` without codes may be there for another linter: `perf-lint score`
ignores it and counts the line in full. Only one with codes lowers a score.

Text after the codes is ignored. SD302 is reported on the field, but a `noqa`
on the line of a search accepts that search.

A `noqa` comment on **any physical line of the flagged node** works, so
multi-line calls can carry the comment wherever it reads best:

```python
records = self.env["res.partner"].search(
    [],            # noqa: SD201
    order="name",
)
```

To skip an entire file, put this in its first five lines:

```python
# perf-lint: skip-file
```

In XML, use a comment on a line of the flagged element:
`<!-- # noqa: SD601 -->`. CSV files cannot carry one.

Suppressed findings are counted and reported in the summary line so they
never disappear silently.

## The checks

Codes are grouped by family: **SD1xx** loops/N+1 · **SD2xx** ORM misuse ·
**SD3xx** indexing · **SD4xx** storage · **SD5xx** network ·
**SD6xx** XML/CSV data · **SD7xx** raw SQL. Run `--explain CODE` for the long
version of any of them.

| Code  | Name | Severity | Detects |
|-------|------|----------|---------|
| SD101 | query-in-loop | error | `search`/`_read_group`/`next_by_code`/`exists`/`env.ref`/… executed once per loop iteration |
| SD102 | write-in-loop | error | `create`/`unlink`/`copy` per iteration, `write` as a `warning` since its SQL is grouped at flush; `create([listcomp])` in a loop is recognized as chunked batching and *not* flagged |
| SD103 | query-in-compute | error | per-record query inside a compute method |
| SD104 | query-in-create-write | error | per-record work inside `create()`/`write()` overrides |
| SD105 | query-in-constrains | error | query inside `@api.constrains`; suggests a `models.Constraint` UNIQUE when the domain shape allows it |
| SD106 | raw-sql-in-loop | info | `cr.execute` in a loop — info-only, chunked migrations are legitimate |
| SD107 | flush-in-loop | warning | `flush_*()`/`invalidate_*()` per iteration — defeats write batching and prefetch |
| SD108 | browse-in-loop | warning | `browse(id)` of a single id from the loop, then a field read on it — nothing is prefetched |
| SD109 | message-in-loop | info | `message_post`/`message_notify`/`send_mail` per iteration |
| SD110 | report-in-loop | info | `_render_qweb_*` per iteration |
| SD201 | unbounded-search-all | warning | `search([])` with no domain and no `limit=` |
| SD202 | filtered-after-search | warning | `.filtered()` on a `search()` result — the predicate belongs in the domain; not when all of it needs Python (`clean(r.ref) == ref`, `r._is_late()`) |
| SD203 | len-search | warning | `len(search(...))` — use `search_count()` / `_read_group` |
| SD204 | sorted-after-search | info | `.sorted()` on a `search()` result — the sort belongs in `order=` |
| SD205 | search-for-existence | warning | `search()` result used only as a truth test — add `limit=1` |
| SD206 | sliced-search | warning | `search(...)[0]` / `[:N]` on an unlimited search — every row fetched to keep N; pass `limit=` |
| SD207 | python-agg-after-search | warning | `sum()`/`max()`/`min()` over `mapped()` on a `search()` result — `_read_group` returns the aggregate in one query |
| SD208 | cron-search-no-limit | info | `search()` without `limit=` in a method with `cron` in its name |
| SD209 | filtered-join-in-loop | info | `rows.filtered(lambda r: r.x == item)` inside `for item in ...` — quadratic; use `grouped()` |
| SD210 | write-after-create | warning | `write()` on the record created by the previous statement |
| SD211 | union-in-loop | info | `records \|= record` in a loop — quadratic |
| SD212 | membership-in-loop | info | `record in records` in a loop — quadratic |
| SD213 | offset-paging | info | `search(offset=...)` in a loop |
| SD214 | cron-no-progress | info | method with `cron` in its name that writes in a loop and never commits |
| SD215 | cache-clear | info | `clear_cache()` outside of `create`/`write`/`unlink` |
| SD216 | set-param | info | `set_param()` outside of `res.config.settings` and hooks |
| SD217 | ormcache-on-recordset | warning | `@ormcache('self.ids')` and the like |
| SD302 | unindexed-searched-field | warning | field used in a literal search domain but declared without `index=True` (cross-file; includes Many2one, which Odoo does not index by default; skips Selection/Boolean, company-dependent fields, non-stored compute/related, and columns served by a unique constraint or `models.Index`: the second column of one counts when the first is in the same domain; skips `_auto = False` models, SQL views) |
| SD303 | ilike-domain | info | `like`/`ilike`/`=ilike` in domains (`=like` only with a literal leading `%`), unless the field has `index='trigram'` |
| SD304 | dotted-domain-x2many | info | dotted domain path through a One2many/Many2many — nested sub-select over the whole relation |
| SD305 | order-unindexed-field | warning | `_order` sorts on a field declared without `index=True` — every default list view pays a full sort (cross-file, same skip-list as SD302, plus Many2one) |
| SD306 | child-of-no-parent-store | warning | `child_of`/`parent_of` on a model whose `_name` class was parsed and has no `_parent_store` |
| SD401 | binary-in-table | warning | `fields.Binary(attachment=False)` |
| SD402 | stored-compute-x2many-depends | error | `store=True` compute whose `@api.depends` path goes through a Many2one and then a x2many back to its own model (`partner_id.ticket_ids`) — a recompute grenade. A plain `line_ids.amount` total is fine |
| SD403 | stored-related-x2many | error | `related=` with `store=True` on the same kind of path — same grenade, framework-written |
| SD404 | stored-many2many-depends | info | stored compute/related that depends through a Many2many — one change recomputes every linked record |
| SD405 | image-full-size | info | `fields.Image` users can upload to, without `max_width`/`max_height` |
| SD501 | http-request-in-loop | error | `requests.*` once per loop iteration, with the transaction open |
| SD502 | http-request-no-timeout | warning | `requests.*` without `timeout=` |
| SD503 | http-request-after-write | info | `requests.*` after a write in the same method |
| SD504 | sleep-in-model | info | `time.sleep()` in a model method |
| SD601 | rule-through-x2many | warning | record rule (`ir.rule`, or `ir.access` in XML/CSV) whose domain goes through a x2many |
| SD602 | slow-compute-in-list | error | list or kanban view showing an unstored compute that queries per record |
| SD603 | query-in-template-loop | warning | query in a `t-*` attribute inside a `t-foreach` |
| SD604 | x2many-in-list | info | list view showing a x2many |
| SD605 | gapless-sequence | info | `ir.sequence` record with `no_gap` |
| SD701 | sql-select-star | info | `SELECT *` from a table |
| SD702 | sql-not-in-subquery | warning | `NOT IN (SELECT ...)` |
| SD703 | sql-function-on-column | info | `WHERE lower(name) = ...`, `x::date = ...` |
| SD704 | sql-lock-table | warning | `LOCK TABLE` |
| SD705 | sql-for-update-waits | info | `FOR UPDATE` without `NOWAIT`/`SKIP LOCKED` |

Loop findings classify to the most specific applicable code
(SD103/104/105 by context) and fall back to SD101/SD102 when the specific
code is disabled — so `--ignore SD103` doesn't hide the underlying
query-in-loop, it just re-labels it.

Severity vocabulary: `info` < `warning` < `error` (this is the ordering
`--fail-on` uses).

## How it works

Two passes over the Python files; XML and `ir.access.csv` files of the linted
addons are then matched against the result (`datafiles.py`):

1. **Parsing** (`parsing.py`) — every file is `ast.parse`d and each Odoo
   model class is reduced to a `ModelClass`: its `_name`/`_inherit`, its
   `FieldDecl`s (type, kwargs, comodel), its methods with their
   `@api.depends`/`@api.constrains` decorators, and the columns covered by
   UNIQUE constraints. All of this feeds a project-wide registry
   (`Project.registry`: model name → field name → `FieldDecl`).

2. **Scanning** (`scanner.py`) — with the full registry available, every
   method, controllers included (and module-level function — migration
   scripts, hooks) is walked
   by `FuncScanner`, a dataflow visitor that tracks:
   - which names hold recordsets: `self`, `env["..."]` aliases, loop
     variables over recordsets, chained calls like `.sudo().filtered()`,
     `super().create()` results, relational-field traversals
     (`order.partner_id` → `res.partner`);
   - which statements execute inside a loop: `for`/`while`, all
     comprehension types, and lambdas passed to
     `filtered`/`mapped`/`sorted` (those run once per record);
   - every ORM query/write call, recorded as a `QueryEvent`, plus
     structured `DomainTerm`s extracted from literal domains.

The checkers then run over these pre-digested events rather than raw AST,
which is why most of them are only a few lines long.

### Package layout

```
perf_lint/
├── __init__.py     # usage docstring + public plugin API re-exports
├── __main__.py     # python3 -m perf_lint
├── cli.py          # argparse; main() returns the exit code
├── constants.py    # ORM method sets (QUERY/WRITE/CHAIN/SEARCHY...), severities
├── astutils.py     # small AST predicates (const_str, is_env, is_cursor, ...)
├── model.py        # dataclasses: Finding, FieldDecl, MethodInfo, ModelClass,
│                   #   QueryEvent, DomainTerm, ModuleCtx; class Project
├── parsing.py      # pass 1: models, fields, decorators → registry
├── context.py      # --addons-path: manifest deps → context addon dirs
├── scanner.py      # pass 2: recordset dataflow + loop-aware query events
├── registry.py     # Checker base class, @register, ALL_CODES, EXPLAIN, noqa
├── rating.py       # gravity adjusted to where the code runs
├── runner.py       # toggles, file discovery, plugins, lint()
├── datafiles.py    # XML/CSV with line numbers
├── score.py        # `perf-lint score`: call graph, cost compounded by loops
├── flow.py         # `perf-lint score model.method`: what the ORM triggers
├── cache.py        # what `score` keeps between runs
├── output.py       # text/json rendering, --list-checks, --explain
└── checks/
    ├── loops.py    # SD101-110
    ├── orm.py      # SD201-217
    ├── indexes.py  # SD302-306
    ├── storage.py  # SD401-405
    ├── network.py  # SD501-504
    ├── data.py     # SD601-605
    └── sql.py      # SD701-705
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

No test dependencies — plain stdlib `unittest`.

The package is fully type-hinted; `mypy perf_lint tests` (config in
`pyproject.toml`) passes clean. mypy is a dev-only tool, not a dependency. Each test in
`tests/test_perf_lint.py` writes a small bad-code fixture into a temp
directory, runs the real `lint()` pipeline over it and asserts the exact
finding codes, so the suite doubles as a catalog of examples: what each
check fires on, and the near-miss variants it must stay quiet about
(`create([listcomp])` in a loop, `search([], limit=...)`, indexed fields,
unstored computes, `# noqa`, `# perf-lint: skip-file`, ...). When you add
a checker, add one triggering fixture and one clean counter-example.

## Writing a new checker

Checkers are plain classes registered with a decorator. External plugins
and built-in checks use **exactly the same API** — the only difference is
where the file lives.

### Minimal example

Save this as `my_checks.py` and run
`perf-lint . --plugin my_checks.py`:

```python
from perf_lint import Checker, register
import ast


@register
class CommitInCode(Checker):
    codes = {"X901": ("cr-commit", "warning",
                      "explicit commit() — transaction control belongs "
                      "to the framework")}

    def check_module(self, mod, project, cfg):
        for node in ast.walk(mod.tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "commit"):
                yield self.finding("X901", mod, node)
```

That's the whole contract. Piece by piece:

### 1. Declare your codes

```python
codes = {"X901": ("cr-commit", "warning", "one-line summary")}
```

`codes` maps each code to a `(kebab-name, severity, summary)` tuple.
Severity must be one of `info`, `warning`, `error`. One checker class may
own several codes. Registered codes automatically show up in
`--list-checks` and participate in `--select`/`--ignore` prefix matching
and `# noqa:` suppression — you get all of that for free.

Pick a code prefix that doesn't collide with the built-in `SD` families;
plugins conventionally use `X9xx`.

Optionally add a long description for `--explain`:

```python
explain = {"X901": "Committing mid-transaction breaks atomicity because ..."}
```

and the default gravity and solvability (else derived from the severity):

```python
scores = {"X901": (4, 3)}
```

### 2. Implement `check_module` and/or `check_project`

```python
def check_module(self, mod, project, cfg):   # once per analyzed file
    ...
def check_project(self, project, cfg):       # once per run, cross-file
    ...
```

Both are generators that `yield` `Finding` objects. Use `check_module` for
anything decidable from one file; use `check_project` when you need to
correlate across files (e.g. "field searched in module A but declared
without an index in module B" — that's how SD302 works).

You don't need to check `cfg.enabled(...)` or handle `noqa` yourself — the
runner filters disabled codes and suppressed lines after your checker
yields. Checking `cfg.enabled("X901")` before an expensive walk is purely
an optimization (the built-ins do it to skip work).

### 3. Yield findings

```python
yield self.finding("X901", mod, node)                    # uses the summary
yield self.finding("X901", mod, node, "custom message")  # overrides it
yield self.finding("X901", mod, node, gravity=2, solvability=5)  # this case
```

`self.finding(...)` builds the `Finding` from the AST node's position,
including `end_lineno` so `# noqa` works on any physical line of a
multi-line statement.

### What you get to look at

**`mod` — a `ModuleCtx`, one per file** (`model.py`):

| Attribute | Contents |
|-----------|----------|
| `mod.path` / `mod.lines` | file path and source lines |
| `mod.tree` | the raw `ast.Module`, for free-form walking |
| `mod.models` | list of `ModelClass` — parsed Odoo classes with `.model` (the `_name`/`_inherit`), `.fields` (name → `FieldDecl`), `.methods` (name → `MethodInfo`), `.unique_cols` |
| `mod.query_events` | list of `QueryEvent` — every ORM read/write call, with `.fname`, `.kind` (`"read"`/`"write"`), `.model`, `.in_loop`, `.batched`, `.empty_domain`, and the enclosing `.klass`/`.method` |
| `mod.domain_terms` | list of `DomainTerm` — every `(field, op, value)` triple from literal search domains, with the resolved `.model` |
| `mod.len_search`, `mod.filtered_after_search`, `mod.sorted_after_search`, `mod.search_slice`, `mod.agg_over_search` | pre-collected `(node, klass, method)` tuples for those specific shapes |
| `mod.is_context` | `True` for registry-only modules from `--addons-path` — project-level checks should skip these when iterating `project.modules` (findings anchored in them are dropped by the runner anyway) |

**`project` — the cross-file `Project`:**

| Member | Contents |
|--------|----------|
| `project.modules` | every `ModuleCtx` in the run |
| `project.field(model, name)` | the `FieldDecl` for a field, wherever it was declared (also across `_inherit` extensions and mixins) — `None` if unknown |
| `project.data_files` | XML and `ir.access.csv` files, as `DataFile`; pass one to `self.finding` in place of `mod` |
| `project.unique_cols` | model name → leading columns of its indexes and UNIQUE constraints |
| `project.has_index(model, name, searched)` | does an index serve `name`, when the fields in `searched` are searched too? |

The high-leverage move: **prefer the pre-digested events over raw AST.**
`mod.query_events` already carries loop context and recordset resolution
that took the scanner real work to compute — `ev.in_loop` on a
`QueryEvent` is the entire implementation of "is this query in a loop?".
Reach for `ast.walk(mod.tree)` only when you're matching a shape the
scanner doesn't model.

Useful helpers:

- `FieldDecl.kw("index", default=None)` — constant value of a field kwarg;
  returns `Ellipsis` when the kwarg exists but isn't a literal (treat that
  as "unknown", not as the default).
- `MethodInfo.is_compute`, `.depends`, `.constrains` — decorator info,
  already parsed.
- `perf_lint.astutils.const_str(node)` — the string value of a constant
  node, else `None`.
- `perf_lint.constants` — the shared ORM vocabulary (`QUERY_METHODS`,
  `WRITE_METHODS`, `X2MANY`, `INDEXABLE_OPS`, ...). Extend your checks from
  these sets instead of hand-rolling method lists.

### Making it a built-in instead

Same class, different home:

1. Create `perf_lint/checks/mytopic.py` with your `@register`'d checker.
2. Import it in `perf_lint/checks/__init__.py` (the import *is* the
   registration).
3. Give it a code in an existing family or start a new hundred-block, and
   add it to the table in this README.

Before shipping a new check, run it against a real addon tree (e.g. a few
odoo/addons modules) and eyeball the hits — the difference between a useful
check and a noisy one is almost always one more guard condition, and the
existing checks (see SD302's skip-list for compute/related/low-cardinality
fields) show what those guards look like in practice.

### Testing a checker quickly

```bash
# see only your code, on a known-bad file
perf-lint path/to/sample --plugin my_checks.py --select X9

# confirm the clean version stays clean
perf-lint path/to/fixed_sample --plugin my_checks.py --select X9 --fail-on never
```
