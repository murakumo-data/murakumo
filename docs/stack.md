# Choosing the stack

A data platform is more than the warehouse and dbt. Data has to be fetched from the sources (APIs,
SFTP servers, databases, files), landed somewhere, loaded into raw tables, transformed, scheduled
and deployed. Murakumo calls these choices the **stack**: you pick each part, and it writes the code
for every choice. The pipeline docs then say, step by step, how to set the platform up by hand,
so you can rebuild it without Murakumo.

```bash
murakumo stack
murakumo stack set load=snowpipe landing=s3://acme-landing/taxi --why "loads within a minute"
murakumo stack check
```

- `murakumo stack`: every part, and anything that does not go together
- `murakumo stack check`: exits 1 when two choices do not go together

In the canvas, the **Stack** panel (the layers icon on the rail) does the same.

## The parts

| Part | Choices | Where it lives in murakumo.yaml |
| --- | --- | --- |
| Warehouse | duckdb, snowflake, databricks, bigquery, redshift, postgres, fabric, synapse | `targets.warehouse.type` |
| Extract: what fetches the data | `python`, `lambda`, `glue`, `dlt`, `airbyte`, `fivetran`, `none` | `stack.extract` |
| Landing: where fetched files land | a folder in the project, or `s3://bucket/prefix` | `stack.landing` |
| Load: what loads landed files into raw tables | `build`, `snowpipe`, `autoloader` | `stack.load` |
| Transform | `dbt` | `generation.transform` |
| Python | `none`, `polars`, `pyspark` (the pipeline written as Python too) | `generation.python_engine` |
| Orchestrator | airflow, dagster, prefect, databricks_workflows, snowflake_tasks, gcp_composer, aws_step_functions, aws_glue, gcp_workflows, azure_data_factory | `generation.orchestrator` |
| CI | `github`, `gitlab`, `none` | `stack.ci` |
| Streaming: what reads Kafka sources | `consumer`, `flink`, `spark`, `snowpipe_streaming` | `generation.streaming.engine` |
| Infrastructure as code | `none`, `terraform` | `stack.iac` |

```yaml
stack:
  extract: python      # python | lambda | glue | dlt | airbyte | fivetran | none
  load: build          # build | snowpipe | autoloader
  landing: landing     # a folder, or s3://bucket/prefix
  ci: github           # github | gitlab | none
```

Some choices only work together, and `murakumo stack check` (and `murakumo validate`, as MK701)
says so:

- Snowpipe loads into Snowflake, from S3.
- Auto Loader runs on Databricks, from cloud storage.
- Lambda and Glue land files in S3.
- Snowflake tasks run in Snowflake.
- Snowpipe Streaming writes into Snowflake.
- A table read from a Kafka topic should load by `append` (or `streaming`), not `full`.
- Open tables are Iceberg on Snowflake and DuckDB; Databricks writes Iceberg, Delta or Hudi.

## The decisions log

Every change to the stack is recorded in `model/decisions.yaml`: what changed, from what to what,
when, by whom, and why (`--why`, or the **Why?** box in the canvas). Add decisions of your own too:

```bash
murakumo decisions add "Zones are fetched daily, not hourly" --why "they change a few times a year"
murakumo decisions
```

- `murakumo decisions`: the log, oldest first

The pipeline docs print the log (`generated/docs/stack.md`), so whoever rebuilds the platform
knows why it is built the way it is.

## Connecting a source

A source in murakumo.yaml can say how its data is fetched: its `connection`. Each kind of
connection fills one or more raw tables. **Secrets are never written in murakumo.yaml**: each
field ending in `env` names the variable that holds the secret.

### Secrets: the project's .env

You don't export anything by hand. Murakumo keeps secrets in the project's `.env` file:

- **On the canvas**, each secret field takes the value itself. It is written to `.env` and never
  shown again. The connection names its variable, such as `CRM_CLIENT_SECRET`.
- **From the command line**: `murakumo secret set CRM_CLIENT_SECRET` asks for the value without
  showing it and says how many characters it kept. It stops and asks when the value looks wrong:
  tabs (several values pasted at once), quotes, spaces, or something that looks like a command
  typed into the prompt by mistake. `--from-clipboard` takes it from the clipboard instead.
  `--value` works too, but leaves the secret in your shell history. `murakumo secret list` says
  which are set (never their values), and `murakumo secret remove` takes one out.
