CXX ?= g++
CXXFLAGS ?= -O3 -DNDEBUG
FLAGS = -std=c++20 -pthread -Wall -Wextra -Wpedantic

.PHONY: all run cluster test sanitize bench verify clean
all: build/shardroute build/load

build:
	mkdir -p build

build/shardroute: src/main.cpp src/http.hpp src/limiter.hpp | build
	$(CXX) $(FLAGS) $(CXXFLAGS) $< -o $@

build/load: bench/load.cpp | build
	$(CXX) $(FLAGS) $(CXXFLAGS) $< -o $@

run: build/shardroute
	./build/shardroute

cluster: all
	python3 demo.py

test: all
	python3 -m unittest discover -s tests -v

sanitize: build/load | build
	$(CXX) $(FLAGS) -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined -no-pie src/main.cpp -o build/sanitize
	UBSAN_OPTIONS=halt_on_error=1 ASAN_OPTIONS=detect_leaks=0 SERVER=build/sanitize python3 -m unittest discover -s tests -v

bench: all
	python3 bench/run.py --live

verify: all
	python3 bench/run.py --live --seconds 60 --pipeline 16 --min-rps 1000000 --min-allowed 1000000 --out build/verified.json

clean:
	rm -f build/shardroute build/load build/sanitize
