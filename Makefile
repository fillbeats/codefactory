# Code Factory developer commands. `make check` must pass before a hand-off or pull request.
.PHONY: help sync lint format typecheck arch test test-docker check

UV ?= uv

help:
	@echo "sync         install everything (uv sync)"
	@echo "lint         ruff check + format check"
	@echo "format       apply ruff formatting and safe fixes"
	@echo "typecheck    pyright (strict)"
	@echo "arch         import-linter dependency rules"
	@echo "test         unit tests (no Docker, no model)"
	@echo "test-docker  tests marked docker"
	@echo "check        lint + typecheck + arch + test"

sync:
	$(UV) sync

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .

format:
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

typecheck:
	$(UV) run pyright

arch:
	$(UV) run lint-imports

test:
	$(UV) run pytest

# Exit code 5 means "no tests collected": fine until the first docker tests exist.
test-docker:
	$(UV) run pytest -m docker; status=$$?; if [ $$status -eq 5 ]; then echo "no docker tests yet"; else exit $$status; fi

check: lint typecheck arch test