- `.env` is added to `.gitignore`, and only its owner can read it.
- `.env` is read by the canvas, every command, and the generated extract code
  (`python extract.py`).
- A variable set in the environment wins over `.env`. That is how CI, a scheduler or a secret
  store supplies secrets on a server.
- `murakumo setup` says which of the connections' secrets are not set.

The file is the usual `NAME=value` format that python-dotenv and Docker Compose read. Spaces
around `=`, `export` and quotes are all accepted.

### Microsoft Dynamics 365 and Dataverse

On the canvas: **Sources → + Add source → Fetch its data… → Microsoft Dynamics 365 / Dataverse**.

1. **Enter four things:** the environment's URL (such as `https://yourorg.crm11.dynamics.com`,
   in any form, even the app's address in a browser), the tenant id, the app's client id, and
   its secret.
2. **Connect.** Murakumo signs in and lists the tables the app can read, your organisation's own
   first.
3. **Choose a table, then its columns.** Each column shows its type, how many of a sample of 100
   rows have a value, and a few of its values. Only the columns you tick go on the canvas, and
   only those are fetched (`$select`). The row's id and `modifiedon` are always kept: they are
   how the table loads. Choose the table again later to add more columns. Removing columns in the
   inspector stops fetching them too.

   **Choices come with their labels.** Dynamics keeps a choice as a number (`statuscode` is
   `100006`), a yes or no as true or false, and a lookup as an id. Each of these is offered
   with a second column beside it, ending `_label`, that holds what Dynamics shows people:
   `statuscode_label` is `Approved`. Tick the label with its column, or the label alone. The
   number is still fetched, because Dynamics sends a label only with its column. Dates, money
   and plain numbers get no label column: theirs would only be the value formatted.
4. **Fetch and load.** What it does shows as it goes, under the button.

The same from the command line:

```bash
murakumo source tables crm
murakumo source tables crm --table contacts
murakumo source add-table crm contacts --column fullname --column emailaddress1
```

- `murakumo source tables crm`: the tables the app can read
- `murakumo source tables crm --table contacts`: its columns: type, how often filled, examples

A table that is fetched but was never put on the canvas is not loaded; Fetch and load says so,
and **Add table** (T) with the source chosen lists it, marked *fetched, not on the canvas*.

The app must be an *application user* of the environment, with a security role that can read the
tables. Add it in the Power Platform admin center: Environments → the environment → Settings →
Users + permissions → Application users. Without that, Dynamics answers 403.

What it writes is an ordinary REST connection, which runs without Murakumo:

```yaml
  - name: crm
    connection:
      kind: rest
      base_url: https://yourorg.crm11.dynamics.com/api/data/v9.2
      headers:
        Prefer: odata.maxpagesize=5000,odata.include-annotations="OData.Community.Display.V1.FormattedValue"
        OData-MaxVersion: "4.0"
        OData-Version: "4.0"
      auth:
        type: oauth2
        token_url: https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token
        client_id_env: CRM_CLIENT_ID
        client_secret_env: CRM_CLIENT_SECRET
        scope: https://yourorg.crm11.dynamics.com/.default
      paging: {type: next_url, next_path: "@odata.nextLink"}
      endpoints:
        - table: contacts
          path: /contacts
          records: value
          since_param: $filter
          since_format: modifiedon ge {since}
```

- **Every row:** each page's `@odata.nextLink` is followed until there is none.
- **Then only what changed:** the first fetch reads everything. Each one after asks for
  `modifiedon ge <the latest modifiedon fetched>`.
- **The raw table keeps every row:** it is merged by the row's id (`contactid`), the latest by
  `modifiedon` winning.
- **Labels:** the `Prefer` header asks for each value's label, which Dynamics sends as
  `statuscode@OData.Community.Display.V1.FormattedValue`. It lands as the column
  `statuscode_label`. A connection made before 1.3.3 starts asking for labels the next time a
  table is added, or when you connect again.
- **Long fetches keep their sign-in:** the token is asked for again a minute before it runs out.

