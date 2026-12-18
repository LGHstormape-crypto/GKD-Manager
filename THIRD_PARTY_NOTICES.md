# Third-Party Notices

This project (`GKD Manager` / 掌机管家) is licensed under the GNU General Public License v3.0 (see [LICENSE](LICENSE)).

It includes or optionally bundles data/components from the following third-party projects:

1. **ROCKNIX (`data/es_systems.cfg`)**
   - Source: https://github.com/ROCKNIX/distribution
   - Used to map handheld platform directories, display names, and supported ROM extensions.
   - Licensed under the terms of the ROCKNIX distribution (GPL / open-source licenses).

2. **Flycast (`data/flycast_arcade_inputs.json`)**
   - Source: https://github.com/flyinghead/flycast
   - Arcade input label definitions used for per-game button mapping on Dreamcast / NAOMI / Atomiswave.
   - Flycast is licensed under the GNU General Public License v2.0.

3. **7-Zip (`tools/7-Zip/7z.exe`, `7z.dll`, `License.txt` in portable Windows builds)**
   - Source: https://www.7-zip.org/
   - The `--release` / Windows portable package built by `build_exe.py` optionally bundles 7-Zip binaries from a local installation to support `.7z` and `.rar` extraction in the PC game library.
   - 7-Zip is licensed under the GNU LGPL (with unRAR restriction; see the bundled `License.txt`).
