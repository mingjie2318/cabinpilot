CXX      ?= c++
CXXFLAGS := -std=c++17 -O2 -Wall -Wextra -pthread -Isrc
BIN      := build/cabinpilot-gateway
SRC      := src/main.cpp
HDR      := src/json_mini.h

.PHONY: all run clean

all: $(BIN)

# 零第三方依赖：只需要 clang++/g++，不联网也能编
$(BIN): $(SRC) $(HDR)
	@mkdir -p build
	$(CXX) $(CXXFLAGS) -o $@ $(SRC)
	@echo "built $(BIN)"

# 前台启动，Ctrl-C 退出
run: $(BIN)
	$(BIN) --socket /tmp/cabinpilot.sock --verbose

clean:
	rm -rf build