### A request that already works

For any other API, **Another API** starts from a request you know works. Paste a URL, or a curl
command copied from the API's docs, Postman or a browser's network tab:

- **The URL is split up:** its base, the request's path, and its parameters.
- **The way it signs in is recognised:** a bearer token, an API key in a header or the query, or
  a user and password. The secret goes into `.env`, and the connection names its variable.
- **Send** finds where the records are in the response (`data.items`, `value`, …) by itself.

### REST APIs

```yaml
sources:
  - name: weather
    connection:
      kind: rest
      base_url: https://api.weather.example/v1
      auth:
        type: bearer            # none | api_key | bearer | basic | oauth2
        env: WEATHER_TOKEN
      paging:
        type: page              # none | page | offset | cursor | link
        size_param: per_page
        size: 500
      requests_per_second: 5
      endpoints:
        - table: readings       # the raw table its records fill
          path: /readings
          params: {station: all}
          records: data.items   # where the records are in the response
          since_param: since    # gets the table's watermark, so each run asks only for what is new
          # since_format: updated_at gt {since}   # when the parameter is an expression around it
```

| Auth | Fields |
| --- | --- |
| `api_key` | `env`, `name` (the header or parameter), `location` (`header` or `query`) |
| `bearer` | `env` |
| `basic` | `user_env`, and `password_env` when there is a password (Companies House signs in with a key as the user name and none) |
| `oauth2` (client credentials) | `token_url`, `client_id_env`, `client_secret_env`, `scope` |

| Paging | Fields |
| --- | --- |
| `page` | `param` (page), `size_param`, `size`, `start` (1) |
| `offset` | `param` (offset), `size_param`, `size` |
| `cursor` | `param` (cursor), `cursor_path` (where the next cursor is: `meta.next_cursor`) |
| `next_url` | `next_path`: where the next page's whole URL is in the response (`next`, `@odata.nextLink`) |
| `link` | none: follows the `Link: <...>; rel="next"` header |

Requests are retried on 429 and 5xx, waiting as `Retry-After` says.

An endpoint can page its own way (`paging:` on the endpoint), when one API pages two endpoints
differently. And it can be called **once per value of another table's column**, with that value in
its path:

```yaml
        - table: companies
          path: /search/companies
          records: items
        - table: officers
          path: /company/{company_number}/officers
          records: items
          for_each: {table: companies, column: company_number}
          paging: {type: offset, param: start_index, size_param: items_per_page, size: 50}
```

- The values are those `companies` has landed; the endpoint runs after it, whatever the order.
- Each record gets the value it was fetched for (`company_number`), unless it has it already
  (`as:` names another column).
- Each run calls it only for values it has not fetched before; `every_time: true` calls it for all.

`murakumo source connect NAME rest key=value ...` merges what it is given into the connection
(`endpoints.1.table=search` adds a second endpoint); `--replace` starts over. Its `--help` has a
worked example for each kind of paging and sign-in.

A field whose name is not a plain column name (`@odata.etag`, `Trip Distance (mi)`) lands under the
name its raw table's column has (`odata_etag`, `Trip_Distance_mi`), so the load finds it.

### SFTP, databases, folders and protobuf

YAML files (published code lists, say) are read as rows: `format: yaml` (or a `.yml` pattern),
with `records:` the path to the rows in the document. A mapping of code to label becomes two
columns, `code` and `label` (`key_column`, `value_column` rename them).

```yaml
  - name: partner
    connection:
      kind: sftp
      host: sftp.partner.com
      user_env: PARTNER_SFTP_USER
      key_file_env: PARTNER_SFTP_KEY_FILE     # or password_env
      path: /outbound
      files:
        - {table: shipments, pattern: "shipments_*.csv"}

  - name: crm
    connection:
      kind: database
      url_env: CRM_DB_URL                     # postgresql+psycopg://user:password@host/db
      tables:
        - {table: accounts, source: public.accounts, incremental_column: updated_at}
        - {table: open_deals, source: "select * from deals where status = 'open'"}

  - name: drops
    connection:
      kind: files
      location: s3://partner-drops/trips      # or a folder in the project
      files:
        - {table: trips, pattern: "trips_*.parquet"}

  - name: events
    connection:
      kind: protobuf
      proto: protos/orders.proto
      location: events/
      messages:
        - {table: orders, message: Order, pattern: "orders_*.bin"}
```

