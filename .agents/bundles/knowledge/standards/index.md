# Development Standards

This section documents engineering standards, language conventions, SQL best practices, and testing requirements for the GOE framework.

## Chapters

- [Python Standards](python.md) - Python 3.12+ compatibility, Ruff formatting, strict `mypy`, PEP 585/604 typing, `verify_architecture.py` boundaries, and error handling.
- [Database & SQL Standards](database-and-sql.md) - Dialect abstraction, literal formatting, SCN snapshot consistency, and transactional safety.
- [Shell & Tooling Standards](shell-and-tooling.md) - Bash script standards, error handling (`set -euo pipefail`), and build automation.
- [Testing & Quality Assurance](testing.md) - Unit testing guidelines, integration test harness, concurrency testing, and database mock strategies.
