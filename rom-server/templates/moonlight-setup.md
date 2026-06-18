# Fixing broken `/usr/bin/moonlight` on the RG35XX H

The SlothOS Moonlight wizard failed its Step 1 check. The `moonlight`
binary on the device loads but exits non-zero because it cannot find
its shared libraries:

```
$ moonlight --version
moonlight: error while loading shared libraries: libgamestream.so.4: cannot open shared object file: No such file or directory
```

Most likely cause: the `moonlight-qt` release tarball was extracted
without its bundled `lib/` directory. The binary depends on
`libgamestream.so.4` and `libmoonlight-common.so.4` at runtime.

## Option A — Re-extract the tarball with its libs (fastest)

```sh
# On Lappy, scp the release tarball to the device
scp moonlight-qt-*.tar.gz root@192.168.0.77:/tmp/

# On the device
mkdir -p /tmp/ml-extract && tar -xzf /tmp/moonlight-qt-*.tar.gz -C /tmp/ml-extract
cp -v /tmp/ml-extract/lib/*.so* /usr/lib/aarch64-linux-gnu/
ldconfig
moonlight --version    # expect rc=0
```

## Option B — Build from source on Lappy (slow, reliable)

```sh
# On Lappy (192.168.0.33)
sudo apt build-dep moonlight-qt
git clone https://github.com/LizardByte/moonlight-qt.git
cd moonlight-qt && git submodule update --init --recursive
qmake CONFIG+=disable-extsoup
make -j$(nproc)

# Copy the built binary + libs to the device
scp moonlight /tmp/ml-extract/lib root@192.168.0.77:/tmp/
# then follow Option A's copy step on the device.
```

## Prerequisite: Sunshine must have ≥1 app configured

Even with a working binary, the games grid will be empty until at least
one application is added in Sunshine's web UI. Open
`https://192.168.0.33:47990` from another device, log in, and add an
Application (e.g. a desktop, a Steam Big Picture shortcut, etc.).