- Databases fetch only rows past the latest value of `incremental_column`, which defaults to the
  raw table's watermark.
- SFTP and folders copy each file once, by name, size and time.
- S3 (a folder to read, or where files land) needs `murakumo[aws]`, and SFTP `murakumo[sftp]`.
- Protobuf files hold length-delimited messages. Each message becomes a JSON record, with the
  field names as the .proto file writes them.
- `murakumo import protobuf protos/ --source events` makes a raw table per message type, with
  each field's type (see [importing](importing.md#protobuf)). A table imported that way already
  knows its .proto file, message and envelope choice, so `messages` needs only `table` and
  `pattern`, and the connection's `proto` can be left out. Its `location` can be an S3 folder.

### AWS sign-in

A source whose folder is in S3 (`files`, `protobuf`), or that reads Amazon MSK with IAM (`kafka`),
says how it signs in to AWS. In the canvas: **Sources → Connection → AWS sign-in**, once the
connection is saved:

| Sign in with | Asks for | Kept |
| --- | --- | --- |
| A profile | its name in `~/.aws/config` (`aws sso login --profile NAME` signs an SSO one in) | the name in `.env` |
| Access keys | the key id, secret and, for temporary keys, the session token | all in `.env` |
| This computer's sign-in | nothing: whatever AWS credentials the machine has | nothing |

Each can add a region and a **role to assume** (an ARN), for access granted to a role rather than
to you. **Sign in** checks it with AWS (as whom) and, for an S3 folder, that it can be read,
before saving. The connection keeps only the names of the variables:

```yaml
    connection:
      kind: files
      location: s3://partner-drops/trips
      aws: {auth: keys, access_key_id_env: DROPS_AWS_ACCESS_KEY_ID, secret_access_key_env: DROPS_AWS_SECRET_ACCESS_KEY, region: eu-west-2}
```

The landing area (`stack.landing: s3://...`) is written with the machine's own AWS sign-in.

From the command line, `murakumo source connect` writes a connection from `key=value` pairs, or
from a file:

```bash
murakumo source connect weather rest base_url=https://api.weather.example/v1 \
  auth.type=bearer auth.env=WEATHER_TOKEN paging.type=page paging.size=500 \
  endpoints.0.table=readings endpoints.0.path=/readings endpoints.0.records=data.items \
  --why "the weather API replaces the nightly CSV"
murakumo source connect partner sftp --file partner.yaml
murakumo source test weather
murakumo source request weather
murakumo source disconnect weather
```

- `murakumo source test weather`: reach it, and see what it has, without landing anything
- `murakumo source request weather`: send one request and print the first records

### In the canvas: a request builder

**Sources** → **Connect…** (or **Connection**) on a source:

1. Choose the kind, set the auth and paging once, and add a request for each raw table.
2. **Send** runs the request (its first page) from this machine, with its environment variables,
   and shows the status, the time it took and the records, as a table or the raw response.
3. **Make … from these records** creates the raw table from them, with each column's type
   inferred. **Update … from these records** does the same for a table that already exists.
4. **Save connection**, with the reason. Then **Test**, and **Fetch now**.

## Fetching and loading

```bash
murakumo ingest
murakumo ingest --source weather --table readings
murakumo load --env dev
murakumo ingest --source crm --load
murakumo build --ingest
```

- `murakumo ingest`: fetch what is new from every connected source
- `murakumo load --env dev`: load what has landed into the raw tables, without running dbt
- `murakumo ingest --source crm --load`: fetch, then load what landed: query it straight away
- `murakumo build --ingest`: fetch, load everything landed, then build

### Where files land

Each run lands its files under `<landing>/<source>/<table>/`:

- REST APIs, databases and protobuf: JSON lines, a file per 50,000 records.
- SFTP and folders: the files as they are.
- File names start with the table and the run's time, so a run's files sort together.

### Where each run got to

Each run records how far it got in `<landing>/<source>/_state.json`: the latest watermark per
table, and the files already copied. A run that finds nothing new writes nothing.

