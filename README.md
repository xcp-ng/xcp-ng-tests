# Skeleton of an extension of xcp-ng-tests

An extension is a directory of tests of xcp-ng-tests that may be absent, usually a git submodule.
xcp-ng-tests declares it in `lib/extensions.py`, and loads its `extension.py` when the directory is there.

This branch is a template with an option, `--skeleton-message`, a job, `skeleton`, and a test that has the
host echo the message.

## Start an extension from it

1. Create an orphan branch from this one, e.g. `extensions/foo`, and rename the option, the job and the tests.
2. Add it as a submodule of xcp-ng-tests, from the same repository:

   ```
   git submodule add -b extensions/foo ../xcp-ng-tests.git tests/foo
   ```

3. Declare it in `EXTENSIONS` of `lib/extensions.py`: `"foo": "tests/foo"`.

## Run its tests

```
./jobs.py run skeleton <host>
pytest tests/skeleton --hosts=<host> --skeleton-message=hi
```

Without the submodule, the job and the option don't exist, and `./jobs.py check` skips the extension
(`--require-extensions` makes it fail).
