# Changelog

What changed in each release of this plugin. Versions follow [semantic versioning](https://semver.org).

## [Unreleased]

- A file named as the DAT names a dump but with other checksums is offered, lower, rather than passed over: an NES
  ROM with another header than a headered DAT's looks just that way. Romdex checks what arrives.
- Each search writes what it compared to the container's log, so why something wasn't offered can be seen.
- A ROM with a copier header, as NES, Lynx, Atari 7800 and some SNES sets have them, is offered for its dump: it was
  passed over as another dump, since archive.org's checksums count the header. Romdex reads past it.
- A revision named by its letter, such as `Legend of Zelda, The (USA) (Rev-A).nes`, is found for the DAT's
  `(Rev 1)`, and a file named as another of the game's dumps isn't offered as the closest name for this one.

## Unreleased

- Built on [romdex-retriever-kit](https://github.com/Dextrd/romdex-retriever-kit), which now holds the contract's
  models, fetch jobs and staging helpers this plugin kept its own copy of. Nothing it answers changes.
- Torrents, off unless you turn them on with the new `torrents` setting: `uploaded` looks inside the torrents uploaded
  to your items, by name and size, and downloads what it finds there with your qBittorrent, only the dump's files;
  `always` also downloads the items' own files through archive.org's torrent of each item. Built on
  [romdex-retriever-qbit-kit](https://github.com/Dextrd/romdex-retriever-qbit-kit), with its qBittorrent settings and
  the Check reflinks check. The index is read again once, as it now notes each item's torrents.

## [0.1.0]

- The first release: indexes the archive.org items you list from their metadata, offers each item that has one of a
  game's dumps (by checksum, by the DAT's names, by an archive named after the dump, or by the closest name), and
  downloads the chosen files, checked against archive.org's sizes and MD5s. The index is refreshed on an interval, or
  when you press Refresh index, and an archive.org login opens items that ask for one.
