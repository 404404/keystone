# Safe diagnostics

Use structured allowlists before writing to a terminal, log, report or test artifact.
Read sensitive input only in local memory when necessary. Emit fixed categories,
counts and approved metrics. Treat unknown formats, errors and nested data as
untrusted. Do not log process arguments, environment variables, full container
inspection data, authentication headers, cookies or credential-bearing URLs.

Classify media errors locally using synthetic test fixtures. Keep sensitive
reports in private directories with mode 0700 and files with mode 0600.
Never include real credentials or host-specific operational details in commits.
