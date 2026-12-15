.DEFAULT_GOAL := help
SHELL := /bin/bash

UV ?= uv

.PHONY: help setup lock fmt lint typecheck test check precommit run-ingest clean \
	cluster-up cluster-down images deploy undeploy deploy-status prepull port-forward chaos-list ui-dev \
	eval-list eval-live eval-judge eval-report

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

lint: ## Lint Python and shell scripts, check formatting
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run shellcheck deploy/deploy.sh deploy/scripts/*.sh deploy/components/*/*.sh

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

# ---------------------------------------------------------------- deployment
cluster-up: ## Create the local kind cluster (own kubeconfig)
	deploy/deploy.sh cluster-up

cluster-down: ## Delete the local kind cluster
	deploy/deploy.sh cluster-down

images: ## Build the product image (services + UI) and load it into kind
	deploy/scripts/build-images.sh

deploy: ## Deploy all components to the target cluster (COMPONENTS="loki tempo" for a subset)
	deploy/deploy.sh up $(COMPONENTS)

undeploy: ## Remove components (reverse order)
	deploy/deploy.sh down $(COMPONENTS)

deploy-status: ## Helm releases and pod counts per namespace
	deploy/deploy.sh status

prepull: ## Pre-pull all images one at a time and load them into kind (slow links)
	deploy/scripts/prepull-images.sh --load

port-forward: ## UI :8090, Grafana :3000, Prometheus :9090, Alertmanager :9093, demo :8080
	deploy/scripts/port-forward.sh

chaos-list: ## List catalogued faults
	$(UV) run chaos list

ui-dev: ## Run the UI dev server on :3001 against a control-api on :8090 (make port-forward)
	cd ui && npm install && API_URL=http://localhost:8090 npm run dev

# ---------------------------------------------------------------- evaluation
eval-list: ## List the evaluation scenarios and their ground truth
	$(UV) run oncall-evals list

eval-live: ## Run scenarios on the live cluster (SCENARIOS="F01,F02" APPROVE="F01" OUT=dir; needs make port-forward)
	$(UV) run oncall-evals run --scenarios $(or $(SCENARIOS),all) $(if $(APPROVE),--approve $(APPROVE)) $(if $(OUT),--out $(OUT))

eval-judge: ## Score saved results for faithfulness with DeepEval (RESULTS=evals/results/<dir>)
	$(UV) run oncall-evals judge $(RESULTS)

eval-report: ## Summarize saved results (RESULTS=evals/results/<dir>)
	$(UV) run oncall-evals report $(RESULTS)
