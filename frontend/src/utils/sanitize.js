/**
 * Defense-in-depth HTML sanitizer for v-html sinks.
 * Complements markdown-it html:false / escapeHtml by stripping active tags,
 * inline event handlers, and dangerous URL schemes before DOM insertion.
 */
const DANGEROUS_TAGS = new Set([
  'script', 'iframe', 'object', 'embed', 'form', 'base', 'meta', 'link', 'style', 'svg',
])

const URI_ATTRS = new Set(['href', 'src', 'xlink:href', 'formaction', 'poster', 'background'])
const SRCSET_ATTRS = new Set(['srcset', 'imagesrcset'])

const NAMED_ENTITIES = {
  colon: ':',
  tab: '\t',
  newline: '\n',
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
}

function decodeHtmlEntities(str) {
  return String(str || '')
    .replace(/&#x([0-9a-f]+);?/gi, (_, hex) => {
      const cp = parseInt(hex, 16)
      return Number.isFinite(cp) && cp <= 0x10ffff ? String.fromCodePoint(cp) : ''
    })
    .replace(/&#([0-9]+);?/g, (_, dec) => {
      const cp = parseInt(dec, 10)
      return Number.isFinite(cp) && cp <= 0x10ffff ? String.fromCodePoint(cp) : ''
    })
    .replace(/&([a-z]+);/gi, (match, name) => NAMED_ENTITIES[name.toLowerCase()] ?? match)
}

function isDangerousUri(raw) {
  // Decode HTML entities and strip ASCII control chars/whitespace to defeat obfuscation
  const decoded = decodeHtmlEntities(raw)
  const normalized = decoded.replace(/[\u0000-\u0020\u007f]+/g, '').toLowerCase()
  if (normalized.startsWith('javascript:') || normalized.startsWith('vbscript:')) {
    return true
  }
  if (normalized.startsWith('data:')) {
    // Allow only safe raster image data URIs; block text/html, image/svg+xml, application/xhtml+xml, etc.
    return !/^data:image\/(?:png|jpeg|jpg|gif|webp)[;,]/.test(normalized)
  }
  return false
}

function sanitizeSrcset(raw) {
  return String(raw || '')
    .split(',')
    .map((entry) => entry.trim())
    .filter((entry) => {
      if (!entry) return false
      const urlPart = entry.split(/\s+/)[0]
      return !isDangerousUri(urlPart)
    })
    .join(', ')
}

export function sanitizeHtml(html) {
  if (!html || typeof html !== 'string') return ''

  if (typeof DOMParser !== 'undefined') {
    const doc = new DOMParser().parseFromString(html, 'text/html')
    const walk = (root) => {
      const children = Array.from(root.childNodes)
      for (const node of children) {
        if (node.nodeType !== 1) continue
        const tag = node.tagName.toLowerCase()
        if (DANGEROUS_TAGS.has(tag)) {
          node.remove()
          continue
        }
        for (const attr of Array.from(node.attributes)) {
          const name = attr.name.toLowerCase()
          const val = attr.value || ''
          if (name.startsWith('on')) {
            node.removeAttribute(attr.name)
          } else if (URI_ATTRS.has(name) && isDangerousUri(val)) {
            node.removeAttribute(attr.name)
          } else if (SRCSET_ATTRS.has(name)) {
            const clean = sanitizeSrcset(val)
            if (clean) {
              node.setAttribute(attr.name, clean)
            } else {
              node.removeAttribute(attr.name)
            }
          }
        }
        walk(node)
      }
    }
    walk(doc.body)
    return doc.body.innerHTML
  }

  // Regex fallback when DOMParser is unavailable (e.g. non-DOM SSR/Node contexts).
  // Strip dangerous attributes BEFORE stripping tags so embedded tag-like strings inside
  // attribute values (e.g. src="data:image/svg+xml,<svg/>") cannot swallow closing quotes.
  const stripDangerousAttrs = (s) => s
    .replace(/\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '')
    .replace(
      /\s+(href|src|xlink:href|formaction|poster|background|srcset|imagesrcset)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/gi,
      (match, attrName, dq, sq, uq) => {
        const val = dq ?? sq ?? uq ?? ''
        if (attrName.toLowerCase().includes('srcset')) {
          const hasBad = val
            .split(',')
            .some((entry) => isDangerousUri(entry.trim().split(/\s+/)[0]))
          return hasBad ? '' : match
        }
        return isDangerousUri(val) ? '' : match
      },
    )

  const afterTags = stripDangerousAttrs(html)
    .replace(/<(script|iframe|object|embed|form|style|svg)\b[\s\S]*?<\/\1>/gi, '')
    .replace(/<\/?(script|iframe|object|embed|form|style|svg|base|meta|link)\b[^>]*\/?>/gi, '')
  return stripDangerousAttrs(afterTags)
}
