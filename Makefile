# porsche-connect-mcp — Docker ショートカット
# 通常 PC と Anthropic クラウドサンドボックスを自動判別する。
# 使い方: `make`（ヘルプ） / `make up` / `make shell` / `make test` など。

# --- 環境自動判別 -----------------------------------------------------------
CLOUD_CA := /root/.ccr/ca-bundle.crt
ifneq ($(wildcard $(CLOUD_CA)),)
  CLOUD   := 1
  COMPOSE := docker compose -f compose.yaml -f compose.cloud.yaml
else
  CLOUD   := 0
  COMPOSE := docker compose
endif

# apt(git/build-essential) を入れるか: `make build APT=true`
APT ?= false
BUILD_ARGS := --build-arg INSTALL_APT=$(APT)

# `make exec CMD="..."` / `make py ARGS="..."`
CMD  ?= bash
ARGS ?= -c "print('hello from container')"

.DEFAULT_GOAL := help
.PHONY: help prep up build shell test run py exec down stop restart ps logs clean env

help: ## このヘルプを表示
	@echo "porsche-connect-mcp  (環境: $(if $(filter 1,$(CLOUD)),CLOUD sandbox,normal PC))"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
	  | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

prep: ## 環境準備（クラウドのみ: dockerd 起動 + CA 配置）
ifeq ($(CLOUD),1)
	@docker info >/dev/null 2>&1 || ( echo "[cloud] starting dockerd..."; (dockerd >/tmp/dockerd.log 2>&1 &) ); \
	 for i in $$(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 1; done
	@mkdir -p certs && cp -f $(CLOUD_CA) certs/proxy-ca.crt
	@echo "[cloud] docker ready, proxy CA installed"
else
	@true
endif

up: build ## ビルドして開発コンテナを起動（バックグラウンド）
	$(COMPOSE) up -d

build: prep ## イメージをビルドのみ
	$(COMPOSE) build $(BUILD_ARGS)

shell: prep ## 開発コンテナ内でシェルに入る
	$(COMPOSE) exec dev bash

test: prep ## コンテナ内で import + stdio ハンドシェイクを検証
	$(COMPOSE) exec -T dev python -m porsche_connect_mcp.selftest

run: prep ## MCP サーバを stdio で起動（デバッグ用。通常はクライアントが docker run する）
	$(COMPOSE) exec -T dev porsche-connect-mcp

py: prep ## 任意の python を実行:  make py ARGS="-m porsche_connect_mcp.selftest"
	$(COMPOSE) exec -T dev python $(ARGS)

exec: prep ## 任意コマンドを実行:  make exec CMD="pip list"
	$(COMPOSE) exec dev $(CMD)

down: ## 停止してコンテナ削除
	$(COMPOSE) down

stop: ## 停止のみ（削除しない）
	$(COMPOSE) stop

restart: ## 再起動
	$(COMPOSE) restart

ps: ## 状態表示
	$(COMPOSE) ps

logs: ## ログ追従
	$(COMPOSE) logs -f

clean: ## コンテナ・ボリューム・イメージを削除
	$(COMPOSE) down -v --rmi local

env: ## 判別結果を表示（デバッグ用）
	@echo "CLOUD=$(CLOUD)"
	@echo "COMPOSE=$(COMPOSE)"
