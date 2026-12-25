# Security policy

## Model

solidworks-mcp lets an AI agent operate SolidWorks on your workstation. It is designed for engineering
environments that handle sensitive and export-controlled data:

- It communicates over stdio only. It opens no network ports, makes no network requests and collects
  no telemetry.
- It exposes a fixed set of tools. There is no tool that runs macros, scripts or arbitrary API calls.
- File paths given by the agent are confined to the workspace and folders added with `--root`; absolute
  paths elsewhere, `..` escapes and network shares are rejected, the shares without contacting them.
- Every tool call, refused ones included, is recorded in a hash-chained audit log that
  `solidworks-mcp verify-audit` checks. A call that cannot be recorded is not made.
- `--read-only` limits the agent to calls that do not change models or files.
- `--require-marking` blocks neutral-format exports of documents without an export-control marking.

What it does not do:

- It does not control what the connected AI model sees. Tool results (dimensions, names, file paths,
  images of the model) are sent to whichever model the client uses. Confirm that the model and client
  are approved for your data, especially for ITAR or EAR controlled designs, before connecting them.
- It is not a sandbox. SolidWorks itself runs with your Windows permissions, and documents you open
  can reference files outside the allowed folders.
- It does not stop work on documents you opened yourself from other folders: they can be changed and
  saved in place.
- The audit log proves that the records in it are unchanged and in order. Someone with access to the
  file can still cut records off its end, or delete or rewrite it as a whole. To detect that, keep the
  number and hash of the last record elsewhere (`verify-audit` prints them, release manifests hold
  them) and check with `verify-audit --expect-seq N --expect-hash HASH`, or ship the log to write-once
  storage.
- It does not certify compliance with AS9100, ITAR, EAR, CMMC or any other standard. Those are
  obligations of the organisation using it.

Recommendations:

- Run the server under the engineer's own account, with the workspace on a drive covered by your data
  handling rules.
- Use `--require-marking` and a marking property that matches your title blocks.
- Use `--read-only` for review sessions.
- Review every model and drawing an agent produces before release.

## Reporting a vulnerability

Please report security issues privately through GitHub's "Report a vulnerability" (Security Advisories)
on the repository rather than in public issues. Include steps to reproduce and the affected version.
We aim to respond within a week.