### How the files are loaded

Loading follows each raw table's `load`:

- `append` and `incremental` tables take every landed file, each once (remembered by its content
  in `audit.loaded_files`). Incremental tables then merge by key.
- `full` tables take the latest run's files only, because each run fetched the whole of it.

The landing folder is in the project, so add it to `.gitignore` (or land in S3).

## The code it writes

Everything is under `generated/ingestion/`, for every source with a connection. The README there
says how to set it up.

| Choice | Files | What they are |
| --- | --- | --- |
| extract: `python` (and every other extract) | `python/extract.py`, `python/sources/<source>.json`, `python/requirements.txt` | One file that fetches any source from its settings. Python 3.9 or later; the standard library only for REST and folders. It imports nothing from Murakumo: `python extract.py sources/weather.json` |
| extract: `lambda` | `lambda/template.yaml` | An AWS SAM template: a function per source on its schedule (`ingestion.schedule`, else hourly), landing in S3. Secrets are `NoEcho` parameters `sam deploy --guided` asks for |
| extract: `glue` | `glue/<source>.py`, `glue/jobs/<source>.json`, `glue/deploy.sh` | A Glue job per source: Spark over JDBC for databases (writing Parquet), a Python shell job running `extract.py` for the rest, each with a scheduled trigger |
| load: `snowpipe` | `snowpipe/integration.sql`, `snowpipe/<env>.sql` | The storage integration (once, as ACCOUNTADMIN). Then per environment: the stage, the JSON file format, the raw tables, and a pipe per raw table whose COPY fills `_ingested_at` and `_batch_id` from the file's metadata |
| load: `autoloader` | `autoloader/<source>.py`, `autoloader/databricks.yml` | A Databricks notebook per source (`cloudFiles`, `availableNow`) and a bundle with a job that runs when files arrive |

### Fetching and loading in the pipelines

The orchestrator's pipelines fetch and load before each schedule's build:

- **Airflow:** an `extract_<source>` task per source the schedule reads, then `load`, then the dbt
  build.
- **Dagster:** the same, before the dbt assets build, for the schedule that started the run.
- **Prefect:** the same, as tasks in each flow.

When something else fetches the data (Lambda, Glue), the pipelines only load. When it is loaded
continuously (Snowpipe, Auto Loader), they only build.

## Fetching with dlt, Airbyte or Fivetran

Whichever tool fetches the data, the rest of the platform is the same: staging reads each raw
table's columns as the model names them, with `_ingested_at` and `_batch_id` beside them.

**dlt** (`stack.extract: dlt`) loads straight into the raw tables.
`generated/ingestion/dlt/pipeline.py` has a function per source, built from its connection:

- databases (`sql_table`, incremental by the table's watermark), REST APIs (`rest_api_source`, with
  the connection's sign-in and paging) and files (CSV, Parquet, JSON lines);
- the sources' column names are kept as they are, and every row gets `_ingested_at` and `_batch_id`;
- a table loaded `full` is replaced, `append` is added to, `incremental` is merged by its key;
- the orchestrator runs it before each build, and there is no separate load step;
- SFTP, protobuf and Kafka sources keep Murakumo's own script.

```bash
pip install "murakumo[dlt]"
murakumo ingest
```

- `murakumo ingest`: every source, or --source <name>

`murakumo ingest` runs the pipeline. It is an ordinary script, so anything else can run it too
(`pip install -r generated/ingestion/dlt/requirements.txt`, then
`python generated/ingestion/dlt/pipeline.py`). A raw table that Murakumo loaded before the stack
changed to dlt is taken over as it is: the pipeline adds dlt's two columns to it.

**Airbyte** and **Fivetran** (`stack.extract: airbyte | fivetran`) are set up in their own product.
Murakumo writes, under `generated/ingestion/<tool>/`:

- `connections.json`: what to create there. Each source's settings (secrets by the name of their
  variable), the schema it lands in (`<raw schema>_<tool>`), and each table's sync mode, key and
  cursor column;
- `views.sql`: a view per raw table over what the tool lands, with the model's column names,
  `_ingested_at` and `_batch_id` from the tool's own column (`_airbyte_extracted_at`,
  `_fivetran_synced`), and without the rows Fivetran marks deleted.

