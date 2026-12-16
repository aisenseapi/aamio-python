# aamio add-on template

A starting point for an add-on to [aamio](https://aamio.at). Give the Python,
PHP or Node runtime commands under `aamio addon NAME` and MCP tools named
`aamio_addon_NAME_*`. On contract 2 the core reads `aamio-addon.json` without
running anything. It starts a new process for each call, with a deadline.
The whole contract is at
[aamio.at/docs/addons](https://aamio.at/docs/addons).

The template implements one command and one tool, `wave`, in all three
runtimes. The greeting only uses the optional name. It reads no address book
and sends nothing over the network. Keep any combination of the three.

## Start

1. Press **Use this template** on GitHub or clone the repository. Git archives
   omit the files marked `export-ignore` for Composer.
2. From the root, run the following command once on a fresh copy. Pick a
   short name of 1 to 32 lowercase letters and digits, starting with a letter.

   ```bash
   python rename.py weather
   ```

3. Set your own vendor in `composer.json` if keeping PHP. Write your own
   README. Run `python check.py` after each name or version change. The
   two helper scripts need only Python 3.

The commands below assume you picked `weather`. On an unchanged checkout
use `example` instead. If you only need some runtimes, omit the files below
for each runtime you drop. You can do this before or after renaming.

| Runtime to drop | Files to omit |
|---|---|
| Python | `python/` |
| PHP | `composer.json`, `autoload.php`, `process.php`, `src/`, `tests/` |
| Node | `package.json`, `process.js`, `test/` |

Keep the root `aamio-addon.json` whenever PHP or Node remains. For Python
alone, keep the manifest inside the Python package and omit the root copy.
Each host uses its own entry in `process`.

## Try it

### Node

Use Node 20 or later. The process and its tests have no package dependencies.
From the template root run `npm test` for the process tests. To also run the
two integration tests, point `AAMIO_JS_CHECKOUT` at a working checkout of
the Node host with its dependencies installed. The tests create temporary
homes, simulate npm's file layout, and exercise the real CLI and MCP server.
With no checkout specified the two host tests report a skip.

```bash
export AAMIO_JS_CHECKOUT=/absolute/path/to/aamio-js
npm test
```

In PowerShell set `$env:AAMIO_JS_CHECKOUT = (Resolve-Path 'C:\path\to\aamio-js').Path`
before running `npm test`. To try the actual npm tarball in Bash, run the
following in the renamed template root. The first command makes a temporary
directory. The home itself must be absent at `init`.

```bash
scratch=$(mktemp -d)
home="$scratch/home"
bin="$AAMIO_JS_CHECKOUT/bin/aamio.js"
node "$bin" --home "$home" init
npm pack --ignore-scripts --pack-destination "$scratch"
npm install --prefix "$home/addon-packages/npm" --offline --ignore-scripts --no-audit --no-fund "$scratch/aamio-weather-0.1.0.tgz"
node "$bin" --home "$home" addon list
node "$bin" --home "$home" addon enable weather
node "$bin" --home "$home" addon weather wave --to Kari
node "$bin" --home "$home" addon disable weather
```

The greeting should be `{"hello":"Kari"}`. Remove the temporary directory
when finished. It contains a disposable identity. The Node host discovers
direct npm dependencies in the home's `addon-packages/npm` folder.

### Python

Use aamio 0.6.27 or later. Run these in a virtual environment with a test home.

```bash
cd python
pip install -e ".[test]"
python -m pytest
aamio addon enable weather
aamio addon weather wave --to Kari
```

### PHP

Use aisenseapi/aamio 0.3.13 or later in a project of your own.
`AAMIO_ADDONS` names a checkout to run without installing or enabling it.

```bash
php tests/run.php
composer require aisenseapi/aamio
AAMIO_ADDONS=/path/to/this/checkout vendor/bin/aamio addon weather wave --to Kari
```

## Where the name and the version are

| File | What it says |
|---|---|
| `aamio-addon.json` and `python/src/aamio_NAME/aamio-addon.json` | name, version, the process to run, the commands and the tools. Keep the two copies the same |
| `python/pyproject.toml` | the entry point, `NAME = "aamio_NAME"`, which is how the core finds the package |
| `python/src/aamio_NAME/__init__.py` | `NAME` and `__version__` |
| `composer.json` | `extra.aamio-addon.name` and `"contract": 2` |
| `src/Process.php` and `autoload.php` | `NAME`, `VERSION` and the namespace |
| `package.json` | npm name `aamio-NAME`, version, `aamioAddon` and the files shipped |
| `process.js` | `NAME` and the version loaded from the adjacent `package.json` |

## Write your own

A command goes in the manifest under `commands`, with its `help` and its
`arguments`, and in `handle()` in each process. A tool goes under `tools`,
with a name that starts with `aamio_addon_NAME_`, a description an agent can
act on, and an `inputSchema` with `additionalProperties: false`. The core
refuses any argument the schema does not have. Validate values inside the
process too. For `wave`, `maxLength` counts Unicode code points. The process
defaults a missing, null or empty name to `world`. Other types and names
longer than 64 code points get `invalid_to`.

An answer is `{"result": ..., "exit_code": n, "is_error": bool}`. Every refusal
carries a `reason` and a `fix` that says what to do instead. Standard output
carries the answer and nothing else.

## What a call can request

- `"needs": ["own_key"]` on a command requests the runtime's public key.
  The core keeps the private key.
- For an argument with `"subject": "partner"`, the core looks the name up in
  the address book and hands over the key.
- Use `"host": true` for a website the user must first allow with
  `aamio addon NAME allow`.
- List the names of variables your process reads under `"environment"`.
  `aamio addon list` shows them before the add-on is enabled.
- Set `"runtime": false` on a command that needs no home.
- Set `"deadline_seconds"` between 1 and 120. An answer is at most 1 MB
  and standard error 64 KB.

## Publish

For Python, build the package from `python/` and upload the checked artifacts
to PyPI. For PHP, tag a version and submit the repository to Packagist. For
Node, inspect `npm pack --dry-run --ignore-scripts` and publish the reviewed
tarball to npm under a package name you own. The template assumes the name
`aamio-NAME`. Update the checks if you choose a different naming convention.
Users install the relevant package and run `aamio addon enable NAME`.
Enabling starts the process once to check its answer against its manifest.

## Trust

An add-on on contract 2 is not a sandbox. It runs as the user, with the user's
file permissions and network, and users enable what they trust. Ask for
nothing your add-on does not use, and say in your README what it sends where.

The template is available under MIT No Attribution.
