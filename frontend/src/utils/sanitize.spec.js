import { afterEach, describe, expect, it } from 'vitest'
import { sanitizeHtml } from './sanitize.js'

describe('sanitizeHtml', () => {
  const origDOMParser = globalThis.DOMParser

  afterEach(() => {
    globalThis.DOMParser = origDOMParser
  })

  it('keeps safe formatting tags, relative links, and raster data URIs', () => {
    const out = sanitizeHtml(
      '<p>Hello <strong>world</strong> <a href="/docs">link</a> <img src="data:image/png;base64,AAAA"></p>',
    )
    expect(out).toContain('<strong>world</strong>')
    expect(out).toContain('/docs')
    expect(out).toContain('data:image/png;base64,AAAA')
  })

  it('strips script, form, and svg tags plus inline event handlers', () => {
    const out = sanitizeHtml(
      '<img src="x" onerror="alert(1)"><script>alert(2)</script><form action="/steal"><input></form><svg onload="alert(3)"></svg><p>ok</p>',
    )
    expect(out).not.toMatch(/script|form|svg|onerror|onload/i)
    expect(out).toContain('ok')
  })

  it('strips javascript:, vbscript:, and script-bearing data: URIs', () => {
    const out = sanitizeHtml(
      '<a href="JaVa\nScRiPt:alert(1)">a</a>' +
      '<a xlink:href="vbscript:msgbox(1)">b</a>' +
      '<button formaction="data:text/html,<script>alert(1)</script>">c</button>' +
      '<img src="data:image/svg+xml,<svg onload=alert(1)>">' +
      '<a href="data:application/xhtml+xml,<html/>">d</a>',
    )
    expect(out).not.toMatch(/javascript:|vbscript:|data:text\/html|data:image\/svg\+xml|data:application\/xhtml\+xml/i)
  })

  it('strips dangerous unquoted URI attributes and srcset entries', () => {
    const out = sanitizeHtml(
      '<a href=javascript:alert(1)>bad</a>' +
      '<img srcset="javascript:alert(1) 1x, /ok.png 2x">',
    )
    expect(out).not.toMatch(/javascript:/i)
    expect(out).toContain('/ok.png')
  })

  it('blocks HTML-entity obfuscation and dangerous tags in regex fallback without DOMParser', () => {
    globalThis.DOMParser = undefined
    const out = sanitizeHtml(
      '<a href="&#106;avascript:alert(1)">e1</a>' +
      '<a href="&#x6a;avascript:alert(1)">e2</a>' +
      '<a href=javascript:alert(1)>e3</a>' +
      '<img src="data:image/svg+xml,<svg/>">' +
      '<form action="/x"><input></form>' +
      '<svg onload="alert(1)"></svg>' +
      '<p>safe</p>',
    )
    expect(out).not.toMatch(/href=|src=|<form|<svg|onload/i)
    expect(out).toContain('<p>safe</p>')
  })
})
