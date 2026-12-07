# netheal task runner. Run from WSL2/Linux. `make` or `make help` lists targets.
# Every target needs a `## description` comment so it shows in `make help`.

include versions.env
export

SHELL         := /bin/bash
.DEFAULT_GOAL := help

PYTHON        ?= python3
VENV          ?= .venv
PY            ?= $(if $(wildcard $(VENV)/bin/python),$(VENV)/bin/python,$(PYTHON))
NETPULSE_REPO ?= /home/dell/projectNetpulse
NETDRIFT_REPO ?= ../netdrift
NETHEAL_URL   ?= http://127.0.0.1:9700
# netpulse endpoints (lab/netpulse.clab.yml), used by attach / detach.
PROM_URL       ?= http://10.80.80.41:9090
AM_URL         ?= http://10.80.80.61:9093
PROM_CONTAINER ?= clab-netpulse-prometheus
# bless / seed run where both the lab and netdrift are reachable: the receiver container.
NETHEAL_CLI   ?= docker exec netheal netheal
NETHEAL_UID   := $(shell id -u)
NETHEAL_GID   := $(shell id -g)
PAYLOADS      := $(patsubst tests/payloads/%.json,%,$(wildcard tests/payloads/*.json))
space         := $(subst ,, )

.PHONY: help venv up down logs replay attach detach chaos lab-traffic lab-traffic-stop undrain pause resume demo bless test check clean seed

help: ## List all targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

venv: ## Create .venv with the pinned requirements and the netheal CLI
	@$(PYTHON) -c 'import ensurepip' 2>/dev/null || { echo "no ensurepip: sudo apt install python3-venv (or python3.X-venv for your python3)" >&2; exit 1; }
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/pip install -q -r requirements.txt
	$(VENV)/bin/pip install -q --no-deps -e .
	@echo "ready: source $(VENV)/bin/activate, then: netheal get srl1"

.env:
	@echo ".env missing: cp .env.example .env and set NETHEAL_TOKEN" >&2; exit 1

up: .env ## Start the netheal receiver and drift exporter on the netpulse network
	@docker network inspect $${NETPULSE_NETWORK:-netpulse-mgmt} >/dev/null 2>&1 || \
	  { echo "network $${NETPULSE_NETWORK:-netpulse-mgmt} not found: start netpulse first" >&2; exit 1; }
	@mkdir -p state audit
	docker compose up -d --build --wait

down: ## Stop netheal containers
	docker compose down

logs: ## Follow netheal container logs
	docker compose logs -f

replay: .env ## POST a recorded payload to the receiver (P=config_drift_firing)
	@if [ -z "$(P)" ] || [ ! -f tests/payloads/$(P).json ]; then \
	  echo "usage: make replay P=<payload>; one of: $(PAYLOADS)" >&2; exit 1; fi
	@token=$$(sed -n 's/^NETHEAL_TOKEN=//p' .env | tr -d "\"'\r"); \
	curl -sS --fail-with-body -w ' -> HTTP %{http_code}\n' \
	  -H "Authorization: Bearer $$token" -H 'Content-Type: application/json' \
	  --data-binary @tests/payloads/$(P).json $(NETHEAL_URL)/alerts

attach: .env ## Merge netheal rules, scrape job and route into netpulse; validate, reload
	@bash scripts/attach.sh attach

detach: ## Take netheal back out of netpulse (restores its files); validate, reload
	@bash scripts/attach.sh detach

chaos: ## Inject a fault: make chaos SCN=drift DEVICE=srl2 | SCN=flap DEVICE=srl1 IFACE=ethernet-1/1
	@test -n "$(SCN)" -a -f "chaos/$(SCN).sh" -a -n "$(DEVICE)" || \
	  { echo "usage: make chaos SCN=<$(subst $(space),|,$(basename $(notdir $(wildcard chaos/*.sh))))> DEVICE=<device> [IFACE=<interface>]" >&2; exit 1; }
	bash chaos/$(SCN).sh $(DEVICE) $(IFACE)

lab-traffic: ## Start a ping flood loopback to loopback (TRAFFIC_SRC=srl1 TRAFFIC_DST=srl2)
	bash scripts/lab_traffic.sh start $(or $(TRAFFIC_SRC),srl1) $(or $(TRAFFIC_DST),srl2)

lab-traffic-stop: ## Stop the lab-traffic ping flood
	bash scripts/lab_traffic.sh stop $(or $(TRAFFIC_SRC),srl1) $(or $(TRAFFIC_DST),srl2)

undrain: ## Restore a drained link (audited): make undrain DEVICE=srl1 IFACE=ethernet-1/1
	@test -n "$(DEVICE)" -a -n "$(IFACE)" || { echo "usage: make undrain DEVICE=<device> IFACE=<interface>" >&2; exit 1; }
	$(NETHEAL_CLI) undrain $(DEVICE) $(IFACE)

pause: ## Refuse every action until resume (or: touch PAUSE in the repo root)
	$(NETHEAL_CLI) pause

resume: ## Lift the pause and close the circuit breaker (netheal resume)
	$(NETHEAL_CLI) resume

DEMO_SCN  ?= all
DEMO_RUNS ?= 5
DOCKER_SOCK ?= /var/run/docker.sock

demo: ## 5 chaos runs per scenario -> demo/results.csv, docs/results.md, docs/img/ttr.png (SAMPLE=1: rebuild docs from demo/results.csv, no lab)
	@docker build -q -f demo/Dockerfile --build-arg PYTHON_IMAGE=$(PYTHON_IMAGE) 	  --build-arg DOCKER_CLI_IMAGE=$(DOCKER_CLI_IMAGE) -t $(NETHEAL_DEMO_IMAGE) . >/dev/null
	@if [ "$(SAMPLE)" = 1 ]; then 	  docker run --rm --user $(NETHEAL_UID):$(NETHEAL_GID) --network none 	    -v "$(CURDIR):$(CURDIR)" -w "$(CURDIR)" $(NETHEAL_DEMO_IMAGE) --sample; 	else 	  test -f .env || { echo ".env missing" >&2; exit 1; }; 	  docker run --rm --user $(NETHEAL_UID):$(NETHEAL_GID) 	    --group-add $$(stat -c %g $(DOCKER_SOCK)) -v $(DOCKER_SOCK):/var/run/docker.sock 	    -v "$(CURDIR):$(CURDIR)" -w "$(CURDIR)" --network $${NETPULSE_NETWORK:-netpulse-mgmt} 	    --env-file .env -e PROM_URL -e AM_URL -e NETHEAL_URL=http://netheal:9700 	    -e NETHEAL_IMAGE -e NETPULSE_LAB $(NETHEAL_DEMO_IMAGE) --scenario $(DEMO_SCN) --runs $(DEMO_RUNS); 	fi

bless: ## Make the running config the new lkg/<device> (DEVICE=srl1 or DEVICE=all)
	@test -n "$(DEVICE)" || { echo "usage: make bless DEVICE=<device>|all" >&2; exit 1; }
	$(NETHEAL_CLI) bless $(if $(filter all,$(DEVICE)),--all,$(DEVICE))

seed: ## First-time netdrift seed: bless every device that has no lkg tag yet
	$(NETHEAL_CLI) bless --all --keep-existing

test: ## Run pytest
	$(PY) -m pytest

check: ## Lint (ruff check + format check) and run pytest
	$(PY) -m ruff check .
	$(PY) -m ruff format --check .
	$(PY) -m pytest

clean: ## Remove caches and local demo runs
	rm -rf .ruff_cache .pytest_cache demo/runs
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
