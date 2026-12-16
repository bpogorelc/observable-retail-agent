# Shortcuts; each target's command also works on its own (see README).
COMPOSE = docker compose -f deploy/docker-compose.yml
S ?= llm-primary-outage

.PHONY: up down scenario scenario-fast test lint

up:            ## start the observability stack (Grafana on http://localhost:3000)
	$(COMPOSE) up -d

down:          ## stop it and drop its data
	$(COMPOSE) down -v

scenario:      ## run a scenario in real time: make scenario S=llm-latency
	$(COMPOSE) run --rm --build sim run $(S)

scenario-fast: ## the same in seconds (alerts need real time)
	$(COMPOSE) run --rm --build sim run $(S) --fast

test:
	python -m pytest -q

lint:
	ruff check .
