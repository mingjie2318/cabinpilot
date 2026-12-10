UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/Library/Python/3.9/bin/uv)
PY := .venv/bin/python
PYTHON_VERSION ?= 3.11
Q ?= 现在车里多少度

.PHONY: help setup venv install test run demo eval gateway clean

help:
	@grep -E '^[a-z-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "};{printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup: venv install ## 创建 .venv 并安装依赖

venv:
	@test -d .venv || $(UV) venv --python $(PYTHON_VERSION)

install: venv
	@$(UV) pip install -q -e ".[dev]"

test: ## 跑单元测试
	@$(PY) -m pytest

run: ## 单轮对话：make run Q="把空调调到24度"
	@$(PY) -m cabinpilot.cli "$(Q)"

demo: ## 脚本化 mock 演示（无需网络 / API key）
	@$(PY) -m cabinpilot.cli --demo

eval: ## 场景评测（M5 起可用）
	@$(PY) -m cabinpilot.eval.runner

gateway: ## 编译 C++ 车控网关（M3）
	@$(MAKE) -C gateway

clean:
	@rm -rf .venv traces .pytest_cache **/__pycache__
