// node --test deploy/maintenance-worker/worker.test.mjs
import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'
import worker from './worker.mjs'

const realFetch = globalThis.fetch
afterEach(() => {
  globalThis.fetch = realFetch
})

const page = (path = '/weekly') =>
  new Request(`https://timecode.bssm.dev${path}`, { headers: { accept: 'text/html' } })
const origin = (status) => {
  globalThis.fetch = async () => new Response('origin', { status })
}

test('정상 응답은 그대로 넘긴다', async () => {
  origin(200)
  const res = await worker.fetch(page())
  assert.equal(res.status, 200)
  assert.equal(await res.text(), 'origin')
})

test('터널이 끊기면(530) 점검 페이지를 503 으로 준다', async () => {
  origin(530)
  const res = await worker.fetch(page())
  assert.equal(res.status, 503)
  assert.match(await res.text(), /점검 중/)
})

test('서버에 연결하지 못해도 점검 페이지를 준다', async () => {
  globalThis.fetch = async () => {
    throw new Error('connect failed')
  }
  assert.equal((await worker.fetch(page())).status, 503)
})

test('404 와 API 오류는 바꾸지 않는다', async () => {
  origin(404)
  assert.equal((await worker.fetch(page())).status, 404)
  origin(502)
  const res = await worker.fetch(page('/api/health'))
  assert.equal(res.status, 502)
  assert.equal(await res.text(), 'origin')
})
