#!/bin/sh
# Runs a command in a network namespace of its own with only the loopback device up: a server it starts (Weaviate
# binds some ports on every interface, with no setting to change it) can be reached by nothing outside the namespace.
# Needs root (unshare -n). The command's clients must run inside it too.
#
#   sh lab/vec/loonly.sh COMMAND [ARGS...]
exec unshare -n sh -c 'python3 -I -c "
import fcntl, socket, struct
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
flags = struct.unpack(\"16sH\", fcntl.ioctl(s, 0x8913, struct.pack(\"16sH\", b\"lo\", 0)))[1]  # SIOCGIFFLAGS
fcntl.ioctl(s, 0x8914, struct.pack(\"16sH\", b\"lo\", flags | 1))  # SIOCSIFFLAGS: IFF_UP
" && exec "$@"' sh "$@"
