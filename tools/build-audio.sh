#!/usr/bin/env bash
# Run on Linux with gcc-mingw-w64-x86-64-win32, make, curl, xz and zip.
set -euo pipefail
script=$(realpath "$0")
out="$PWD/build"
mkdir -p "$out"
work=$(mktemp -d "$out/ffmpeg.XXXXXX")
cd "$work"
sources="$work/source"
mkdir "$sources"
cp "$script" "$sources/"
cd "$sources"
curl -fsSL --retry 3 -O https://ffmpeg.org/releases/ffmpeg-8.1.4.tar.xz
curl -fsSL --retry 3 -O https://deb.debian.org/debian/pool/main/l/lame/lame_3.100.orig.tar.gz
sha256sum -c <<'CHECKSUMS'
8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac  ffmpeg-8.1.4.tar.xz
ddfe36cab873794038ae2c1210557ad34857a4b6bdc515785d1da9e175b1da1e  lame_3.100.orig.tar.gz
CHECKSUMS
tar -xf lame_3.100.orig.tar.gz -C "$work"
tar -xf ffmpeg-8.1.4.tar.xz -C "$work"

target=x86_64-w64-mingw32
jobs=$(nproc)
cd "$work/lame-3.100"
./configure --host="$target" --prefix="$work/deps" --libdir="$work/deps/lib" \
  --disable-shared --disable-frontend --disable-decoder --disable-nasm --disable-gtktest
make -j"$jobs"
make install

cd "$work/ffmpeg-8.1.4"
./configure --target-os=mingw32 --arch=x86_64 --cross-prefix="$target-" \
  --extra-cflags="-I$work/deps/include" --extra-ldflags="-L$work/deps/lib -static" \
  --disable-autodetect --disable-debug --disable-doc --disable-network --disable-x86asm \
  --disable-avdevice --disable-ffplay --disable-everything --enable-w32threads \
  --enable-ffmpeg --enable-ffprobe --enable-protocol=file,pipe \
  --enable-demuxer=mp3,flac,wav,mov,ogg,aac,ape,wv,aiff,asf --enable-parser=mpegaudio,flac,aac,opus,vorbis \
  --enable-decoder='mp3,mp3float,flac,alac,aac,vorbis,opus,ape,wavpack,wmav1,wmav2,wmapro,wmalossless,wmavoice,pcm*,adpcm_ima_qt,mjpeg,png' \
  --enable-filter=aresample,atrim,asetpts --enable-libmp3lame --enable-encoder=libmp3lame,flac,pcm_s16le \
  --enable-muxer=mp3,flac,null
make -j"$jobs" ffmpeg.exe ffprobe.exe
cp ffmpeg.exe ffprobe.exe "$work/"
cp COPYING.LGPLv2.1 "$work/FFmpeg-LGPL.txt"
cd "$work"
cp lame-3.100/COPYING LAME-COPYING.txt
cp lame-3.100/LICENSE LAME-LICENSE.txt
zip -q -r audio-tools.zip ffmpeg.exe ffprobe.exe *.txt source
mv audio-tools.zip "$out/"
