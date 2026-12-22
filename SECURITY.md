# Security

## Threat model

Janus writes to your filesystem based on local-model output. The defenses,
in order:

1. **Decision gate** — ambiguous/malicious-shaped requests escalate before
   any generation is spent.
2. **Deterministic parsing** — model output is data; the parser is fuzzed
   (hypothesis) and cannot crash on arbitrary bytes.
3. **Path containment & target authorization** — patch targets are resolved
   and refused if they escape the repo root; existing files may only be
   modified if they were collected as slices; sensitive locations (`.git/`,
   `.venv/`, `.github/`, etc.) and verification inputs are refused, including
   for newly created files.
4. **Verification-input integrity** — tests, conftest, config, and
   verify-command inputs (including `--option=path` operands) are snapshotted
   before S2 runs and restored, with the run failing, if S2 changes them.
5. **Verification** — tests must pass before a run is reported successful.
6. **Restore-parity rollback** — edits are restored byte-for-byte (including
   original file modes); created files are deleted. If restoration fails the
   run is reported as `rollback_incomplete`, never as a clean rollback.

Prompt-injected model output (e.g. a hostile docstring asking the model to
write elsewhere) is contained by (1), (3), and (4). Report anything that breaks
these guarantees as a vulnerability.

## Reporting

Open a private security advisory on GitHub, or open an issue titled
`[security]` without details if you prefer public-first.

## Scope notes

- The verification step runs your project's own test command in a
  subprocess with your credentials — treat `JANUS_VERIFY_COMMAND` as code.
- `laya-serve` mode binds a localhost HTTP port with optional Bearer auth;
  prefer loopback.
