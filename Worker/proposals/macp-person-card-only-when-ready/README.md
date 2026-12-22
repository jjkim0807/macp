# Proposal: the /todo command keeps agent work out of a person's task

A headless worker cannot write `.claude/**`, so the `/todo` half of this change waits
here. The other prompts (`todo_system/prompts/`) already carry the same rule.

From the repository root, in an interactive session:

    git apply Worker/proposals/macp-person-card-only-when-ready/todo.md.patch
    git rm -r Worker/proposals/macp-person-card-only-when-ready

It is a patch, not a copy of the file, so later edits to the command are not lost. If
it no longer applies, add the three passages by hand.
