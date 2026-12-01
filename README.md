<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="website/home/brand/murakumo-dark.svg">
    <img src="website/home/brand/murakumo.svg" alt="Murakumo" height="56">
  </picture>
</h1>

**Model-first data engineering.** Design the logical model (entities, relationships, mappings) on a canvas, and Murakumo generates and maintains everything downstream: DDL, dbt projects, Spark and Python jobs, streaming configs, tests, audit tables, data contracts and orchestration, on an open lakehouse.

Website and documentation: **[murakumo.ai](https://murakumo.ai)**.

> Status: beta. Version 1.5.5 ([changelog](CHANGELOG.md)):
> `curl -fsSL https://murakumo.sh | sh` (macOS and Linux), `uv tool install "murakumo[canvas,verify,duckdb]"`, `pip install "murakumo[canvas,verify,duckdb]"`
> or `npm install -g murakumo`, then `murakumo init my_platform`. The
> [end-to-end test](docs/end-to-end-test.md) walks through everything.

## Repository layout

| Path | What it is |
| --- | --- |
| [packages/python](packages/python) | Engine and `murakumo` CLI (`pip install murakumo`) |
| [packages/npm](packages/npm) | npm package (`npm install -g murakumo`): runs the PyPI release through uv |
| [apps/canvas](apps/canvas) | Modelling canvas (React + React Flow), served by `murakumo canvas` |
| [docs](docs) | [Starting a project and setting up](docs/setup.md), [the end-to-end test](docs/end-to-end-test.md), [model files and validation rules](docs/model.md), [importing metadata](docs/importing.md), [generating and verifying](docs/generating.md), [Snowflake](docs/snowflake.md), [the canvas](docs/canvas.md), [schedules, pipelines and CI](docs/orchestration.md), [choosing the stack: connections, streaming, open tables, Terraform and deploying](docs/stack.md), [the replication guide: rebuilding it all by hand](docs/guide.md), [modelling patterns: SCD types, Data Vault, the semantic layer](docs/modelling-patterns.md), [working as a team](docs/teamwork.md), [the assistant and the MCP server](docs/assistant.md), [data quality, data contracts, the query console, exploring the data before modelling it, monitoring, cost, catalog lineage and Slim CI](docs/operating.md), [Murakumo against established practice](docs/practices.md) |
| [examples](examples) | Sample data dictionaries, and [commerce](examples/commerce): a full project with its generated dbt code |
| [website](website) | [murakumo.ai](https://murakumo.ai): the landing page and the documentation site built from [docs](docs) (`website/build.sh --serve`) |
| [tools](tools) | Developer scripts, including the [install smoke test](tools/smoke_test.sh) |

## Getting started

Requirements: Python 3.11+, [uv](https://docs.astral.sh/uv/), Node.js 22+.

```bash
cd packages/python && uv sync && uv run murakumo --version
uv run murakumo init ../../local-data/demo && uv run murakumo validate ../../local-data/demo
uv run murakumo verify -p ../../examples/commerce
cd ../../apps/canvas && npm install && npm run build
cd ../../packages/python && uv run murakumo canvas ../../examples/commerce
```

- `cd ../../packages/python && uv run murakumo canvas ../../…`: the visual editor

Releases: [RELEASING.md](RELEASING.md). Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). Reporting a
vulnerability: [SECURITY.md](SECURITY.md).

## Licence

[Apache-2.0](LICENSE)
