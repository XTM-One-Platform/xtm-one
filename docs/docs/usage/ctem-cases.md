# Work a CTEM case by hand

A case holds everything that is fixed together: the signals and findings, the devices, the fix, the owner and the history. One person can take a case from new to resolved on its page. No AI, no license and no connected product is needed, so it also works in Community Edition.

## Before you start

You need the CTEM decide right. With the view right alone, you read the case and no action is offered.

Open `CTEM` > `Cases`, then the case. `Start` and `Resolve` are buttons at the top of the page. The other actions are in `More actions`.

## From new to resolved

1. **Write your analysis.** Choose `Add a note`. It stays in the history of the case with your name.
2. **Assign the case.** Choose `Assign CTEM owner`.
3. **Ask for a decision, if you need one.** Choose `Wait for a decision` and say what the case waits on.
4. **Start the work.** Click `Start`. The case is in remediation.
5. **Ask for proof.** Once the fix is applied, choose `Move to validation`.
6. **Record the proof.** Choose `Record a validation` and say what was checked.

| What was checked | What happens |
|---|---|
| **The fix is installed**, on every device of the case | The case closes. |
| **The test passed** | The case closes, except when it asks for a patch or an upgrade: a passing test does not show that the new version is installed. The case then stays open and says why. |
| **Still exposed** | A case in validation goes back to remediation. |

## Record the fixed version

A case that asks for a new version compares each device with the version that fixes the problem. When no source names that version, the case asks for it.

Choose `Record the fixed version`, then give the product, the version and where you read it, for example a vendor advisory. The devices are compared with it at once. The case shows who recorded it, when, and where it was read.

You can record it again to correct it. You cannot replace a version a source gave. If a source names another version later, the case shows it beside yours.

## Close a case without a fix

- **Dismiss as not relevant**: the exposure does not concern you. Give the reason.
- **Accept risk**: you keep the exposure for a time. Give the reason and the end date.

You can reopen the case in both situations.

## Without AI

When AI is off, or in Community Edition, no fleet works the case. The case page and the `Waits on` column then say what a person does next, for example `Next: record a validation`.

## Next step

See [CTEM signals](ctem-signals.md) for where cases come from.
