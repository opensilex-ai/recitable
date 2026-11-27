# silex-memory weekly digest 2026-W46
Since 2026-11-06, through 2026-11-13.

## What changed
### convention
#### alpha

`convention/check-tests`: promoted (rule: m1-recurrence)
Description: Check tests before publishing
Body:
> Run the tests before publishing.
> Keep the result local.
Scope: alpha
Evidence:
- your words, found verbatim in a session (checked by code)
- judged a lasting rule (local model)
- judged the same rule as another session (local model)
Evidence ids: session-1:q1, session-2:q2
Quotes:
> Always run tests before publishing.
`memsync retract convention/check-tests`

### fact
#### beta

`fact/old-version`: retracted (rule: user-retract)
Description: An obsolete version
Body:
> The project used version one.
Scope: beta
Evidence:
- you edited it
Evidence ids: action:retract-1
`memsync restore fact/old-version`

### manual
#### global

`manual/old-note`: archived (rule: unused-60d)
Description: An old manual note
Body:
> Use the legacy setup.
Scope: global
Evidence:
- you edited it
Evidence ids: record:old-note
Note: not retrieved for 60 days
`memsync retract manual/old-note`
`memsync restore manual/old-note`

## Pending lessons (not active)
Each stays pending until you run `memsync lesson accept <key>` or `memsync lesson reject <key>`.

### lesson
#### alpha

`lesson/fix-import`: pending (rule: m2-repair)
Description: Use the package import
Body:
> Import through the package when running tests.
Scope: alpha
Evidence:
- a command failed, then the same command succeeded after edits (checked by code)
- lesson wording (local model; that the edit caused the fix is not established)
Evidence ids: session-3:e1
Command: `python -m unittest tests.test_import`
Edited paths:
- `src/imports.py`
- `tests/test_import.py`
`memsync lesson accept lesson/fix-import`
`memsync lesson reject lesson/fix-import`

## Retirement
1 archived; 11 records

## Retrieved, never cited (report only)
convention/uncited: retrieved 5 times, cited 0 times

## Counts
Sessions scanned: 8
Sessions excluded (automated agent): 2
Sessions excluded (scheduled job): 1
Candidates: 3
Quotes dropped: 1
Episodes: 4
Failures: 1
Unpublished commits: 2
Run `memsync publish` to review them, then `memsync publish --yes`.

## Hosts
mac-a (Studio): last scanned 2026-11-13
mac-b (): last scanned 2026-11-12
