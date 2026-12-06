# Changelog

## Unreleased

### Changed

- Releases are ordered by firmware version instead of publish date. A bridge
  release published after a newer one now sorts in between: the newer release
  stays "latest", nodes already on it aren't offered the bridge, and a
  multi-step LoRa update can step through it.

### Added

- Tests for release ordering (`python3 -m unittest discover tests`).