Run `views.sql` after the first sync, and again when a raw table gains or loses a column. Murakumo
does not create or load the raw tables with these two: the tool does.

## Streaming: Kafka sources

A source can be Kafka, or anything that speaks its protocol (Redpanda, Amazon MSK, Confluent
Cloud). Each topic becomes a raw table. Messages are JSON, or protobuf when the table was
imported from a .proto file (or the topic names one with `proto`, `message` and `variant`).

```yaml
sources:
  - name: shop_events
    connection:
      kind: kafka
      bootstrap_servers: localhost:19092
      security_protocol: SASL_SSL          # PLAINTEXT (the default), SSL, SASL_PLAINTEXT, SASL_SSL
      sasl_mechanism: PLAIN                # PLAIN, SCRAM-SHA-256, SCRAM-SHA-512
      username_env: KAFKA_USER
      password_env: KAFKA_PASSWORD
      topics:
        - {table: orders, topic: orders}
generation:
  streaming:
    engine: consumer                       # consumer | flink | spark | snowpipe_streaming
```

| Engine | How the topics reach the raw tables |
| --- | --- |
| `consumer` | The extract script, on each schedule (`murakumo ingest`): it reads each topic since the consumer group's last commit, lands the messages as files, then commits, so none is lost |
| `flink` | A Flink SQL job per source (`generated/streaming/flink/<source>.sql`) reads each topic continuously and writes JSON files into the landing area, a file a minute. `generated/streaming/docker-compose.yml` starts Redpanda and Flink locally |
| `spark` | A Spark Structured Streaming job per source, into the landing area, or with `--sink table` straight into the raw Delta tables on Databricks |
| `snowpipe_streaming` | The Snowflake Kafka connector (in Kafka Connect) writes each topic into its raw table through Snowpipe Streaming, within seconds |

Flink and Spark land files where the loads look, so loading stays the stack's choice. Their part
files (`part-...`) are read as JSON lines; in-progress files are skipped.

### Protobuf topics and Amazon MSK

```yaml
sources:
  - name: afinbank
    from: protobuf:protos                  # the tables, one per message (or envelope choice)
    connection:
      kind: kafka
      bootstrap_servers: b-1.mycluster.kafka.eu-west-2.amazonaws.com:9098
      security_protocol: SASL_SSL
      sasl_mechanism: AWS_MSK_IAM          # sign in with AWS: see "AWS sign-in" below
      aws: {auth: profile, profile_env: AFINBANK_AWS_PROFILE, region: eu-west-2}
      topics:
        - {table: outbound_payment_completed_event_v1, topic: payment-events}
        - {table: inbound_payment_completed_event_v1, topic: payment-events}
```

- Each table's messages are decoded with its .proto file. For an envelope's choice, only the
  messages of that choice are kept, so two tables can read the same topic.
- A schema registry's header is taken off first: Confluent's, and AWS Glue Schema Registry's
  (zlib-compressed too). Plain protobuf needs nothing.
- `AWS_MSK_IAM` needs no user or password: it signs a token with the source's AWS sign-in
  (below), or with whatever the machine is signed in with when it has none. The cluster's IAM
  port is usually 9098.
- Install the libraries with `uv tool install 'murakumo[canvas,msk]'` (or `[kafka,protobuf]`
  without MSK IAM). Generated extract code lists them in its `requirements.txt`.
- Only the `consumer` engine decodes protobuf; the stack check says so if another one is chosen.

## Open tables: Iceberg and catalogs

```yaml
targets:
  lakehouse:
    table_format: iceberg     # iceberg | delta | hudi | native
    catalog: polaris          # polaris | nessie | glue | unity | none
    layers: [marts]           # the layers written as open tables
    warehouse: commerce       # the catalog's warehouse (Polaris)
    catalog_uri: http://localhost:8181/api/catalog
    external_volume: COMMERCE_LAKE   # Snowflake
```

