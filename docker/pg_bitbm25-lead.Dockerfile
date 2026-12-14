# syntax=docker/dockerfile:1
# pg_bitbm25 built into PlanetScale's Lead image, so one server runs TIN and bitbm25 side by side
# (the wave gate's TIN columns, lead decision 22), as docker/pg_bitbm25.Dockerfile builds it into
# ParadeDB's. Lead is run, never copied: only our extension's files are added. The build context
# `engine` is a checkout of the bitbm25 repository; docker-compose.yml's `lead` service names it.
# ponytail: assumes Lead's image is Debian with PGDG's postgresql-18 (as the official postgres
# image), unchecked until the image is local; the apt step fails loudly if not.
ARG LEAD_TAG=1.0.6-pg18

FROM planetscale/lead:${LEAD_TAG} AS build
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
COPY --from=engine pg/Cargo.toml pg/Cargo.lock pg/pg_bitbm25.control /src/pg/
COPY --from=engine pg/src /src/pg/src
# the error pages pg/src/inspect.rs includes (include_str!("../docs/errors/..."))
COPY --from=engine pg/docs /src/pg/docs
WORKDIR /src/pg
RUN --mount=type=cache,target=/opt/cargo/registry --mount=type=cache,target=/src/pg/target \
    cargo pgrx package --pg-config /usr/lib/postgresql/18/bin/pg_config \
 && cp -r target/release/pg_bitbm25-pg18 /out

FROM planetscale/lead:${LEAD_TAG}
ARG BITBM25_COMMIT=unknown
# bench.competitors checks it against the gate's head commit before a run
LABEL bitbm25.commit=$BITBM25_COMMIT
COPY --from=build /out/usr/ /usr/
