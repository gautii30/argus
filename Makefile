UV_ENV = UV_CACHE_DIR=.cache/uv UV_PYTHON_INSTALL_DIR=.python
UV = $(UV_ENV) uv
PYTHONPATH_ARGUS = apps/api:apps/worker:apps/demo-agent:packages/argus-sdk/src
RUN = PYTHONPATH=$(PYTHONPATH_ARGUS) $(UV) run

.PHONY: setup dev seed test lint format demo secure-demo demo-order secure-verify learn-import experiment down web-build benchmark-setup benchmark-plan benchmark-estimate benchmark-mock benchmark-smoke benchmark-run consent-export consent-eval consent-audit consent-blind-export consent-blind-eval

setup:
	$(UV) sync --all-groups
	cd apps/web && npm install

benchmark-setup:
	./scripts/setup_tau2.sh
	$(UV) sync --extra benchmark --all-groups

benchmark-plan: benchmark-setup
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.tau2_experiment plan $(BENCHMARK_ARGS)

# Matched 5-task x 3-trial OFF/ON Retail experiment. Budget-optimized: the user simulator is
# gpt-5.4-mini (low) instead of the official reference gpt-5.5 (low); recorded as a deviation.
EXPERIMENT_ARGS ?= --model openai/gpt-5.4-mini --agent-reasoning-effort medium --user-model openai/gpt-5.4-mini --user-reasoning-effort low --task-ids 66 6 17 13 25 --num-trials 3

benchmark-estimate: benchmark-setup
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.tau2_experiment estimate $(EXPERIMENT_ARGS)

benchmark-mock: benchmark-setup
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.tau2_experiment run --mock-llm $(EXPERIMENT_ARGS)

consent-export: benchmark-setup
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.consent_dataset export

consent-eval: benchmark-setup
	@test -n "$(LABELS)" || (echo "Set LABELS=<labeled csv>" && exit 1)
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.consent_dataset evaluate --labels $(LABELS)

consent-audit: benchmark-setup
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.consent_holdout audit

consent-blind-export: benchmark-setup
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.consent_holdout export

consent-blind-eval: benchmark-setup
	@test -n "$(LABELS)" || (echo "Set LABELS=<labeled consent-blind-holdout.csv>" && exit 1)
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.consent_holdout evaluate --labels $(LABELS)

benchmark-smoke: benchmark-setup
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.tau2_experiment smoke $(BENCHMARK_ARGS)

benchmark-run: benchmark-setup
	@test "$(APPROVE_PAID_API)" = "1" || (echo "Set APPROVE_PAID_API=1 to authorize model charges" && exit 1)
	TAU2_DATA_DIR=$(CURDIR)/.third_party/tau2-bench/data $(RUN) --extra benchmark python -m argus_demo.tau2_experiment run --approve-paid-api $(BENCHMARK_ARGS)

dev:
	docker-compose up --build

seed:
	$(RUN) python -m argus_api.seed

test: benchmark-setup
	$(RUN) --extra benchmark pytest

lint: benchmark-setup
	$(RUN) --extra benchmark ruff check .
	$(RUN) --extra benchmark ruff format --check .
	$(RUN) --extra benchmark mypy apps packages
	cd apps/web && npm run lint && npm run typecheck

format:
	$(RUN) ruff format .
	$(RUN) ruff check --fix .

demo:
	$(RUN) python -m argus_demo.cli demo

secure-demo:
	$(RUN) python -m argus_demo.secure_demo

# Insert one fresh synthetic pending order into the running dev stack (insert only).
demo-order:
	docker-compose run --rm --no-deps -T api uv run --no-sync python -m argus_api.demo_order

# Live consent checks against the running stack: make secure-verify ORDERS="o1 o2 o3 o4"
secure-verify:
	@test -n "$(ORDERS)" || (echo 'Set ORDERS="<four fresh pending order ids>"' && exit 1)
	$(RUN) python -m argus_demo.secure_verify --phase consent --orders $(ORDERS)

# Import saved tau2 runs into LEARN (operator CLI; the API never reads paths). Runs inside the
# api container so it reaches the compose database:
#   make learn-import RUNS="tau2-retail-pilot-v2-20261029T055555Z ..."   (names under experiments/results)
learn-import:
	@test -n "$(RUNS)" || (echo 'Set RUNS="<run directory name under experiments/results> ..."' && exit 1)
	docker-compose run --rm --no-deps -T -v "$(CURDIR)/experiments/results:/runs:ro" api \
		uv run --no-sync python -m argus_api.learn import $(addprefix /runs/,$(RUNS))

experiment:
	$(RUN) python -m argus_demo.cli experiment

web-build:
	cd apps/web && npm run build

down:
	docker-compose down

