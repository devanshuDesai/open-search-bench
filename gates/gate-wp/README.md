# gate-wp scripts (tracked copy)

The live copies run from `exp/gate-wp/` on the external drive. The write-path plan names a top-level `gate-wp` folder, but the teardown guard refuses new top-level gate folders, so they live under `exp/`.

This folder is a tracked copy so the work survives a lost machine. The write-path controller refreshes it whenever the live scripts change.
