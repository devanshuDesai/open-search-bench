"""image.py REPO@sha256:DIGEST amd64|arm64 DIR: the file tree of a Docker Hub image, without Docker. The digest is of the image's
index; each manifest and layer is checked against the digest that names it. Each layer is unpacked as it arrives, and its deletions
are applied. Needs only Python and tar."""
import hashlib, json, os, shutil, subprocess, sys, urllib.request


def get(url, headers={}):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120)


def main(image, arch, root):
    repo, digest = image.split("@")
    kinds = "application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.docker.distribution.manifest.v2+json,application/vnd.oci.image.manifest.v1+json"

    def part(what, d):  # (a new token each time: they live five minutes)
        token = json.loads(get(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull").read())["token"]
        return get(f"https://registry-1.docker.io/v2/{repo}/{what}/{d}", {"Authorization": "Bearer " + token, "Accept": kinds})

    def manifest(d):
        b = part("manifests", d).read()
        if "sha256:" + hashlib.sha256(b).hexdigest() != d:
            sys.exit(f"image.py: manifest {d} is damaged")
        return json.loads(b)

    os.makedirs(root)
    m = manifest([x["digest"] for x in manifest(digest)["manifests"] if x["platform"]["architecture"] == arch and x["platform"]["os"] == "linux"][0])
    for l in m["layers"]:
        p = subprocess.Popen(["tar", "-x", "--zstd" if "zstd" in l["mediaType"] else "-z", "-C", root, "--no-same-owner", "-f", "-"], stdin=subprocess.PIPE)
        r, h = part("blobs", l["digest"]), hashlib.sha256()
        while b := r.read(1 << 20):
            h.update(b)
            p.stdin.write(b)
        p.stdin.close()
        if p.wait() or "sha256:" + h.hexdigest() != l["digest"]:
            sys.exit(f"image.py: layer {l['digest']} is damaged")
        for at, _, files in os.walk(root):
            for f in (f for f in files if f.startswith(".wh.")):
                os.unlink(os.path.join(at, f))
                x = os.path.join(at, f[4:])
                if f != ".wh..wh..opq" and os.path.lexists(x):
                    shutil.rmtree(x) if os.path.isdir(x) and not os.path.islink(x) else os.unlink(x)


main(*sys.argv[1:])
