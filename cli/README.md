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

It then prints the command that follows the batches:

```sh
uv run python -m cli.check_import_batches --import-record-id IMPORT_RECORD_ID --env ENVIRONMENT
```

Each run reads every batch's status in one request, summarises them and names any failed batch. Run it as often as you like. Add `--file URL` to name that file's batch instead, whatever its status, or to learn it has none: if registration stops part way, the command prints this form for the file it stopped at.
