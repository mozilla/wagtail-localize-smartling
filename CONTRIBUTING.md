# Contributing

## Install

To make changes to this project, first clone this repository:

```sh
git clone https://github.com/mozilla/wagtail-localize-smartling.git
cd wagtail-localize-smartling
```

With your preferred virtualenv activated, install testing dependencies:

### Using pip

```sh
python -m pip install --upgrade pip>=21.3
python -m pip install -e '.[test]' -U
```

### Using flit

```sh
python -m pip install flit
flit install
```

## pre-commit

This project uses [pre-commit](https://github.com/pre-commit/pre-commit) to
enforce formatting and code quality. It is included in the project testing
requirements. To set it up locally:

```sh
# go to the project directory
cd wagtail-localize-smartling
# initialize pre-commit
pre-commit install

# Optional, run all checks once. After this, checks will run only on changed files.
pre-commit run --all
```

## Running tests

We use [`tox`](https://tox.wiki/) to run tests. `tox` is included in the project's testing dependencies. To run all the tests:

```sh
tox
```

... or, to run tests for a specific environment, use the `-e` flag:

```sh
tox -e python3.11-django4.2-wagtail5.1-sqlite wagtail-localize-smartling.tests.test_file.TestClass.test_method
```

To run all environments for a particular combination of factors (e.g. Python 3.12 and SQLite), use the `-f` flag:

```sh
tox -f python3.12 sqlite
```


## Interative use

To run the test app interactively, use `./testmanage.py` instead of
`./manage.py` and then run commands as you would for a normal Django project
(e.g. `./testmanage.py runserver 0.0.0.0:8000`, `./testmanage.py
createcachetable`, etc.).

### Dev data

A fresh database has no pages and nothing to look at. To fill it with a small
page tree and one Smartling order in each state:

```sh
./testmanage.py migrate
./testmanage.py seed_dev_data
./testmanage.py runserver 8000
```

Then sign in at <http://localhost:8000/admin/> as `admin` / `admin`, and go to
<http://localhost:8000/admin/smartling-jobs/> for the orders.

`seed_dev_data` **replaces** the contents of the database: it deletes every page
and every Smartling order before it builds its own, so that everyone running it
ends up looking at the same screen. If the database already holds pages or
orders it asks first, unless you pass `--noinput`.

It also creates the `admin` user if there is none, and resets that account's
password to `admin` and its permissions to superuser on every run, and puts the
user in the "Translation approver" group.

If you have set `SMARTLING_PROJECT_ID`, `SMARTLING_USER_IDENTIFIER` or
`SMARTLING_USER_SECRET`, `seed_dev_data` refuses to run, because the `Job` rows
it would delete name jobs that could exist in a real Smartling account, and
nothing is left locally to poll or import them once the rows are gone. The jobs
it creates in their place carry invented job uids, and the next `sync_smartling`
run finds them missing at Smartling and marks them deleted. Pass
`--allow-real-credentials` if you want to use your credentials anyway.
