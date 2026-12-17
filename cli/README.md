# Destiny Repository CLI

CLI for interacting with the destiny repository

Currently runs with the same set of installed dependencies as destiny repository.

## Configuration

Every command takes two shared options:

- `--env` (`-e`): one of `local`, `test`, `development`, `staging`, `production`. Defaults to `local`.
- `--url`: base URL override. Defaults to `http://127.0.0.1:8000` for `local`/`test`, and to the SDK's per-environment URL for `development`/`staging`/`production`.

The base URL and authentication for `development`, `staging`, and `production` are resolved by the SDK, so they need no further configuration. `local` and `test` skip authentication and target localhost (override with `--url`).

## Commands

Run everything from the destiny-repository root directory.

### Robot Registration

Use the following command to register a robot, passing the environment you wish to register the robot in.

You will need to be assigned the `robot.writer` role for destiny repository to be able to run this command.

```sh
uv run python -m cli.register_robot --name "NAME" --owner "OWNER" --description "DESCRIPTION" --env ENVIRONMENT
```

### Importing Several Files

Use the following command to register several files as one import, with a batch per file. `URL_FILE` lists one file URL per line.

You will need to be assigned the `import.writer` role for destiny repository to be able to run this command.

```sh
uv run python -m cli.post_import_files --url-file URL_FILE --processor-name "NAME" --processor-version "VERSION" --source-name "SOURCE" --env ENVIRONMENT
```

It writes `import-record-<id>-batches.csv` beside `URL_FILE`, listing each batch, so keep both outside the repository if the URLs are signed. It then prints the command that follows the batches:

```sh
uv run python -m cli.check_import_batches --batch-file BATCH_FILE --env ENVIRONMENT
```

Each run updates the statuses in the batch file and lists any failed batches. It stops at the first batch still in progress, because reading a batch's status can take a minute in production, so run it as often as you like. If it stops at the same batch run after run, look at that batch.
