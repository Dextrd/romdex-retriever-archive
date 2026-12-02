# Changelog

What changed in each release of this plugin. Versions follow [semantic versioning](https://semver.org).

## [Unreleased]

- A ROM with a copier header, as NES, Lynx, Atari 7800 and some SNES sets have them, is offered for its dump: it was
  passed over as another dump, since archive.org's checksums count the header. Romdex reads past it.
- A revision named by its letter, such as `Legend of Zelda, The (USA) (Rev-A).nes`, is found for the DAT's
  `(Rev 1)`, and a file named as another of the game's dumps isn't offered as the closest name for this one.

## [0.1.0]

- The first release: indexes the archive.org items you list from their metadata, offers each item that has one of a
  game's dumps (by checksum, by the DAT's names, by an archive named after the dump, or by the closest name), and
  downloads the chosen files, checked against archive.org's sizes and MD5s. The index is refreshed on an interval, or
  when you press Refresh index, and an archive.org login opens items that ask for one.
