# Xenoblade 3 Research

Tools and notes for researching/analyzing Xenoblade Chronicles 3 data.

`bdat.py` reads hash names at runtime from the `xeno-bdat-hash` submodule at
the repository root. Clone with submodules, or initialize them afterwards:

```sh
git clone --recurse-submodules git@github.com:luminisward/xb3tool.git
git submodule update --init --recursive
```

```text
xb3tool/
  bdat.py
  xeno-bdat-hash/xb3_hashes.all.csv
  xeno-bdat-hash/xbx_hashes.all.csv
```

The CLI detects the game from the BDAT directory and loads its CSV. Updating
the CSV takes effect on the next run; no Python hash dictionary needs updating.
The default path is relative to the script, so running from another working
directory works. Update the submodule to pick up new hash names. Use
`--hash-dir` for a different catalog location:

```sh
python3 bdat.py -l cn -o /tmp/bdat-html bdat_2.2.0
python3 bdat.py --hash-dir /path/to/hash-catalog -l cn -o /tmp/bdat-html bdat_2.2.0
```

Each CSV row must contain an eight-digit hexadecimal hash and its UTF-8 name.
Empty names remain unresolved; hash zero retains the empty string. XBX collision
entries written as `name | alias` use the first name after validating all aliases.
Catalog names take precedence over generated DLC suffix aliases. Missing files,
invalid rows, and mismatched hashes produce an error with the file location.

When importing `bdat`, XB3 parsing initializes the default catalog automatically.
For XBX or a custom directory, initialize once before parsing:

```python
import bdat

bdat.init_unhash('/path/to/xb3tool/xeno-bdat-hash', game='xbx')
```
