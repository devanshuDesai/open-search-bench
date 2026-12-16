# dev's build and run environment (D6 on the cloud VM)
export CARGO_HOME=/home/dev/cargo PGRX_HOME=/home/dev/pgrx
export PATH=/home/dev/rust-1.100.0/bin:/home/dev/cargo/bin:/home/dev/bin:$PATH
export CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=4
export UV_CACHE_DIR=/home/dev/uv-cache UV_PYTHON_INSTALL_DIR=/home/dev/uv-python UV_OFFLINE=1
export VECBENCH_PG=/home/dev/wb/pg-bench
unset RUSTFLAGS CARGO_ENCODED_RUSTFLAGS
