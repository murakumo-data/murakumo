import { describe, expect, it } from 'vitest'
import type { SignInField, SignInForm } from './api'
import { asked, complete, spread } from './SignIn'

const field = (key: string, extra: Partial<SignInField> = {}): SignInField => ({
  key,
  label: key,
  placeholder: '',
  help: null,
  kept: 'shared',
  required: true,
  choices: null,
  when: null,
  default: '',
  ...extra,
})

const form: SignInForm = {
  kind: 'snowflake',
  label: 'Snowflake',
  help: '',
  fields: [
    field('account'),
    field('auth', { choices: [['password', 'Password'], ['key_pair', 'Key pair']], default: 'password' }),
    field('password', { kept: 'secret', when: { auth: ['password'] } }),
    field('private_key_path', { kept: 'yours', when: { auth: ['key_pair'] } }),
  ],
  values: {},
  secrets: { password: { name: 'CRM_SNOWFLAKE_PASSWORD', set: true, from: 'file' } },
  signed_in: true,
  from_environment: false,
  extra: 'snowflake',
}

describe('sign-in form', () => {
  it('asks for a field only when its condition holds', () => {
    expect(asked(form.fields[2], { auth: 'password' })).toBe(true)
    expect(asked(form.fields[3], { auth: 'password' })).toBe(false)
  })
  it('lets a kept secret stand in for a blank one', () => {
    expect(complete(form, { account: 'ACC', auth: 'password', password: '' })).toBe(true)
    expect(complete(form, { account: 'ACC', auth: 'key_pair', private_key_path: '' })).toBe(false)
    expect(complete(form, { account: '', auth: 'password' })).toBe(false)
  })
})

describe('a pasted endpoint', () => {
  it('fills the port and database', () => {
    expect(spread('redshift', 'host', 'c1.abc.eu-west-2.redshift.amazonaws.com:5439/dev', {})).toEqual({
      host: 'c1.abc.eu-west-2.redshift.amazonaws.com',
      port: '5439',
      database: 'dev',
    })
    expect(spread('postgres', 'host', 'postgresql://reader@db.internal/erp', {})).toMatchObject({ host: 'db.internal', database: 'erp' })
    expect(spread('postgres', 'host', 'db.internal', {})).toEqual({ host: 'db.internal' })
    expect(spread('snowflake', 'host', 'a:1/b', {})).toEqual({ host: 'a:1/b' })
  })
})
