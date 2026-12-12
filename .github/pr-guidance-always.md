#### Two house rules that surprise people

- **No AI-tool attribution** in commit messages: no `Co-Authored-By` naming a
  tool, no "Generated with" line. Enforced by review, not by a check.
- **If the contribution is automated, say so in the PR body.** One line is
  enough. Nothing has ever been rejected for being automated; it is so a
  reviewer learns it from the description rather than from a hidden comment.

#### If you are fixing an issue that asks for a measurement

Some issues here ask for a number rather than a feature: an ablation table
from `echo-memory eval --ablate`, with intervals, quoted as the command
printed it. Where an issue says that, the number **is** the deliverable, and a
negative result is a real contribution that will be merged as one. Please put
the table in the PR body.

<sub>Posted automatically on open and on each push. This job never checks out
your branch and runs none of your code.</sub>
