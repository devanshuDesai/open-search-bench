# syntax=docker/dockerfile:1
# pg_bitbm25 built into the ParadeDB image, so one server runs pg_search and bitbm25 side by side.
# The build context `engine` is a checkout of the bitbm25 repository (engine at its root, the
# extension in pg/); docker-compose.yml names it.
ARG PARADEDB_TAG=0.26.6-pg18

FROM paradedb/paradedb:${PARADEDB_TAG} AS build
USER root
# the server headers at the image's own server version: newer minors' headers name functions the
# image's server lacks, and the library then fails to load
RUN apt-get update \
 && v=$(dpkg-query -W -f='${Version}' postgresql-18) \
 && apt-get install -y --no-install-recommends build-essential ca-certificates curl pkg-config clang libclang-dev libicu-dev "postgresql-server-dev-18=$v" \
 && rm -rf /var/lib/apt/lists/*
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo PATH=/opt/cargo/bin:$PATH
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain 1.100.0 \
 && cargo install cargo-pgrx --version 0.20.1 --locked \
 && cargo pgrx init --pg18 /usr/lib/postgresql/18/bin/pg_config
# only the sources: the checkout's target directories are gigabytes
COPY --from=engine Cargo.toml Cargo.lock /src/
COPY --from=engine src /src/src
COPY --from=engine examples /src/examples
COPY --from=engine fixtures /src/fixtures
# the engine's patched crate, the example and the test that Cargo.toml names, and the x86-64 CPU level of its builds
COPY --from=engine vendor /src/vendor
COPY --from=engine bench /src/bench
COPY --from=engine tests /src/tests
COPY --from=engine .cargo /src/.cargo
COPY --from=engine pg/Cargo.toml pg/Cargo.lock pg/build.rs pg/pg_bitbm25.control /src/pg/
COPY --from=engine pg/.cargo /src/pg/.cargo
# the error pages that the library contains, and the update scripts
COPY --from=engine pg/docs /src/pg/docs
COPY --from=engine pg/sql /src/pg/sql
COPY --from=engine pg/src /src/pg/src
WORKDIR /src/pg
RUN --mount=type=cache,target=/opt/cargo/registry --mount=type=cache,target=/src/pg/target \
    cargo pgrx package --pg-config /usr/lib/postgresql/18/bin/pg_config \
 && cp -r target/release/pg_bitbm25-pg18 /out

FROM paradedb/paradedb:${PARADEDB_TAG}
ARG BITBM25_COMMIT=unknown
# bench.competitors checks it against the wave gate's head commit before a run
LABEL bitbm25.commit=$BITBM25_COMMIT
COPY --from=build /out/usr/ /usr/
