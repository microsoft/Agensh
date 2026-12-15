# Lifecycle commands for one ProgramBench team stack on this host:
#
#     make -C tasks/programbench/scripts <target> PROFILE=pbench-single-node-<task>
#
# The profile is <checkout>/.env.<profile> (tasks/programbench/scripts/pbench_gen_env.sh). The stack
# is rendered from it into <checkout>/out/compose/<profile>.yml, which is disposable.
SHELL := /bin/bash
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))../../..)

PROFILE ?=
# Restrict every lifecycle command to one explicitly named single-node profile.
ifneq (,$(PROFILE))
ifneq (1,$(words $(PROFILE)))
$(error PROFILE="$(PROFILE)" must be a single word)
endif
ifeq (,$(filter pbench-single-node-%,$(PROFILE)))
$(error PROFILE=$(PROFILE) is not a single-node profile; use PROFILE=pbench-single-node-<task>)
endif
endif
ENV_FILE := $(ROOT)/.env.$(PROFILE)
PROJECT  := agensh-$(PROFILE)

profile_value = $(shell grep -E '^$(1)=' $(ENV_FILE) 2>/dev/null | tail -n1 | cut -d= -f2-)
ENV_DATA_ROOT := $(call profile_value,DATA_ROOT)
# A relative DATA_ROOT is relative to core/docker, as Compose (--project-directory core/docker) and the runner
# take it.
DATA_ROOT_DIR := $(if $(ENV_DATA_ROOT),$(if $(filter /%,$(ENV_DATA_ROOT)),$(ENV_DATA_ROOT),$(abspath $(ROOT)/core/docker/$(ENV_DATA_ROOT))),$(ROOT)/.claude-team-data)
DATA_DIR := $(DATA_ROOT_DIR)/$(PROFILE)
ifneq (1,$(words $(DATA_DIR)))
$(error DATA_DIR "$(DATA_DIR)" must be a single path; check DATA_ROOT in $(ENV_FILE))
endif

SUDO ?= sudo
COMPOSE_FILE := $(ROOT)/out/compose/$(PROFILE).yml

# The profile is the only source of settings: compose.py runs Compose without the caller's
# environment, apart from the run's own variables (the reference program's path, the clock, and how
# long the runner's wake plan makes a router wait for its kickoff).
COMPOSE ?= python3 $(ROOT)/core/scripts/compose.py --sudo "$(SUDO)" --forward PBENCH_BIN --forward KICKOFF_WAIT_MS -- \
            docker compose --project-directory $(ROOT)/core/docker -f $(COMPOSE_FILE) \
            --project-name $(PROJECT) --env-file $(ENV_FILE)

.PHONY: help up start down logs ps build pull rebuild clean check-env require-profile \
        prep-mm-dirs prep-skills-dirs prep-role render compose-file compose-services compose-config

help:
	@printf '%s\t%s\n' \
	    check-env 'Verify .env.<profile> has the required keys' \
	    render 'Render the stack for PROFILE from its profile' \
	    compose-file 'Print the path of the rendered stack' \
	    compose-services 'Print every service name for PROFILE (used to split infra from agents)' \
	    compose-config 'Print the stack as Compose resolves it with the profile' \
	    up 'Start the stack for PROFILE (build if needed); SERVICES="..." starts a subset' \
	    start 'Start SERVICES of a stack that is already up, without rendering it again' \
	    down 'Stop containers (keep data)' \
	    logs 'Tail logs' \
	    ps 'List service status' \
	    build '(Re)build images' \
	    pull 'Pull the images a registry has (locally built ones are skipped)' \
	    rebuild 'Force rebuild + restart' \
	    clean 'Stop containers and delete THIS profile'"'"'s data directory (DESTRUCTIVE)'

require-profile:
	@test -n "$(PROFILE)" || (echo "ERROR: PROFILE is required, e.g. make -C tasks/programbench/scripts up PROFILE=pbench-single-node-pandoc" >&2 && exit 1)

