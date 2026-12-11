#!/usr/bin/env bash
set -euo pipefail

install_ffmpeg() {
  local apt_options=(
    -o Acquire::Retries=1
    -o Acquire::http::Timeout=15
    -o Acquire::https::Timeout=15
    -o Acquire::http::No-Cache=true
  )
  local ubuntu_sources="${AVO_CI_UBUNTU_APT_SOURCES:-/etc/apt/sources.list.d/ubuntu.sources}"
  if [[ -f "$ubuntu_sources" ]]; then
    # FFmpeg comes from Ubuntu. Unrelated runner feeds can fail independently.
    apt_options+=(
      -o "Dir::Etc::sourcelist=$ubuntu_sources"
      -o Dir::Etc::sourceparts=-
      -o APT::Get::List-Cleanup=0
    )
  fi
  sudo timeout --kill-after=30s 2m apt-get "${apt_options[@]}" update --error-on=any &&
    sudo timeout --kill-after=30s 8m apt-get "${apt_options[@]}" install -y --no-install-recommends "$@" ffmpeg
}

if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null \
  || ! ffmpeg -version >/dev/null 2>&1 || ! ffprobe -version >/dev/null 2>&1; then
  if ! install_ffmpeg; then
    printf '%s\n' 'FFmpeg setup failed. Refreshing package indexes and retrying once.' >&2
    repair_options=()
    if [[ -n "$(timeout 5s dpkg --audit)" ]]; then
      printf '%s\n' 'Configuring packages left by the interrupted installation.' >&2
      configure_status=0
      sudo timeout --kill-after=5s 40s dpkg --configure -a || configure_status=$?
      # An incomplete unpack can leave dependencies for the APT retry to finish.
      if (( configure_status > 1 )); then
        exit "$configure_status"
      fi
      repair_options=(--fix-broken)
    fi
    # Retry via the canonical archive when a hosted regional mirror fails.
    if [[ -f /etc/apt/apt-mirrors.txt ]]; then
      sudo sed -i 's#https\?://\([[:alnum:]-]\+\.\)*archive\.ubuntu\.com/ubuntu#https://archive.ubuntu.com/ubuntu#g' \
        /etc/apt/apt-mirrors.txt
    fi
    install_ffmpeg "${repair_options[@]}"
  fi
fi
ffmpeg -version
ffprobe -version
scratch_dir="$(mktemp -d)"
trap 'rm -rf -- "$scratch_dir"' EXIT
# Exercise the actual fixture inputs/codecs, not just executable presence.
ffmpeg -v error -nostdin -f lavfi -i color=s=128x72:r=25:d=0.1 \
  -f lavfi -i sine=sample_rate=48000:duration=0.1 \
  -c:v ffv1 -c:a pcm_s16le -shortest "$scratch_dir/source.mkv"
ffmpeg -v error -nostdin -i "$scratch_dir/source.mkv" \
  -c:v libx264 -c:a aac "$scratch_dir/proof.mp4"
ffprobe -v error -show_streams "$scratch_dir/proof.mp4"
