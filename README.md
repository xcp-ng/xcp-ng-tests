# Test scripts for XCP-ng

Note: this is a perpetual work in progress. If you encounter any obstacles or bugs, let us know!

## Main requirements

This project encourages the use of [uv](https://github.com/astral-sh/uv) to deal with the python dependencies.

Some tools are required on the host running the tests:
  * python >= 3.11 (from your distro, or from `uv` as described below)
  * `netcat` is required on the machine running the tests.

Extra test-specific requirements are documented in the test file "Requirements" header.

### Quick install

Install `uv` with one of these commands. Using your system's native package
manager is often the most reliable way to ensure `uv` is integrated with your OS
and easily updatable.

| Method                     | Command                     | Note                                                                         |
| -------------------------- | --------------------------- | ---------------------------------------------------------------------------- |
| **System Package Manager** | `<your-pkg-mgr> install uv` | Use your distribution's manager (e.g., `apt`, `dnf`, `pacman`, or `zypper`). |
| **pipx**                   | `pipx install uv`           | Recommended for installing Python tools in isolated environments.            |
| **pip**                    | `pip install uv`            | A fallback if `pipx` is not available.                                       |

You have two options to run the tests:

* with the `uv run` command

You can use the dependencies managed by `uv` by prefixing the commands documented in the next chapters with `uv run`.
For example

~~~sh
uv run pytest
~~~

or

~~~sh
uv run ./jobs.py
~~~

When running the command with `uv run`, `uv` checks that your dependencies are
up to date and updates them if required, before running your command. You're
always sure to have the expected dependencies, even when switching branch!

* by activating the virtual environment

You need to run `uv sync` to install the dependencies managed by uv, and then
activate the virtual environment with

~~~sh
source .venv/bin/activate
~~~

You can then run the commands directly in your shell: `pytest`, `./jobs.py`, …

Note you have to explicitly run `uv sync` when the dependencies are modified in
the project, as `uv` won't ensure that the dependencies are up to date when run
this way.

Running `deactivate` restores your shell configuration.

### Advanced usages

> [!CAUTION]
> These methods don't strictly guarantee the version of the dependencies.

#### Use a specific python interpreter with `uv`

`uv` is able to use any python version accessible on your system. Many `uv`
commands accept a `-p`/`--python` option which takes either the path of the
python interpreter to use, or a python version. `uv` also uses the value of
the `UV_PYTHON` environment variable to set the python interpreter (or version
to use).

So if you want to run this project with your system's interpreter, you can

~~~sh
export UV_PYTHON=$(which python3)
~~~

and then use `uv` as shown in the previous section.

> [!TIP]
> [direnv](https://direnv.net/) may be used to automatically deal with the
> environment variables when you enter the project directory with your shell.

#### Dealing with dependencies without `uv`

This project can be used without `uv`.

If you desire, you can install a virtual environment with

~~~sh
python3 -m venv .venv
source .venv/bin/activate
~~~

or skip the virtual environment entirely and just go with a user or system
installation of the dependencies.

The base dependencies can be installed with

~~~sh
pip install -r requirements/base.txt
~~~

Optionally, you can install the development dependencies with

~~~sh
pip install -r requirements/dev.txt
~~~

### Adding python dependencies

When adding a dependency, run

~~~sh
uv add --raw my_dep
~~~

This command installs the dependency locally and update the `uv.lock` file.

> [!NOTE]
> In order to keep this project usable with dependency packaged by the system,
> we always use `uv add` with the `--raw` command line option.

The lock file allows `uv` to install the dependencies at the exact same versions
on all the environments.

## Other requirements
* XCP-ng hosts that you can ssh to using an SSH key, non-interactively
* VM images suited to what the tests want. Some tests want a linux VM with SSH, available to import as an OVA over HTTP, for example.

On XCP-ng's test lab, the CI SSH private key allows to connect to any host installed for CI via PXE, and to any linux VM imported from pre-made images (OVA).

For Guest UEFI Secure Boot tests, the requirements are:
* Test Runner (where pytest will be executed)
    * `sbsign` or `pesign`
    * If using `pesign`, `certutil` and `pk12util` must also be installed.
      These should be included as package dependencies for your distro.
    * `openssl`
* VM
    * `chattr`
    * `efitools` for uefistored (in 8.2) or varstored (in 8.3+) auth var tests
    * `util-linux` for uefistored (in 8.2) or varstored (in 8.3+) auth var tests in Alpine VMs

Many tests have specific requirements, detailed in a comment at the top of the test file: minimal number of hosts in a pool, number of pools, VMs with specific characteristics (OS, BIOS vs UEFI, additional tools installed in the VM, additional networks in the pool, presence of an unused disk on one host or every host...). Markers, jobs defined in `jobs.py` (`./jobs.py show JOBNAME` will display the requirements and the reference to a VM or VM group), VMs and VM groups defined in `vm_data.py` may all help understanding what tests can run with what VMs.

## Configuration

### Using lib/config.toml

Test configuration is managed via TOML files. The project includes a `lib/config.toml` file with all default settings.

#### Default configuration

The `lib/config.toml` file contains all default settings for:
- Host SSH credentials and per-host overrides
- Network definitions
- PXE server configuration
- VM images and ISO definitions
- Storage device configurations (NFS, CIFS, CephFS, MooseFS, LVM iSCSI)
- Guest tools (Windows, other)
- Test utilities and SSH keys

#### Custom configuration

To customize settings for your environment:

1. **Create a custom config file** (e.g., `config.local.toml`):
   ```toml
   [host]
   default_user = "root"
   default_password = "your-password"

   [host.per_host]
   "192.168.1.10" = { user = "custom_user", password = "custom_pass" }

   [pxe]
   config_server = "pxe.example.com"
   arp_server = "pxe.example.com"

   [storage.nfs]
   server = "10.0.0.2"
   serverpath = "/mnt/shared"
   ```

2. **Run tests with custom config**:
   ```bash
   pytest --config=local --hosts=10.0.0.1
   ```

   This loads `lib/config.toml` first, then merges `config.local.toml` on top.

#### Configuration file paths

- `lib/config.toml` — base config (always loaded, lowest priority)
- `config.local.toml` — local defaults (auto-loaded if exists and no `--config`/`XCPNG_CONFIG` specified)
- `XCPNG_CONFIG=NAME` or `XCPNG_CONFIG=<path>` — env var equivalent of `--config`
- `XCPNG_CONFIG_DIR=DIR` — directory where profile names are looked up
  (`config.NAME.toml`); falls back to the repository root
- `--config=NAME` — environment-specific overrides (`config.NAME.toml`)
- `--config=<path>` — a config overlay file from anywhere on disk
- `--config-value KEY=VALUE` — override a single config value (repeatable),
  e.g. `--config-value host.default_password=foo`. The key is a dotted path,
  with double quotes around segments that contain dots
  (`--config-value 'hosts."10.30.0.56".user=root'`).
- `tools.py dump-config` / `migrate-data-py` print only the values that differ
  from the base `lib/config.toml`; add `--all` to include the values that are the
  same too.
- `tools.py diff-config CONFIG1 CONFIG2` — compare two config files and print
  a unified diff (password hashes are ignored); exit code 0 when identical,
  1 when they differ.

The `--config` flag is optional. When not specified, the `XCPNG_CONFIG` env var
is used if set. When neither is set:
1. `lib/config.toml` is loaded first
2. If `config.local.toml` exists, it is merged on top (auto-detected)

Overrides stack from lowest to highest priority:
`lib/config.toml` < overlay (`--config`/`XCPNG_CONFIG`) < `XCPNG_TESTS_*` env vars
< `--config-value`.

List values normally replace the value from a lower-priority layer. Overlays
can add or remove items from the supported list fields with quoted `+field` or
`-field` keys, for example:

```toml
[network]
"+free_nics" = ["eth2"]
"-free_nics" = ["eth0"]
```

This is supported for `network.free_nics`, repository lists under
`tools.update`, and repository lists under individual `hosts` entries. `+`
preserves existing order and ignores duplicates; `-` removes matching items.

When given, the value is resolved to a file in this order:
1. as given (absolute, or relative to the current directory)
2. as a short name (`config.NAME.toml`), in the `XCPNG_CONFIG_DIR` directory
   when that env var is set, then in the repository root

Only values given as paths are resolved relative to the current directory;
short names (`config.NAME.toml`) are looked up in `XCPNG_CONFIG_DIR` or the
repository root, never in the current directory.

For example, running from another directory:

```bash
pytest foo -c ../../inventory/cgt1-qcow2.toml
```

loads `lib/config.toml` first, then merges `../../inventory/cgt1-qcow2.toml` on top.
The `include` key inside any config file is resolved against the file's own
directory first, then against the main xcp-ng-tests directory, so an overlay
in another directory can reuse files from the tests repository.

This allows you to:
- Commit `lib/config.toml` with project defaults to version control
- Create `config.local.toml` locally (ignored by git) for your standard environment
- Create `config.prod.toml`, `config.ci.toml`, etc. for other environments and select with `--config=prod` (or `XCPNG_CONFIG=prod`)
- Point `--config` (or `XCPNG_CONFIG`) at an overlay file kept anywhere on disk

## Running tests

Refer to pytest's documentation or tutorials to understand how to start tests or groups of tests.

Examples:
```
pytest tests/storage/ext/test_ext_sr.py --hosts=10.0.0.1
pytest tests/storage/zfs/test_zfs_sr_crosspool_migration.py --hosts=10.0.0.1,10.0.0.2 --vm=mini-linux-x86_64-uefi
pytest tests/misc/test_vm_basic_operations.py --hosts=10.0.0.1 --vm=mini-linux-x86_64-bios --vm=mini-linux-x86_64-uefi
```

Most tests take a `--hosts=yourtesthost` (or `--hosts=host1,host2,...` if they need several pools, e.g. crosspool migration tests).
The `--hosts` parameter can be specified several times. Then `pytest` will run the tests on each host or group of hosts, sequentially.
If `--hosts` is not given, the hosts listed in the `[hosts]` section of the config file are used instead.

When a test requires a single pool of several hosts, only mention the master host in the `--hosts` option.

Some tests accept an optional `--vm=OVA_URL|VM_key|IP_address` parameter. Those are tests that will import a VM before testing stuff on it:
* `OVA_URL` is a URL to download an OVA. It can also be simply a filename, if your `lib/config.toml`'s `vm.def_url` is correctly defined.
* `VM_key` refers to a key in `lib/config.toml`'s `vm.images` section. Example: `mini-linux-x86_64-uefi`.
* `IP_address` allows you to reuse an existing running VM, skipping the whole import, start, wait for VM to be up setup. Can be useful as a development tool. Some tests that accept `--vm` do not support it.
If `--vm` is not specified, defaults defined by the tests will be used.
The `--vm` parameter can be specified several times. Then pytest will run several instances of the tests sequentially, one for each VM.

Some tests support an optional `--volume-size` parameter to configure the size of test VDIs (virtual disk images). This parameter accepts size strings like `1GiB`, `2.5TiB`, `500MiB`, byte values, or symbolic values `VHD_MAX` and `QCOW2_MAX`. The default is `1GiB`. This is useful for testing with larger volumes. Example:
```
pytest tests/storage/ext/test_ext_sr.py --hosts=10.0.0.1 --volume-size=10GiB
```

`--volume-size` also accepts `FORMAT_MAX`, which resolves to the maximum VDI size for the image format each test runs on (`VHD_MAX` for `vhd`, `QCOW2_MAX` for `qcow2`). This allows a single command to cover both formats, e.g. with `--image-format=qcow2,vhd`.

Related `--write-volume-cap` parameter caps the amount of data actually written to a volume (default `2GiB`). Besides absolute sizes, it accepts `FORMAT_MAX` (write the whole volume) or a percentage of the resolved `--volume-size`, e.g. `50%`. Example:
```
pytest tests/storage/ext/test_ext_sr.py --hosts=10.0.0.1 --volume-size=FORMAT_MAX --write-volume-cap=100% --image-format=qcow2,vhd
```

See also, below: "Markers and test selection" and "Running test jobs with `jobs.py`"

### Interrupting tests

Ctrl+C ends the session gracefully: the current test is interrupted, and the fixtures are torn down. A fixture setup in progress (e.g. a VM import) completes first, so that it's torn down too, and a teardown in progress goes on. Press Ctrl+C again not to wait for them. In a test, the `interrupt_shield` fixture gives the same protection to a step creating a resource (or changing a setting) and registering its cleanup with `defer`.

In a terminal, Ctrl+C also interrupts the commands run by pytest (e.g. `ssh`), which can make a fixture setup fail: `kill -INT <pytest's PID>` interrupts pytest only.

### Test log level

Using `pytest` you can choose to change the log level that appears in your console with the [`--log-cli-level` option](https://docs.pytest.org/en/latest/how-to/logging.html#live-logs).

To log to a file you can use `--log-file` option and choose the level with `--log-file-level`.

More info about pytest logging available here: https://docs.pytest.org/en/latest/how-to/logging.html.

See also, below: "Markers and test selection" and "Running test jobs with `jobs.py`"

### Markers and test selection

pytest allows the use of markers to select tests, using the `-m` switch.

Refer to the marker definitions in our `pytest.ini`.

We defined various markers, that currently belong to the following conceptual families of markers:
* Descriptive markers:
  * Automatically added based on the fixtures required by the tests: do they require a VM? Unix? Windows? UEFI? Do they need a free disk that they can format? Do they require a second host in the first pool? A second pool? /!\ Not all fixtures are automatically translated into markers! (this is handled by the `pytest_collection_modifyitems` hook in `conftest.py`)
  * Manually added to the tests by developers for easier test filtering: does the test reboot a host? Is it a flaky test? Does it have complex prerequisites?
* Target markers, manually added, that hint about what kind of configuration is best appropriate with a given test:
  * Tests that should preferably just run with a small and fast-booting VM, for faster execution.
  * Tests that should be run on the largest variety of VMs.
  * Tests that should be run at least once with a very big VM.
* Markers used in the tests themselves to change their behaviour. Those won't be very useful to select tests with `-m`. We're just mentioning them for the sake of completeness.

Here's an example of selection we can do thanks to the markers:

```
# Run storage driver tests that either need no VM at all, or advise to use a small VM. Exclude tests that reboot the hosts.
pytest tests/storage -m "(small_vm or no_vm) and not reboot" --hosts=ip_of_poolmaster1,ip_of_poolmaster2 --vm=http://path/to/a_small_vm.xva
```

Another example:

```
# Run secure boot tests that require a Unix VM (as opposed to a Windows VM) and that should ideally be run on a large variety of VMs
pytest tests/uefi_sb -m "multi_vms and unix_vm" --hosts=ip_of_poolmaster --vm=http://path/to/unix_vm_1.xva --vm=http://path/to/unix_vm_2.xva --vm=http://path/to/unix_vm_3.xva
```


The `-k` option may also be used to select tests, but this time based on their name. To be used with caution as this can be a fragile filter.

TIP: Use pytest's `--collect-only` parameter to list the tests and check the effect of your selection, before actually running them.

Options `-m` and `-k` are heavily used in `jobs.py`.

### Running test jobs with `jobs.py`

`jobs.py` is a script that was primarily developed to define test jobs that we can run in our test automation. There are various constraints to take into account. Mainly: test prerequisites (pools and VMs), test duration (some tests can be very long), and also whether the tests will make the pool temporarily unavailable (tests that reboot), or whether the tests are flaky (usually pass, but sometimes fail for a reason difficult to avoid or fix).

We wanted the job definitions to be in this git repository, that's why the job definitions are in the `jobs.py` file itself (plus `vm_data.py` for VM selection).

To use `./jobs.py`, you also need to populate `vm_data.py` to define the VM groups that are necessary to run jobs (unless `--vm` is provided on the command line to override the defaults).

#### List jobs
```
$ ./jobs.py list
postinstall: Minimal set of tests to run after an installation or an upgrade.
postinstall-intrapool-migrate: Minimal intra-pool live-migrate tests to run after an installation or an upgrade.
postinstall-with-tls: Minimal set of tests to run after an installation or an upgrade, and after enabling TLS verification in the case of an upgrade. Includes a pool join test.
main: a group of not-too-long tests that run either without a VM, or with a single small one
main-multi-unix: a group of tests that need to run on the largest variety of VMs - unix split
main-multi-windows: a group of tests that need to run on the largest variety of VMs - windows split
main-multi-all: a group of tests that need to run on the largest variety of VMs - both unix and windows
network-advanced: a group of network tests with complex prerequisites
packages: tests that packages can be installed correctly
storage-main: tests all storage drivers, but avoids migrations and reboots
storage-main-large-thin: same as storage-main with 3TiB VDIs, no large gzip XVAs creation and no test requiring 3TiB allocation
storage-main-large-thick: same as storage-main with 3TiB VDIs, no gzip XVAs and tests requiring 3TiB allocation
storage-main-large-full-write: storage tests actually writing the full 3TiB volumes
storage-migrations: tests migrations with all storage drivers
storage-migrations-large-thin: same as storage-migrations with 3TiB VDIs, and no test requiring 3TiB allocation
storage-migrations-large-thick: same as storage-migrations with 3TiB VDIs, and tests requiring 3TiB allocation
storage-reboots: storage driver tests that involve rebooting hosts (except flaky tests)
storage-quicktest: runs `quicktest` on all storage drivers
storage-benchmarks: runs disk benchmark tests
linstor-main: tests the linstor storage driver, but avoids migrations and reboots
linstor-migrations: tests migrations with the linstor storage driver
linstor-reboots: linstor storage driver tests that involve rebooting hosts
linstor-quicktest: runs `quicktest` on the linstor storage driver`
largeblock-main: tests the largeblock storage driver. avoids quicktest, migrations and reboots
largeblock-migrations: a group of tests that need to run on hosts with 4KiB disks and migrates the VDI around
largeblock-reboots: largeblock storage driver tests that involve rebooting hosts
largeblock-quicktest: runs `quicktest` on the largeblock storage driver
sb-main: tests uefistored/varstored and SecureBoot using a small unix VM (or no VM when none needed)
sb-certificates: tests certificate propagation to disk by XAPI, and to VMs by uefistored/varstored
sb-windows: tests uefistored/varstored and SecureBoot using a Windows VM
sb-unix-multi: checks basic Secure-Boot support on a variety of Unix VMs
sb-windows-multi: checks basic Secure-Boot support on a variety of Windows VMs
tools-unix: tests our unix guest tools on a single small VM
tools-unix-multi: tests our unix guest tools on a variety of VMs
tools-windows: tests our windows guest tools on a variety of VMs
xen: Testing of the Xen hypervisor itself
vtpm: Testing vTPM functionalities
flaky: tests that usually pass, but sometimes fail unexpectedly
xo: tests that use Xen Orchestra, via xo-cli
pci-passthrough: Testing PCI passthrough functionalities
fs-diff: Check for differences between 2 hosts file system
pool-reboot: Tests centered on pools with join/eject causing reboots
limit-tests: Tests verifying we can hit our supported limits
rpu: Test the rolling pool update process, both manually and through XO
```

#### Display information about a job
```
$ ./jobs.py show sb-unix-multi
{
    "description": "checks basic Secure-Boot support on a variety of Unix VMs",
    "requirements": [
        "A pool >= 8.2.1. One host is enough.",
        "A variety of UEFI Unix VMs.",
        "See README.md for requirements on the test runner itself."
    ],
    "nb_pools": 1,
    "params": {
        "--vm[]": "multi/uefi_unix"
    },
    "paths": [
        "tests/uefi_sb"
    ],
    "markers": "multi_vms and unix_vm"
}
```

Here you get the requirements for the job and the test selection (`paths` and optionally `markers` and/or `name_filter`).

A very important information is also the `--vm` (single VM) or `--vm[]` (multiple VMs) parameter. The value is the key of a list of VMs that must be defined in `vm_data.py`, or the job won't execute (actually, you can still execute the job by passing one or more `--vm` parameters manually). Check the example `vm_data.py-dist` file. Inside XCP-ng's testing lab, a ready to use `vm_data.py` is available that lists the VMs available in the lab.

#### Display more information about a job
There are two more commands that you can use to display information about a job:

```
$ ./jobs.py collect tools-unix
[...]
collected 6 items

<Package unix>
  <Module test_guest_tools_unix.py>
    <Class TestGuestToolsUnix>
      <Function test_install[hosts0-http://pxe/images/alpine-uefi-minimal-efitools-3.12.0.xva]>
      <Function test_check_tools[hosts0-http://pxe/images/alpine-uefi-minimal-efitools-3.12.0.xva]>
      <Function test_check_tools_after_reboot[hosts0-http://pxe/images/alpine-uefi-minimal-efitools-3.12.0.xva]>
      <Function test_xenstore[hosts0-http://pxe/images/alpine-uefi-minimal-efitools-3.12.0.xva]>
      <Function test_clean_shutdown[hosts0-http://pxe/images/alpine-uefi-minimal-efitools-3.12.0.xva]>
      <Function test_storage_migration[hosts0-http://pxe/images/alpine-uefi-minimal-efitools-3.12.0.xva]>
```

This lists the tests that are selected by the job. Tests may be repeated if they will run several times, as in the case of this example because there are 3 VMs to test. I chose a job whose output is small for the sake of documentation conciseness, but the output can be a lot bigger!

Lastly, the `run` command with the `--print-only` switch will display the command it would execute, but not execute it.

```
# job with default parameters
$ ./jobs.py run --print-only sb-unix-multi ip_of_poolmaster
pytest tests/uefi_sb -m "multi_vms and unix_vm" --hosts=ip_of_poolmaster --vm=http://path/to/vm1.xva --vm=http://path/to/vm2.xva --vm=http://path/to/vm3.xva

# same, but we override the list of VMs
$ ./jobs.py run --print-only sb-unix-multi ip_of_poolmaster --vm=http://path/to/vm4.xva
pytest tests/uefi_sb -m "multi_vms and unix_vm" --hosts=ip_of_poolmaster --vm=http://path/to/vm4.xva
```

#### Run a job
```
usage: jobs.py run [-h] [-c PATH] [--config-value KEY=VALUE] [--print-only] job [hosts] ...

positional arguments:
  job               name of the job to run.
  hosts             master host(s) of pools to run the tests on, comma-separated.
                    When omitted, the hosts from the config's [hosts] section are used.
  pytest_args       all additional arguments after the last positional argument will be passed to pytest and replace default job params if needed.

optional arguments:
  -h, --help        show this help message and exit
  -c PATH, --config PATH  config overlay: a .toml file path or profile name
  --config-value KEY=VALUE  override a config value (repeatable; highest priority)
  --print-only, -p  print the command, but don't run it. Must be specified before positional arguments.
```

Example:
```
# job with default parameters
$ ./jobs.py run sb-unix-multi ip_of_poolmaster
pytest tests/uefi_sb -m "multi_vms and unix_vm" --hosts=ip_of_poolmaster --vm=http://path/to/vm1.xva --vm=http://path/to/vm2.xva --vm=http://path/to/vm3.xva
[... job executes...]
```

Any parameter added at the end of the command will be passed to `pytest`. Any parameter added that is already defined in the job's "params" (see output of `./jobs.py show`) will replace it, and `--vm` also replaces `--vm[]` in the case of jobs designed to run tests on multiple VMs.

`jobs.py` reads the same configuration as `pytest` and `tools.py`:
`-c`/`--config`, the `XCPNG_CONFIG`/`XCPNG_CONFIG_DIR` env vars and
`--config-value` are supported, and when no hosts are given, `jobs.py run`
falls back to the hosts defined in the config's `[hosts]` section. The
config options must be specified before the positional `job`/`hosts`
arguments (like `--print-only`), otherwise they are forwarded to pytest.

```
# same, but we override the list of VMs
$ ./jobs.py run --print-only sb-unix-multi ip_of_poolmaster --vm=http://path/to/vm4.xva
pytest tests/uefi_sb -m "multi_vms and unix_vm" --hosts=ip_of_poolmaster --vm=http://path/to/vm4.xva
[... job executes...]
```


#### Check job consistency
`./jobs.py check` will attempt to check whether the jobs are consistent. For example: are all tests defined in this repository selected in at least one job?

It is automatically executed after every pull request or commit pushed to this repository.

#### More
Check `./jobs.py --help` and `./jobs.py {command name} --help`.

## Development

This project uses %pyright% as code checkers to ensure a high quality and coherence of the code.
`pyright` run in the CI on github and will report any failure in the PRs.

To run the checkers locally, you need to install the dev dependencies, and run these commands:

```sh
ruff check .
autopep8 --global-config /dev/null --diff --exit-code
flake8
pyright .
```

> [!NOTE]
> There is also a `Makefile` to run checks, just launch `make` command at root level project.
> If `make` fails with formatting or linting issues that can be fixed automatically (such as ordering imports), you can run `make fix` to automatically fix those.
> Note that `make` and `make fix` run on all files managed by git (untracked files won't be checked or modified, respectively)

The code checker diagnostics can also be shown directly in your IDE or text editor, by using plugins or language
servers (LSP).

These configurations are provided as optional suggestions for convenience and do not imply official support or a
requirement to use specific tools.

### Pre-commit hook

#### General

The repository has a [prek](https://prek.j178.dev/) configuration, which allows for making sure that each commit created is compliant with the [code checking implemented in the CI](./.github/workflows/code-checkers.yml). This feature is **opt-in** and can be run manually.

This tool is configured via the [`.pre-commit-config.yaml`](./.pre-commit-config.yaml) file.

In order to run all the checks that the CI performs, you can simply run:
```shell
$ uv run prek -a
ruff-fix.................................................................Passed
autopep8-fix.............................................................Passed
flake8...................................................................Passed
pyright..................................................................Passed
```

#### Install git hooks

[prek](https://prek.j178.dev/) really shines once you start to run it automatically before each commit.
For this, we need to tell [prek](https://prek.j178.dev/) to install a [git hook](https://git-scm.com/book/en/v2/Customizing-Git-Git-Hooks) in our local repository:

```bash
$ uv run prek install
```

Note that you can easily remove this hook by running:

```bash
$ uv run prek uninstall
```

Once the hooks are in place, `git commit` will automatically:
- stash the changes that are not staged for this commit
- perform the `ruff`, `autopep8`, `flake8` and `pyright` checks (unless the staged changes do not affect any python files, in which case the checks are skipped)
- re-apply the changes that were stashed

If the checks happen to fail, the commit is cancelled.

If for some reason, you are fine with a specific check failing, you can simply skip it with the `SKIP` environment variable.
You can also bypass all the hooks by adding the git option `--no-verify`, or the environment variable `GIT_NO_HOOKS=1`:

```bash
# Only skip the `flake8` hook
$ SKIP=flake8 git commit -m "my message"
# Do not run any hook before commit
$ git commit -m "my message" --no-verify
# Same thing, using an environment variable instead
$ GIT_NO_HOOKS=1 git commit -m "my message"
```

### [VSCodium](https://vscodium.com/)

A few plugins are recommended to properly report the diagnostics during the development:
* [BasedPyright](https://open-vsx.org/extension/detachhead/basedpyright)
* [flake8](https://open-vsx.org/extension/ms-python/flake8)
* [ruff](https://open-vsx.org/extension/charliermarsh/ruff)
* [pytest Language Server](https://open-vsx.org/extension/bellini666/pytest-language-server)
* [autopep8](https://open-vsx.org/extension/ms-python/autopep8)


You can ensure VS Code automatically formats all your Python files by setting the following in your User settings
(View > Command Palette… and run Preferences: Open User Settings (JSON)):

~~~json
  "[python]": {
    "editor.defaultFormatter": "ms-python.autopep8",
    "editor.formatOnSave": true
  }
~~~

### [Helix](https://helix-editor.com/)

Install the required language servers:
* [BasedPyright](https://docs.basedpyright.com/latest/) with `uv tool install basedpyright`
* [pylsp](https://github.com/python-lsp/python-lsp-server) with `uv tool install python-lsp-server[flake8] --with pylsp-rope`.
  It's used to get immediate flake8 feedback in the text editor.
* [pytest-language-server](https://github.com/bellini666/pytest-language-server) with
  `uv tool install pytest-language-server`. It allows to navigate in pytest fixtures.

[ruff](https://docs.astral.sh/ruff/), which is also used as a language server, is already installed as a dev dependency.

Create a `.helix/language.toml` in the project. Make sure to exclude it in git,
either in your user configuration (`~/.config/git/ignore`) or in the project
configuration (`.git/info/exclude`).

~~~toml
[[language]]
name = "python"
language-servers = [
  "pytest-language-server",
  "basedpyright",
  "pylsp",
  "ruff",
]
formatter = { command = "bash", args = ["-c", "ruff check --fix --silent --stdin-filename %sh{realpath %{buffer_name}} | autopep8 -"] }
auto-format = true

[language-server.basedpyright]
environment = { "LANG" = "en" }
config.basedpyright.analysis = { typeCheckingMode = "standard", diagnosticMode = "workspace" }

[language-server.pylsp.config.pylsp.plugins]
autopep8.enabled = false
flake8.enabled = true
jedi.enabled = false
mccabe.enabled = false
preload.enabled = false
pycodestyle.enabled = false
pydocstyle.enabled = false
pyflakes.enabled = false
pylint.enabled = false
yapf.enabled = false
~~~

### Other LSP-Compatible Editors

Most modern editors use the Language Server Protocol (LSP) to enhance
functionality. The following servers are generally suggested for this project:

* basedpyright: Real-time type checking ('uv tool install basedpyright').
* pylsp: Coding style feedback via flake8 (`uv tool install "python-lsp-server[flake8]"`).
* ruff: Immediate linting (included as a dev dependency).

Configuration is highly editor-specific; please consult your editor's
documentation. Contributions to these docs via PR are always welcome!

### Others

Please add your configuration hints here!

## VM setup
Many tests expect VMs with:
* OpenSSH server installed and accepting pubkey authentication for the `root` user
* Guest tools installed so that the VM reports its IP address, can be shutdown cleanly, and migrated without issues
* Other common prerequisites detailed below.

Here are instructions that should help creating such VMs.

### Linux and other unixes

* Eject installation ISO
* Setup network
* Install openssh-server and enable it
* Install bash in order to ensure a common shell is available in all test VMs
* Install guest tools, then eject guest tools ISO
* Add a SSH public key in /root/.ssh/authorized_keys (mode 0600) so that tests may run SSH commands inside the VMs
  * For XCP-ng's test lab, add XCP-ng's CI public key
* Test you can ssh to it
* Reboot, check everything is fine
* Poweroff

Special cases:
* CentOS 6:
  * requires this: `restorecon -r /root/.ssh`
  * comment out HWADDR in `/etc/sysconfig/network-scripts/ifcfg-eth0` else any copy of this VM will refuse to start the network on eth0 because the MAC address changed
* Alpine (for uefistored auth var tests):
  * Install `util-linux`:
    ```
    apk update
    apk add --upgrade util-linux
    ```

### Windows 10

* Create user root
* Eject installation ISO
* Install OpenSSH Server: Apps & Features > Optional features > Add a feature > Open SSH server
* Enable it: https://docs.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse#initial-configuration-of-ssh-server
```
Start-Service sshd
Set-Service -Name sshd -StartupType 'Automatic'
# Confirm the Firewall rule is configured. It should be created automatically by setup.
Get-NetFirewallRule -Name *ssh*
# There should be a firewall rule named "OpenSSH-Server-In-TCP", which should be enabled
# If the firewall does not exist, create one
New-NetFirewallRule -Name sshd -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
```
* Try to login as root
* Install git for windows (includes git-bash)
* Make bash the default shell for OpenSSH sessions: https://docs.microsoft.com/en-us/windows-server/administration/openssh/openssh_server_configuration
```
New-ItemProperty -Path "HKLM:\SOFTWARE\OpenSSH" -Name DefaultShell -Value "C:\Program Files\Git\bin\bash.exe" -PropertyType String -Force
```
* Allow pubkey authentication with XCP-ng's CI key
  * From linux: `ssh-copy-id -i ~/.ssh/id_rsa_xcpngci.pub root@{VM IP address}`
  * Then fix the rights of C:\Users\root\.ssh\authorized_keys:
    * Properties > Security > Advanced > Disabled inheritance > Convert inherited permissions > Leave only exactly two entries: SYSTEM and root.
  * Also copy the authorized_keys file to C:\ProgramData\ssh\administrators_authorized_keys
  * Fix its rights: leave only Administrators and SYSTEM.
* Check ssh to the VM works without asking for a password and opens bash as expected
* Reboot, check it's still OK
* Poweroff

## install_xcpng.py

This script installs, upgrades or restores XCP-ng in a VM using a PXE server whose configuration can be defined dynamically. Basically, it writes files in a directory named after the MAC address of the VM, on a PXE server that will then build a boot configuration for the given MAC address. This is rather specific to Vates' test lab at the moment. If you are interested in automated installation in general, check https://xcp-ng.org/docs/install.html#automated-install.

```
usage: install_xcpng.py [-h] [--installer INSTALLER] host vm_uuid action xcpng_version
```

Installation example:
```
python scripts/test_install_xcpng.py 10.0.0.2 3bdf2cc6-4e6e-526d-4f18-bf7899953af6 install 8.2.1 --installer=https://mirrors.xcp-ng.org/netinstall/8.2.1/
```

Upgrade example:
```
python scripts/test_install_xcpng.py 10.0.0.2 f0f5f010-80c6-25ae-44a2-1fb154e32d14 upgrade 8.2.1
```

Restore example:
```
python scripts/test_install_xcpng.py 10.0.0.2 f0f5f010-80c6-25ae-44a2-1fb154e32d14 restore 8.2.1
```
Note: in case of restore, the version must be that of the installer (here 8.2.1), not the version of XCP-ng that will be restored.

The script requires the addressable name or IP of the PXE config server to be defined in `lib/config.toml`:
```toml
[pxe]
config_server = "pxe"
```

The `installer` parameter is optional. If you leave it empty it will be automatically defined as `http://<PXE_CONFIG_SERVER>/installers/xcp-ng/<version>/`.

## xva_bridge.py

This script gets and sets the XAPI bridge and compression method of an XVA file. It requires libarchive-c==5.3.

To print an XVA file's bridge value and compression method:

```
$ xva_bridge.py alpine-minimal-3.12.0.xva -v
DEBUG:root:Compression: zstd
DEBUG:root:Header is 23889 bytes
INFO:root:Found bridge xenbr0
```

To set an XVA file's bridge value and compression method. By default, the script will save the resulting archive to `xva_path.new`:

```
$ xva_bridge.py alpine-minimal-3.12.0.xva --set-bridge xenbr0
INFO:root:Found bridge xapi1
INFO:root:Output path: alpine-minimal-3.12.0.xva.new
INFO:root:Setting bridge to xenbr0
```

For more details, see `xva_bridge.py --help`.

## Tools

Helper tools are available through the entrypoint `scripts/tools.py`:

```bash
uv run scripts/tools.py -h
```

### Update

This command performs an update operation on remote targets.

```bash
uv run scripts/tools.py update -H master1 master2
```

For each pool target :

1. Update master host of the pool:
  * Clean cached metadata
  * Update with repository manager (yum): Optionally enables or disables repositories
  * Reboot
2. Get other hosts of the pool
  * Repeat step `1.` for each host

**Inventory**

By default, hosts and repository settings are read from the same config file as
the tests (`lib/config.toml`, auto-merged with `config.local.toml` when present).
A different overlay can be picked with `-c/--config` (or the `XCPNG_CONFIG`
env var), accepting a `.toml` file path (relative to the current directory) or
a profile name (`config.PROFILE.toml`):

```bash
uv run scripts/tools.py update
uv run scripts/tools.py update -c ../../inventory/cgt1-qcow2.toml
uv run scripts/tools.py update -c prod
```

Hosts are the keys of the `[hosts]` table, and per-host values override the
inventory defaults from the `[tools.update]` table:

```toml
# lib/config.toml

[tools.update]
repositories = ["xcp-ng-base"]
disabled_repositories = ["epel"]
hosting_pool = "10.30.0.50"

[hosts]
"10.30.0.56" = {}
"10.30.0.59" = { repositories = ["xcp-ng-updates"] }  # overrides "[tools.update]"
```

> [!NOTE]
> * `tools.update` is applied to all hosts
> * Values set in a `[hosts]` entry override `tools.update`. The example above
>   would produce the following python dict:
>
> `{'10.30.0.56': {'repositories': ['xcp-ng-base'], 'disabled_repositories': ['epel'], 'hosting_pool': '10.30.0.50'}, '10.30.0.59': {'repositories': ['xcp-ng-updates'], 'disabled_repositories': ['epel'], 'hosting_pool': '10.30.0.50'}}`
>
> * `disabled_repositories` disables one or more repositories during the update. It can be set under `tools.update` or overridden per host.
> * `*` as a repository value disables **all** repositories (e.g. `disabled_repositories = ["*"]`).
>
> * Repos passed to `-e/--enablerepo` and `-x/--disablerepo` flags are added to each host's `repositories` and `disabled_repositories`.
>
> `-H/--hosts` and `-P/--hosting-pool` can be used to temporarily
> override the config file for one-off runs.
