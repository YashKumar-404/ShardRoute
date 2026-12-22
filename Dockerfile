FROM gcc:14-bookworm AS builder
WORKDIR /src
COPY src/ src/
RUN g++ -std=c++20 -O3 -DNDEBUG -pthread -static-libstdc++ -static-libgcc src/main.cpp -o /shardroute

COPY bench/load.cpp bench/load.cpp
RUN g++ -std=c++20 -O3 -DNDEBUG -pthread -static-libstdc++ -static-libgcc bench/load.cpp -o /load

FROM python:3.12-slim-bookworm AS dashboard
WORKDIR /app
COPY client.py nodes.py demo.py Makefile ./
COPY src/ src/
COPY bench/ bench/
COPY --from=builder /shardroute /load /app/build/
ENV SR_LIVE_DIR=/tmp/live
COPY dashboard/ dashboard/
USER 10001
ENV SR_DEMO_CONTAINERS=1
EXPOSE 8090
CMD ["python3", "-B", "demo.py"]

FROM debian:bookworm-slim AS node
COPY --from=builder /shardroute /usr/local/bin/shardroute
USER 10001
ENV SR_BIND=0.0.0.0
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/shardroute"]
CMD ["8080", "1"]
