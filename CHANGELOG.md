# Changelog

What changed in each release of this plugin. Versions follow [semantic versioning](https://semver.org).

## [Unreleased]

- The first release: indexes the archive.org items you list from their metadata, offers each item that has one of a
  game's dumps (by checksum, by the DAT's names, by an archive named after the dump, or by the closest name), and
  downloads the chosen files, checked against archive.org's sizes and MD5s. The index is refreshed on an interval, or
  when you press Refresh index, and an archive.org login opens items that ask for one.
