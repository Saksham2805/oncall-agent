.DEFAULT_GOAL := help
SHELL := /bin/bash

UV ?= uv

.PHONY: help setup lock fmt lint typecheck test check precommit run-ingest clean

help: ## Show available targets
	@awk 'BEGIN {FS = ":.*##"; printf "Usage: make <target>\n\nTargets:\n"} \
		/^[a-zA-Z_-]+:.*##/ {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

setup: ## Create the virtualenv, install all workspace packages and git hooks
	$(UV) sync --all-packages
	$(UV) run pre-commit install

lock: ## Refresh uv.lock
	$(UV) lock

fmt: ## Auto-format and fix lint issues
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

lint: ## Lint and check formatting
	$(UV) run ruff check .
	$(UV) run ruff format --check .

typecheck: ## Static type check
	$(UV) run pyright

test: ## Run unit tests
	$(UV) run pytest

check: lint typecheck test ## Everything CI runs

precommit: ## Run all pre-commit hooks on all files
	$(UV) run pre-commit run --all-files

run-ingest: ## Run the ingest service locally on :8081
	$(UV) run uvicorn oncall_ingest.app:create_app --factory --host 0.0.0.0 --port 8081

clean: ## Remove caches
	find . -type d \( -name __pycache__ -o -name .pytest_cache -o -name .ruff_cache \) -prune -exec rm -rf {} +