check-env: require-profile
	@test -f $(ENV_FILE) || (echo "ERROR: $(ENV_FILE) missing — generate it with tasks/programbench/scripts/pbench_gen_env.sh" >&2 && exit 1)
	@grep -q '^GITEA_ADMIN_PASSWORD=.\+' $(ENV_FILE) || (echo "ERROR: GITEA_ADMIN_PASSWORD not set in $(ENV_FILE)" >&2 && exit 1)

# The generator reads its inputs (team size, harness release, network mode, ...) from the profile
# and replaces the file atomically; nothing exported in the shell changes it.
render: check-env
	@python3 $(ROOT)/core/tools/gen_compose_prod.py --benchmark programbench \
	    --env-file $(ENV_FILE) --output $(COMPOSE_FILE)

compose-file: require-profile
	@echo $(COMPOSE_FILE)

SERVICES ?=
UP_FLAGS ?=

up: prep-skills-dirs prep-role prep-mm-dirs render
	$(COMPOSE) up -d --build $(UP_FLAGS) $(SERVICES)

# The runner starts each worker and its router this way, many at a time on a large team: the stack
# it rendered and the directories it prepared at bring-up are used as they are.
start: require-profile
	@test -n "$(SERVICES)" || (echo "ERROR: start needs SERVICES" >&2 && exit 1)
	@test -f $(COMPOSE_FILE) || (echo "ERROR: $(COMPOSE_FILE) missing — run make up first" >&2 && exit 1)
	$(COMPOSE) up -d $(UP_FLAGS) $(SERVICES)

# Config parsing does not contact the daemon or need privilege.
compose-services compose-config: override SUDO =
compose-services: render
	@$(COMPOSE) config --services

compose-config: render
	@$(COMPOSE) config

# The skill runtime runs as this user: it writes what skills share with the workers, and the runner
# writes the run's clock (skills/README.md). Docker would create these mount sources as root.
prep-skills-dirs: require-profile
	@mkdir -p $(DATA_DIR)/skills/shared $(DATA_DIR)/control $(DATA_DIR)/usage $(DATA_DIR)/egress 2>/dev/null \
	    || $(SUDO) install -d -o $$(id -u) -g $$(id -g) $(DATA_DIR)/skills $(DATA_DIR)/skills/shared $(DATA_DIR)/control $(DATA_DIR)/usage $(DATA_DIR)/egress

# A worker stops at once without its role, which the run's skills write where they share their files: a
# stack brought up by hand gets the profile's, as the runner would write it (the runner writes it again).
prep-role: prep-skills-dirs
	@test -s $(DATA_DIR)/skills/shared/prompts/agents.md \
	    || python3 $(ROOT)/tasks/programbench/scripts/pbench_skills.py --profile $(PROFILE) --export $(DATA_DIR)/skills/shared

# Mattermost writes its host-mounted directories as container UID/GID 2000.
prep-mm-dirs: require-profile
	@$(SUDO) mkdir -p $(DATA_DIR)/mattermost/data $(DATA_DIR)/mattermost/logs $(DATA_DIR)/mattermost/config $(DATA_DIR)/mattermost/plugins
	@$(SUDO) chown -R 2000:2000 $(DATA_DIR)/mattermost

# With the stack's anonymous volumes, and the workers of a team rendered larger than the profile is now.
down: render
	$(COMPOSE) down --volumes --remove-orphans

logs: render
	$(COMPOSE) logs -f --tail=200

ps: render
	$(COMPOSE) ps

build: render
	$(COMPOSE) build

pull: render
	$(COMPOSE) pull --ignore-pull-failures

rebuild: down build up

# Explicitly destructive: stop the selected profile and delete its persistent data.
clean: down
	@test -n "$(PROFILE)"
	$(SUDO) rm -rf $(DATA_DIR)
	@rm -f $(COMPOSE_FILE)
	@echo "Cleaned $(DATA_DIR)/"