- **Snowflake:** Snowflake-managed Iceberg tables on an external volume (`table_format`,
  `external_volume` in each model's config). `generated/lakehouse/snowflake.sql` creates the
  volume, and with `catalog: polaris` the sync to Snowflake Open Catalog.
- **Databricks:** Unity Catalog's managed tables, as Iceberg, Delta or Hudi.
- **DuckDB:** the dbt project attaches the Iceberg REST catalog (Polaris or Nessie), and each table
  is copied into it after it is built. `generated/lakehouse/` starts S3 (LocalStack) and Polaris on
  this computer: `docker compose -f generated/lakehouse/docker-compose.yml up -d`, then
  `bash generated/lakehouse/setup.sh`.

In the canvas: **Settings** → **Open tables**.

## Terraform

With `stack.iac: terraform`, `generated/terraform/` has a module per cloud the stack uses:

| Module | What it creates |
| --- | --- |
| `snowflake/` | The compute warehouse and its spending cap, a database per environment, access roles per database (`<DB>_READ`, `<DB>_WRITE`), and the functional roles made of them: the developer role, each environment's deployer, and the roles that see personal data |
| `aws/` | The landing bucket; the extract Lambda functions and their schedules, or the Glue jobs and triggers; the role Snowflake assumes for Snowpipe, and the bucket's notification to the pipes |
| `databricks/` | A catalog per environment, the groups and their grants, and a serverless SQL warehouse |

The providers read credentials from the environment. Try the AWS module without an account on
LocalStack: `terraform -chdir=generated/terraform/aws apply -var endpoint=http://localhost:4566`.
`murakumo stack deploy` lists a step per module, which you run.

## Snowflake platform settings

```yaml
targets:
  warehouse:
    type: snowflake
    transient_layers: [staging, intermediate]   # the default
    time_travel_days: {raw: 7, marts: 30}
    monthly_credits: 50
```

- **Transient tables.** Tables in `transient_layers` can be rebuilt from raw, so they are transient:
  no fail-safe, and no storage paid for it. dbt makes every Snowflake table transient unless told
  otherwise. Murakumo now says so for each layer, and keeps marts and snapshots permanent.
- **Time travel per layer:**
  - Raw tables are created with it.
  - dbt sets it on each layer's tables after building them (the `murakumo_retention` macro).
  - Transient tables keep at most 1 day, and **MK703** warns when a transient layer asks for more.
- **A spending cap.** With `monthly_credits` set, `murakumo env provision` creates a resource
  monitor on the compute warehouse:
  - it notifies at 75% and 90%;
  - at 100% it suspends the warehouse once running queries finish, and at 110% it suspends at once;
  - resource monitors need ACCOUNTADMIN.

## Deploying: build it for you

```bash
murakumo stack deploy --env dev
murakumo stack deploy --env dev --sql
murakumo stack deploy --env dev --apply
murakumo stack deploy --env dev --apply --step pipes
```

- `murakumo stack deploy --env dev`: the steps, in order; nothing runs
- `murakumo stack deploy --env dev --sql`: with each step's SQL in full
- `murakumo stack deploy --env dev --apply`: run the steps Murakumo can run

The steps follow the stack:

| Step | Who runs it |
| --- | --- |
| `provision`: databases, warehouse, roles, and the resource monitor | Murakumo, in Snowflake, as `SNOWFLAKE_ADMIN_ROLE` (else your default role) |
| `integration`: the storage integration for Snowpipe | Murakumo, as ACCOUNTADMIN |
| `pipes`: the stage, raw tables and pipes for the environment | Murakumo, as the environment's role (`SNOWFLAKE_ROLE_<ENV>`) |
| `ci`: the CI workflow | Murakumo writes it (never over a file you changed) |
| the sources' secrets, the first fetch, Lambda, Glue, Auto Loader, the orchestrator | You, with your own credentials: Murakumo never holds cloud keys |

`--apply` stops at the first step that fails. Every SQL step can run again safely.

In the canvas: **Stack** → **Deploy**. Pick the environment, open each step to read its SQL or
commands, then **Run Murakumo's steps**. The run happens in the background, in **Activity**.

## The pipeline docs

`murakumo generate` writes `generated/docs/stack.md`, which covers:

- the stack, part by part;
- each source's connection;
- every step to set the platform up by hand, with the SQL and commands in full;
- the decisions log.

The full step-by-step rebuild is the [replication guide](guide.md), in `generated/guide/`.
