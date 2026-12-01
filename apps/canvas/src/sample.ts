/** Rows to fetch from each table of a database or Snowflake: a sample, or every row (0). */
export const SAMPLE_CHOICES = [
  { rows: 1000, label: 'The first 1,000 rows of each table (recommended to start)' },
  { rows: 100, label: 'The first 100 rows of each table' },
  { rows: 0, label: 'Every row (can take a long time on big tables)' },
]

/** Whether a source can be fetched as a sample: a database or Snowflake, not an API or files. */
export const sampleable = (kind: string | null | undefined) => kind === 'database' || kind === 'snowflake'
