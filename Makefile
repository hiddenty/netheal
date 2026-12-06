# netheal task runner. Run from WSL2/Linux. `make` or `make help` lists targets.
# Every target needs a `## description` comment so it shows in `make help`.

include versions.env
export

SHELL         := /bin/bash
.DEFAULT_GOAL := help

PY            ?= python3
NETPULSE_REPO ?= ../projectNetpulse
NETDRIFT_REPO ?= ../netdrift

.PHONY: help up down logs attach detach chaos demo bless check clean seed

help: ## List all targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-8s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

up: ## Start netheal receiver and drift exporter on the netpulse network
	@echo "up: not implemented yet"

down: ## Stop netheal containers
	@echo "down: not implemented yet"

logs: ## Follow netheal container logs
	@echo "logs: not implemented yet"

attach: ## Install netheal rules and Alertmanager route into netpulse
	@echo "attach: not implemented yet"

detach: ## Remove netheal rules and route from netpulse
	@echo "detach: not implemented yet"

chaos: ## Inject a fault (SCENARIO=drift|flap)
	@echo "chaos: not implemented yet"

demo: ## Run N chaos runs per scenario, write docs/results.md and ttr.png
	@echo "demo: not implemented yet"

bless: ## Promote a device's running config to lkg/<device> (DEVICE=...)
	@echo "bless: not implemented yet"

seed: ## Pull running configs into netdrift, commit, tag lkg/<device>
	NETDRIFT_REPO=$(NETDRIFT_REPO) $(PY) -m scripts.seed_netdrift

check: ## Lint (ruff); tests are added in later phases
	$(PY) -m ruff check .

clean: ## Remove caches and local demo runs
	rm -rf .ruff_cache .pytest_cache demo/runs
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
