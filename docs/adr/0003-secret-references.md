# ADR 0003: Provider credentials as server-side references

**Status:** accepted

**Context.** Workspace admins configure providers, but must not be able to read, store or exfiltrate credentials.

**Decision.** A provider config stores only the name of an environment variable, restricted by a database CHECK and API
validation to `RELAY_PROVIDER_SECRET_*`. The operator provisions the value. The API reports whether the variable is set
(a boolean) and never its value.

**Consequences.** No secret is ever in the database, audit log or an API response. Rotating a credential is an operator
action plus a cache refresh (within seconds). A workspace admin cannot reference unrelated server variables.
