# Roles

Intentionally empty in v1. The three playbooks are short and single-purpose, so
splitting them into roles would add indirection without benefit. When you add
cleanup/log-rotation and application-restart playbooks (Phase 4+), shared tasks
(for example the HTTP verification block) are good candidates to extract into a
`verify` role.
